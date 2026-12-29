//! Amortize the durable barrier over writes already waiting. No batching timer.
use anyhow::{Context, Result};
use rusqlite::{Connection, Transaction};
use std::sync::mpsc::{sync_channel, SyncSender};

type Ack = Box<dyn FnOnce() + Send>;
type Write = Box<dyn FnOnce(&Transaction) -> Result<Ack> + Send>;

pub(super) struct Writer {
    sender: Option<SyncSender<Write>>,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl Writer {
    pub fn start(mut db: Connection) -> Result<Self> {
        let (tx, rx) = sync_channel::<Write>(256);
        let handle = std::thread::Builder::new()
            .name("team-writer".into())
            .spawn(move || {
                while let Ok(first) = rx.recv() {
                    let writes = std::iter::once(first).chain(rx.try_iter().take(31));
                    let committed = (|| -> Result<_> {
                        let tx = db.transaction()?;
                        let acks = writes.map(|write| write(&tx)).collect::<Result<Vec<_>>>()?;
                        tx.commit()?;
                        Ok(acks)
                    })();
                    // Dropping an ack disconnects its caller on rollback.
                    match committed {
                        Ok(acks) => {
                            for ack in acks {
                                ack()
                            }
                        }
                        Err(err) => eprintln!("team queue transaction failed: {err}"),
                    }
                }
            })?;
        Ok(Self {
            sender: Some(tx),
            handle: Some(handle),
        })
    }

    pub fn write<T: Send + 'static>(
        &self,
        action: impl FnOnce(&Transaction) -> Result<T> + Send + 'static,
    ) -> Result<T> {
        let (tx, rx) = sync_channel(1);
        self.sender
            .as_ref()
            .context("writer closed")?
            .send(Box::new(move |conn| {
                let result = action(conn)?;
                Ok(Box::new(move || {
                    let _ = tx.send(result);
                }))
            }))
            .map_err(|_| anyhow::anyhow!("team writer unavailable"))?;
        rx.recv().context("team transaction aborted")
    }
}

impl Drop for Writer {
    fn drop(&mut self) {
        drop(self.sender.take());
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}
