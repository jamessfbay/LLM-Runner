//! Run an operator-defined compiler/test command in a fresh, networkless container.
use super::*;
use crate::backend;
use std::time::Duration;
use tokio::task::JoinSet;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Check {
    image: String,
    source_pointer: String,
    command: String,
    expected_stdout: String,
    timeout_seconds: u64,
}

#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Report {
    status: String,
    diagnostic: String,
}

impl Check {
    pub fn prepare(&mut self) -> Result<()> {
        ensure!(
            self.source_pointer.starts_with('/')
                && (1..=120).contains(&self.timeout_seconds)
                && !self.command.trim().is_empty()
                && self.command.len() <= 32768
                && !self.command.contains('\0')
                && !self.expected_stdout.is_empty(),
            "invalid code_check policy"
        );
        self.image = verifier::image_id(&self.image, true)?;
        Ok(())
    }

    fn run(&self, name: &str, output: &Value) -> Result<Report> {
        let Some(source) = output
            .pointer(&self.source_pointer)
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
        else {
            return Ok(Report {
                status: "missing_source".into(),
                diagnostic: String::new(),
            });
        };
        let (exit, stdout) = backend::container(
            name,
            &self.image,
            Some("/bin/sh"),
            &["-ec".into(), self.command.clone()],
            source.as_bytes(),
            Duration::from_secs(self.timeout_seconds),
        )?;
        // Only declared failures are repairable. Docker/runner failures stop the job.
        let status = match exit.code() {
            Some(0) if stdout == self.expected_stdout.as_bytes() => "passed",
            Some(0) => "wrong_output",
            Some(10) => "compile_failed",
            Some(11) => "tests_failed",
            _ => anyhow::bail!("code check infrastructure failure"),
        };
        let diagnostic = if status == "passed" {
            String::new()
        } else {
            String::from_utf8_lossy(&stdout[..stdout.len().min(2048)]).into_owned()
        };
        Ok(Report {
            status: status.into(),
            diagnostic,
        })
    }
}

impl Team {
    pub(super) async fn check_candidates(
        self: &Arc<Self>,
        job: &str,
        candidates: &mut [Candidate],
    ) -> Result<()> {
        let mut tasks = JoinSet::new();
        for (i, candidate) in candidates.iter().enumerate() {
            if !candidate.schema_valid || !candidate.failed.is_empty() {
                continue;
            }
            let permit = self.engine.slots.clone().acquire_owned().await?;
            let team = self.clone();
            let id = job.to_owned();
            let key = sha(format!("{job}:{}:{}", candidate.round, candidate.member));
            let name = format!("runner-check-{}-{}", std::process::id(), &key[..24]);
            let output = candidate.output.clone();
            tasks.spawn_blocking(move || -> Result<_> {
                let _permit = permit;
                ensure!(team.queue.running(&id)?, "cancelled");
                let report = team
                    .profile
                    .code_check
                    .as_ref()
                    .unwrap()
                    .run(&name, &output)?;
                Ok((i, report))
            });
        }
        let mut failed = false;
        while let Some(result) = tasks.join_next().await {
            if let Ok(Ok((i, report))) = result {
                if report.status != "passed" {
                    candidates[i].failed.push(format!("code:{}", report.status));
                }
                candidates[i].check = Some(report);
            } else {
                failed = true;
            }
        }
        ensure!(!failed, "code check interrupted");
        Ok(())
    }
}
