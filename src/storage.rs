mod wal;
use anyhow::{ensure, Context, Result};
use clap::ValueEnum;
use rusqlite::Connection;
use std::{
    fs,
    os::unix::fs::{DirBuilderExt, PermissionsExt},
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
    Wal(wal::Wal),
}

pub enum Claim {
    Existing(Vec<u8>),
    Acquired(Option<File>),
}

// Offline export must never initialize a store or claim a missing request.
pub fn read_existing(root: &Path, mode: StoreMode, key: &str) -> Result<Vec<u8>> {
    let meta = fs::symlink_metadata(root)?;
    ensure!(
        root.is_absolute() && meta.is_dir() && meta.permissions().mode() & 0o077 == 0,
        "private state directory required"
    );
    let db = root.join("receipts.sqlite3");
    match mode {
        StoreMode::Files => {
            ensure!(
                root.join(".files").is_file() && !db.try_exists()?,
                "expected file store"
            );
            Ok(fs::read(root.join(format!("{key}.json")))?)
        }
        StoreMode::Wal => {
            ensure!(!root.join(".files").try_exists()?, "expected WAL store");
            let conn = Connection::open_with_flags(db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
            Ok(conn.query_row(
                "SELECT body FROM receipts WHERE id=?1 AND finished=1",
                [key],
                |row| row.get(0),
            )?)
        }
    }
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
        Ok(Self::Wal(wal::Wal::new(conn)?))
    }

    // Regrading must never claim a missing receipt or start an inference.
    pub fn read(&self, root: &Path, key: &str) -> Result<Vec<u8>> {
        match self {
            Self::Files(_) => Ok(fs::read(root.join(format!("{key}.json")))?),
            Self::Wal(conn) => conn.read(key),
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
            Self::Wal(conn) => conn.begin(key, pending),
        }
    }

    pub fn finish(&self, root: &Path, key: &str, pending: &[u8], bytes: &[u8]) -> Result<()> {
        match self {
            Self::Files(writer) => writer.save(&root.join(format!("{key}.json")), bytes),
            Self::Wal(conn) => conn.finish(key, pending, bytes),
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

    // Compare bytes, not just timestamps. Repair truncated or changed exports.
    pub fn save_if_changed(&self, path: &Path, bytes: &[u8]) -> Result<bool> {
        if let Ok(meta) = fs::symlink_metadata(path) {
            if meta.is_file() && meta.len() == bytes.len() as u64 && fs::read(path)? == bytes {
                return Ok(true);
            }
        }
        self.save(path, bytes)?;
        Ok(false)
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
