use super::*;
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use std::{
    collections::HashMap,
    fs::OpenOptions,
    sync::{Mutex, MutexGuard},
};

pub(super) struct Queue {
    db: Mutex<Connection>,
    pub(super) writer: writer::Writer,
    pub(super) limit: u16,
    listeners: Mutex<HashMap<String, watch::Sender<()>>>,
    _owner: File,
}

pub(super) enum Submit {
    Accepted,
    Duplicate,
    Conflict,
    Full,
    InvalidMemory,
}

pub(super) fn record(tx: &Transaction, id: &str, status: &str, detail: Value) -> Result<()> {
    tx.execute(
        "INSERT INTO events(job,status,detail) VALUES (?1,?2,?3)",
        params![id, status, detail.to_string()],
    )?;
    Ok(())
}

impl Queue {
    pub fn open(engine: &Engine, profile: &str, limit: u16) -> Result<Self> {
        let root = &engine.config.state;
        let owner = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(false)
            .open(root.join("teams.lock"))?;
        owner
            .try_lock()
            .map_err(|_| anyhow::anyhow!("team scheduler already active"))?;
        let mut db = Connection::open(root.join("teams.sqlite3"))?;
        db.pragma_update(
            None,
            "fullfsync",
            matches!(engine.sync, crate::storage::SyncMode::Full),
        )?;
        db.execute_batch(
            "PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS jobs (
              seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, profile TEXT NOT NULL,
              goal TEXT NOT NULL,status TEXT NOT NULL,progress TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status,seq);
            CREATE TABLE IF NOT EXISTS events (
              seq INTEGER PRIMARY KEY,job TEXT NOT NULL,status TEXT NOT NULL,detail TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS job_events ON events(job,seq);
            CREATE TABLE IF NOT EXISTS guidance (
              job TEXT PRIMARY KEY, parent TEXT NOT NULL, arm TEXT NOT NULL,
              checkpoint TEXT NOT NULL, before_progress TEXT NOT NULL,
              request_hash TEXT NOT NULL, hint TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
              UNIQUE(parent,arm));",
        )?;
        let tx = db.transaction()?;
        ensure!(
            !tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM jobs WHERE profile<>?1)",
                [profile],
                |r| r.get::<_, bool>(0)
            )?,
            "team profile or deployment changed; use a separate state directory"
        );
        tx.execute("INSERT INTO events(job,status,detail) SELECT id,'queued','{\"recovery\":true}' FROM jobs WHERE status='running'",[])?;
        tx.execute("UPDATE jobs SET status='queued' WHERE status='running'", [])?;
        tx.commit()?;
        Ok(Self {
            db: Mutex::new(Connection::open(root.join("teams.sqlite3"))?),
            writer: writer::Writer::start(db)?,
            limit,
            listeners: Mutex::default(),
            _owner: owner,
        })
    }

    pub(super) fn db(&self) -> MutexGuard<'_, Connection> {
        self.db.lock().unwrap()
    }

    pub fn submit(&self, goal: &Goal, profile: &str, history_window: u16) -> Result<Submit> {
        let encoded = serde_json::to_string(goal)?;
        let profile = profile.to_owned();
        let id = goal.id.clone();
        let memory = goal.memory_from.clone();
        let limit = self.limit;
        self.writer.write(move |tx| {
            let existing: Option<String> = tx
                .query_row("SELECT goal FROM jobs WHERE id=?1", [&id], |r| r.get(0))
                .optional()?;
            if let Some(saved) = existing {
                return Ok(if encoded == saved {
                    Submit::Duplicate
                } else {
                    Submit::Conflict
                });
            }
            if let Some(source) = &memory {
                if !tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM jobs WHERE id=?1 AND status='succeeded' AND json_extract(progress,'$.guidance') IS NULL)",
                    [source],
                    |r| r.get::<_, bool>(0),
                )? {
                    return Ok(Submit::InvalidMemory);
                }
            }
            let count: u32 =
                tx.query_row("SELECT COUNT(*) FROM jobs WHERE status='queued'", [], |r| {
                    r.get(0)
                })?;
            if count >= u32::from(limit) {
                return Ok(Submit::Full);
            }
            let progress = Progress {
                history: (history_window > 0)
                    .then(|| history::History::snapshot(tx, history_window))
                    .transpose()?,
                ..Progress::default()
            };
            tx.execute(
                "INSERT INTO jobs(id,profile,goal,status,progress) VALUES (?1,?2,?3,'queued',?4)",
                params![id, profile, encoded, serde_json::to_string(&progress)?],
            )?;
            record(tx, &id, "queued", json!({}))?;
            Ok(Submit::Accepted)
        })
    }

    pub fn claim(&self) -> Result<Option<(Goal, Progress)>> {
        let job = self.writer.write(|tx| {
            let next = tx
                .query_row(
                    "SELECT goal,progress FROM jobs WHERE status='queued' ORDER BY seq LIMIT 1",
                    [],
                    |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
                )
                .optional()?;
            let Some((goal, progress)) = next else {
                return Ok(None);
            };
            let goal: Goal = serde_json::from_str(&goal)?;
            let id = goal.id.clone();
            let progress = serde_json::from_str(&progress)?;
            tx.execute("UPDATE jobs SET status='running' WHERE id=?1", [&id])?;
            record(tx, &id, "running", json!({}))?;
            Ok(Some((goal, progress)))
        })?;
        if let Some((goal, _)) = &job {
            self.notify(&goal.id, false);
        }
        Ok(job)
    }

    pub fn running(&self, id: &str) -> Result<bool> {
        Ok(self
            .db()
            .query_row("SELECT status='running' FROM jobs WHERE id=?1", [id], |r| {
                r.get(0)
            })?)
    }

    // Compare-and-set protects cancellation from late model replies.
    pub fn transition(
        &self,
        id: &str,
        from: &'static str,
        to: &'static str,
        progress: Option<&Progress>,
        detail: Value,
    ) -> Result<bool> {
        let progress = progress.map(serde_json::to_string).transpose()?;
        let key = id.to_owned();
        let changed = self.writer.write(move |tx| {
            let id = key.as_str();
            let changed = tx.execute(
                "UPDATE jobs SET status=?1,progress=coalesce(?2,progress) WHERE id=?3 AND
            (status=?4 OR (?4='active' AND status IN ('running','queued','awaiting_approval','awaiting_guidance')))",
                params![to, progress, id, from],
            )?;
            if changed == 0 {
                return Ok(false);
            }
            record(tx, id, to, detail)?;
            Ok(true)
        })?;
        if changed {
            self.notify(id, to != "running");
        }
        Ok(changed)
    }

    pub fn status(&self, id: &str) -> Result<Option<Value>> {
        let row = self
            .db()
            .query_row("SELECT status,progress FROM jobs WHERE id=?1", [id], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })
            .optional()?;
        let Some((status, data)) = row else {
            return Ok(None);
        };
        let progress: Value = serde_json::from_str(&data)?;
        Ok(Some(json!({"id":id,"status":status,"progress":progress})))
    }

    pub fn list(&self) -> Result<Value> {
        let db = self.db();
        let mut counts = db.prepare("SELECT status,COUNT(*) FROM jobs GROUP BY status")?;
        let counts = counts
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, u64>(1)?)))?
            .collect::<rusqlite::Result<std::collections::BTreeMap<_, _>>>()?;
        let mut stmt = db.prepare(
            "SELECT id,status,json_extract(progress,'$.round'),json_extract(progress,'$.calls')
             FROM jobs ORDER BY seq DESC LIMIT 100",
        )?;
        let jobs = stmt
            .query_map([], |r| {
                let id: String = r.get(0)?;
                let status: String = r.get(1)?;
                let round: u32 = r.get(2)?;
                let calls: u32 = r.get(3)?;
                Ok(json!({"id":id,"status":status,"round":round,"calls":calls}))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(json!({"counts":counts,"jobs":jobs}))
    }

    fn notify(&self, id: &str, done: bool) {
        let mut listeners = self.listeners.lock().unwrap();
        if let Some(tx) = listeners.get(id) {
            tx.send_replace(());
        }
        if done {
            listeners.remove(id);
        }
    }

    pub fn subscribe(&self, id: &str) -> Result<Option<watch::Receiver<()>>> {
        let db = self.db();
        // Register under the same lock as notify so a terminal commit cannot be missed.
        let mut listeners = self.listeners.lock().unwrap();
        let Some(status) = db
            .query_row("SELECT status FROM jobs WHERE id=?1", [id], |r| {
                r.get::<_, String>(0)
            })
            .optional()?
        else {
            return Ok(None);
        };
        let rx = if matches!(status.as_str(), "queued" | "running") {
            listeners
                .entry(id.to_owned())
                .or_insert_with(|| watch::channel(()).0)
                .subscribe()
        } else {
            watch::channel(()).1
        };
        Ok(Some(rx))
    }

    pub fn events(&self, id: &str, after: i64) -> Result<Vec<(i64, String, String)>> {
        let db = self.db();
        let mut stmt = db.prepare(
            "SELECT seq,status,detail FROM events WHERE job=?1 AND seq>?2 ORDER BY seq LIMIT 32",
        )?;
        let rows = stmt
            .query_map(params![id, after], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?))
            })?
            .collect::<rusqlite::Result<_>>()?;
        Ok(rows)
    }
}
