use anyhow::{ensure, Context, Result};
use clap::ValueEnum;
use rusqlite::{params, Connection};
use std::{
    fs,
    os::unix::fs::{DirBuilderExt, PermissionsExt},
    sync::Mutex,
};
use std::{
    fs::File,
    io::{self, Write},
    os::fd::AsRawFd,
    path::Path,
};

#[derive(Clone, Copy, ValueEnum, Default, PartialEq)]
pub enum StoreMode {
    #[default]
    Files,
    Wal,
}

pub enum Store {
    Files(Writer),
    Wal(Mutex<Connection>),
}

pub enum Claim {
    Existing(Vec<u8>),
    Acquired(Option<File>),
}

impl Store {
    pub fn open(root: &Path, mode: StoreMode, sync: SyncMode) -> Result<Self> {
        ensure!(root.is_absolute(), "absolute state path required");
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(root)?;
        let meta = fs::symlink_metadata(root)?;
        ensure!(
            meta.is_dir() && meta.permissions().mode() & 0o077 == 0,
            "private state directory required"
        );
        // Never start a second idempotency namespace in an existing deployment.
        let dir = File::open(root)?;
        dir.lock()?;
        let db = root.join("receipts.sqlite3");
        let files = root.join(".files");
        if mode == StoreMode::Files {
            ensure!(!db.try_exists()?, "state is already bound to --store wal");
            if !files.try_exists()? {
                File::create_new(files)?;
            }
            return Ok(Self::Files(Writer::new(sync)));
        }
        ensure!(
            !files.try_exists()? && (db.try_exists()? || fs::read_dir(root)?.next().is_none()),
            "WAL requires a separate empty state directory"
        );
        let conn = Connection::open(db)?;
        let journal: String = conn.query_row("PRAGMA journal_mode=WAL", [], |row| row.get(0))?;
        ensure!(journal == "wal", "SQLite WAL unavailable");
        conn.pragma_update(None, "fullfsync", matches!(sync, SyncMode::Full))?;
        conn.execute_batch(
            "PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS receipts (
                id TEXT PRIMARY KEY, body BLOB NOT NULL, finished INTEGER NOT NULL
            ) WITHOUT ROWID;",
        )?;
        Ok(Self::Wal(Mutex::new(conn)))
    }

    // Regrading must never claim a missing receipt or start an inference.
    pub fn read(&self, root: &Path, key: &str) -> Result<Vec<u8>> {
        match self {
            Self::Files(_) => Ok(fs::read(root.join(format!("{key}.json")))?),
            Self::Wal(conn) => Ok(conn
                .lock()
                .map_err(|_| io::Error::other("database unavailable"))?
                .query_row("SELECT body FROM receipts WHERE id=?1", [key], |r| r.get(0))?),
        }
    }

    pub fn begin(&self, root: &Path, key: &str, pending: &[u8]) -> Result<Claim> {
        match self {
            Self::Files(writer) => {
                let lock = File::options()
                    .create(true)
                    .truncate(false)
                    .write(true)
                    .open(root.join(format!("{key}.lock")))?;
                lock.try_lock().context(super::Conflict::Running)?;
                let path = root.join(format!("{key}.json"));
                if path.try_exists()? {
                    return Ok(Claim::Existing(fs::read(path)?));
                }
                writer.save(&path, pending)?;
                Ok(Claim::Acquired(Some(lock)))
            }
            Self::Wal(conn) => {
                let conn = conn
                    .lock()
                    .map_err(|_| io::Error::other("database unavailable"))?;
                // Commit before dispatch. The mutex is never held across an agent call.
                let inserted = conn.execute(
                    "INSERT INTO receipts VALUES (?1, ?2, 0) ON CONFLICT(id) DO NOTHING",
                    params![key, pending],
                )?;
                if inserted == 0 {
                    return Ok(Claim::Existing(conn.query_row(
                        "SELECT body FROM receipts WHERE id=?1",
                        [key],
                        |r| r.get(0),
                    )?));
                }
                Ok(Claim::Acquired(None))
            }
        }
    }

    pub fn finish(&self, root: &Path, key: &str, pending: &[u8], bytes: &[u8]) -> Result<()> {
        match self {
            Self::Files(writer) => writer.save(&root.join(format!("{key}.json")), bytes),
            Self::Wal(conn) => {
                let conn = conn
                    .lock()
                    .map_err(|_| io::Error::other("database unavailable"))?;
                let updated = conn.execute(
                    "UPDATE receipts SET body=?1, finished=1 WHERE id=?2 AND finished=0 AND body=?3",
                    params![bytes, key, pending])?;
                ensure!(updated == 1, "pending receipt changed");
                Ok(())
            }
        }
    }
}

#[derive(Clone, Copy, ValueEnum, Default)]
pub enum SyncMode {
    #[default]
    Full,
    Fsync,
}

pub struct Writer {
    mode: SyncMode,
    #[cfg(target_os = "macos")]
    barrier: mac::Barrier,
}

impl Writer {
    pub fn new(mode: SyncMode) -> Self {
        Self {
            mode,
            #[cfg(target_os = "macos")]
            barrier: mac::Barrier::default(),
        }
    }

    fn sync(&self, file: &File) -> io::Result<()> {
        match self.mode {
            SyncMode::Fsync => fsync(file),
            #[cfg(target_os = "macos")]
            SyncMode::Full => self.barrier.flush(file),
            #[cfg(not(target_os = "macos"))]
            SyncMode::Full => file.sync_all(),
        }
    }

    pub fn save(&self, path: &Path, bytes: &[u8]) -> Result<()> {
        let dir = path.parent().unwrap();
        let mut tmp = tempfile::NamedTempFile::new_in(dir)?;
        tmp.write_all(bytes)?;
        self.sync(tmp.as_file())?;
        tmp.persist(path)?;
        self.sync(&File::open(dir)?)?;
        Ok(())
    }
}

fn fsync(file: &File) -> io::Result<()> {
    // SAFETY: the borrowed file keeps the descriptor alive through the call.
    if unsafe { libc::fsync(file.as_raw_fd()) } == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

#[cfg(target_os = "macos")]
mod mac {
    use super::*;
    use std::sync::{
        atomic::{AtomicU64, Ordering},
        Mutex,
    };

    // A Writer serves one state directory on one volume. First fsync each fd.
    // F_FULLFSYNC then flushes the drive cache for all already-issued tickets.
    #[derive(Default)]
    pub(super) struct Barrier {
        issued: AtomicU64,
        flushed: Mutex<u64>,
    }

    impl Barrier {
        pub(super) fn flush(&self, file: &File) -> io::Result<()> {
            fsync(file)?;
            let ticket = self.issued.fetch_add(1, Ordering::SeqCst) + 1;
            let mut flushed = self
                .flushed
                .lock()
                .map_err(|_| io::Error::other("flush failed"))?;
            if *flushed < ticket {
                let through = self.issued.load(Ordering::SeqCst);
                // SAFETY: descriptor remains live. Never advance on a failed barrier.
                if unsafe { libc::fcntl(file.as_raw_fd(), libc::F_FULLFSYNC) } == -1 {
                    return Err(io::Error::last_os_error());
                }
                *flushed = through;
            }
            Ok(())
        }
    }
}
