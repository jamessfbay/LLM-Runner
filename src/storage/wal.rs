//! One SQLite writer groups queued operations without a batching timer.
use super::Claim;
use anyhow::{ensure, Context, Result};
use rusqlite::{params, Connection};
use std::sync::mpsc::{sync_channel, SyncSender};

pub struct Wal {
    sender: Option<SyncSender<Message>>,
    worker: Option<std::thread::JoinHandle<()>>,
}

enum Operation {
    Claim(Vec<u8>),
    Finish { pending: Vec<u8>, body: Vec<u8> },
    Read,
}

struct Message {
    key: String,
    op: Operation,
    reply: SyncSender<Result<Option<Vec<u8>>>>,
}

impl Drop for Wal {
    fn drop(&mut self) {
        // Close the queue and let SQLite checkpoint before a short-lived CLI exits.
        drop(self.sender.take());
        if let Some(handle) = self.worker.take() {
            let _ = handle.join();
        }
    }
}

impl Wal {
    pub(super) fn new(mut conn: Connection) -> Result<Self> {
        let (sender, receiver) = sync_channel(256);
        let worker = std::thread::Builder::new()
            .name("receipt-writer".into())
            .spawn(move || {
                while let Ok(first) = receiver.recv() {
                    let mut batch = vec![first];
                    batch.extend(receiver.try_iter().take(31));
                    let outcome = transact(&mut conn, &batch);
                    // Never acknowledge a claim or a completion until commit succeeds.
                    match outcome {
                        Ok(results) => {
                            for (item, result) in batch.into_iter().zip(results) {
                                let _ = item.reply.send(Ok(result));
                            }
                        }
                        Err(error) => {
                            for item in batch {
                                let _ = item
                                    .reply
                                    .send(Err(anyhow::anyhow!("receipt transaction: {error}")));
                            }
                        }
                    }
                }
            })?;
        Ok(Self {
            sender: Some(sender),
            worker: Some(worker),
        })
    }

    fn send(&self, key: &str, op: Operation) -> Result<Option<Vec<u8>>> {
        let (reply, rx) = sync_channel(1);
        self.sender
            .as_ref()
            .context("writer closed")?
            .send(Message {
                key: key.into(),
                op,
                reply,
            })
            .map_err(|_| anyhow::anyhow!("writer unavailable"))?;
        rx.recv().context("writer stopped")?
    }

    pub(super) fn read(&self, key: &str) -> Result<Vec<u8>> {
        self.send(key, Operation::Read)?.context("missing receipt")
    }

    pub(super) fn begin(&self, key: &str, pending: &[u8]) -> Result<Claim> {
        Ok(match self.send(key, Operation::Claim(pending.to_vec()))? {
            Some(body) => Claim::Existing(body),
            None => Claim::Acquired(None),
        })
    }

    pub(super) fn finish(&self, key: &str, pending: &[u8], body: &[u8]) -> Result<()> {
        self.send(
            key,
            Operation::Finish {
                pending: pending.to_vec(),
                body: body.to_vec(),
            },
        )?;
        Ok(())
    }
}

fn transact(conn: &mut Connection, batch: &[Message]) -> Result<Vec<Option<Vec<u8>>>> {
    use rusqlite::{OptionalExtension, TransactionBehavior};
    let behavior = if batch.iter().all(|m| matches!(m.op, Operation::Read)) {
        TransactionBehavior::Deferred
    } else {
        TransactionBehavior::Immediate
    };
    let tx = conn.transaction_with_behavior(behavior)?;
    let mut results = Vec::with_capacity(batch.len());
    for msg in batch {
        let key = &msg.key;
        let read = || {
            tx.prepare_cached("SELECT body FROM receipts WHERE id=?1")?
                .query_row([key], |row| row.get(0))
                .optional()
        };
        let result = match &msg.op {
            Operation::Read => read()?,
            Operation::Claim(body) => {
                let inserted = tx
                    .prepare_cached(
                        "INSERT INTO receipts VALUES (?1,?2,0) ON CONFLICT(id) DO NOTHING",
                    )?
                    .execute(params![key, body])?;
                if inserted == 1 {
                    None
                } else {
                    Some(read()?.context("missing existing receipt")?)
                }
            }
            Operation::Finish { pending, body } => {
                let updated = tx
                    .prepare_cached(
                        "UPDATE receipts SET body=?1, finished=1
                     WHERE id=?2 AND finished=0 AND body=?3",
                    )?
                    .execute(params![body, key, pending])?;
                ensure!(updated == 1, "pending receipt changed");
                None
            }
        };
        results.push(result);
    }
    tx.commit()?;
    Ok(results)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn duplicate_claims_and_rollback_are_atomic() {
        let mut db = Connection::open_in_memory().unwrap();
        db.execute_batch("CREATE TABLE receipts(id TEXT PRIMARY KEY, body BLOB, finished INTEGER)")
            .unwrap();
        let message = |key: &str, op| Message {
            key: key.into(),
            op,
            reply: sync_channel(1).0,
        };
        let claim = || message("a", Operation::Claim(vec![1]));
        assert_eq!(
            transact(&mut db, &[claim(), claim()]).unwrap(),
            vec![None, Some(vec![1])]
        );
        let bad = message(
            "a",
            Operation::Finish {
                pending: vec![9],
                body: vec![2],
            },
        );
        assert!(transact(&mut db, &[message("b", Operation::Claim(vec![1])), bad]).is_err());
        assert_eq!(
            transact(&mut db, &[message("b", Operation::Read), claim()]).unwrap(),
            vec![None, Some(vec![1])]
        );
    }
}
