//! Reuse stopped containers only. A new process and fresh tmpfs mounts for every grade.
use super::verifier::{parse_rewards, Rewards};
use crate::backend;
use anyhow::{ensure, Context, Result};
use std::{fs, os::unix::fs::PermissionsExt, process::Command, sync::Mutex, time::Duration};

pub struct Pool {
    limit: usize,
    idle: Mutex<Vec<Slot>>,
}

struct Slot {
    dir: tempfile::TempDir,
    id: Option<String>,
}

impl Pool {
    pub fn new(limit: usize) -> Self {
        Self {
            limit,
            idle: Mutex::new(Vec::new()),
        }
    }

    pub fn grade(&self, image: &str, script: &[u8], output: &[u8]) -> Result<Rewards> {
        let cached = self.idle.lock().unwrap().pop();
        let mut slot = match cached {
            Some(slot) => slot,
            None => Slot {
                dir: tempfile::Builder::new().prefix("llm-grader-").tempdir()?,
                id: None,
            },
        };
        let rewards = slot.run(image, script, output, self.limit > 0)?;
        if self.limit > 0 {
            // No plaintext inputs retained while the container is idle.
            fs::write(slot.dir.path().join("output.json"), [])?;
            fs::write(slot.dir.path().join("test.sh"), [])?;
            let mut idle = self.idle.lock().unwrap();
            if idle.len() < self.limit {
                idle.push(slot);
            }
        }
        Ok(rewards)
    }
}

impl Slot {
    fn run(&mut self, image: &str, script: &[u8], output: &[u8], pool: bool) -> Result<Rewards> {
        let dir = self.dir.path().canonicalize()?;
        let mut cmd = Command::new("docker");
        let cid = dir.join("cid");
        if let Some(id) = &self.id {
            cmd.args(["start", "--attach", id]);
        } else {
            cmd.arg("run").arg("--cidfile").arg(&cid);
            if !pool {
                cmd.arg("--rm");
            }
            cmd.args([
                "--pull=never",
                "--network=none",
                "--read-only",
                "--log-driver=none",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user=65534:65534",
                "--memory=256m",
                "--cpus=1",
                "--pids-limit=64",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=16m,mode=1777,uid=65534,gid=65534",
                "--tmpfs",
                "/logs/verifier:rw,nosuid,nodev,noexec,size=1m,mode=1777,uid=65534,gid=65534",
            ]);
        }
        for (file, target, data) in [
            ("test.sh", "/tests/test.sh", script),
            ("output.json", "/app/output.json", output),
        ] {
            let path = dir.join(file);
            fs::write(&path, data)?;
            if self.id.is_none() {
                fs::set_permissions(&path, fs::Permissions::from_mode(0o644))?;
                cmd.arg("--mount").arg(format!(
                    "type=bind,source={},target={target},readonly",
                    path.display()
                ));
            }
        }
        if self.id.is_none() {
            cmd.args([
                "--workdir=/app",
                "--entrypoint=/bin/sh",
                image,
                "-ec",
                "timeout 30 sh /tests/test.sh >/dev/null 2>&1
             if [ -f /logs/verifier/reward.json ]; then
                 cat /logs/verifier/reward.json
             else
                 cat /logs/verifier/reward.txt
             fi",
            ]);
        }
        let result = backend::execute(&mut cmd, &[], Duration::from_secs(45));
        if self.id.is_none() && (pool || result.is_err()) {
            let id = fs::read_to_string(cid).context("missing verifier container id")?;
            let id = id.trim();
            ensure!(
                id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit()),
                "bad container id"
            );
            self.id = Some(id.to_owned());
        }
        parse_rewards(&result?)
    }
}

impl Drop for Slot {
    fn drop(&mut self) {
        if let Some(id) = &self.id {
            let mut cmd = Command::new("docker");
            cmd.args(["rm", "-f", id]);
            if backend::execute(&mut cmd, &[], Duration::from_secs(10)).is_err() {
                eprintln!("Check verifier container cleanup: {id}");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    #[ignore = "requires Docker and cached debian:bookworm-slim"]
    fn restart_keeps_the_container_but_resets_trial_state() {
        let image = super::super::verifier::image_id("debian:bookworm-slim", true).unwrap();
        let pool = Pool::new(1);
        let script = b"set -eu
            test ! -w /app/output.json
            grep -q first /app/output.json
            touch /tmp/marker
            echo 1 >/logs/verifier/reward.txt";
        let first = pool
            .grade(&image, script, br#"{"input":"first-long-value"}"#)
            .unwrap();
        assert_eq!(first["reward"], 1.0);
        let id = pool.idle.lock().unwrap()[0].id.clone();
        let script = b"set -eu
            test ! -e /tmp/marker
            test ! -e /logs/verifier/reward.txt
            grep -Fxq '22' /app/output.json
            echo 0 >/logs/verifier/reward.txt";
        let second = pool.grade(&image, script, b"22").unwrap();
        assert_eq!(second["reward"], 0.0);
        assert_eq!(id, pool.idle.lock().unwrap()[0].id);
        assert!(pool.grade(&image, b"exit 1", b"{}").is_err());
        assert!(pool.idle.lock().unwrap().is_empty());
    }
}
