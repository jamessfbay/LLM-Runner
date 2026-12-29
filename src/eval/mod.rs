mod atif;
mod task;
mod verifier;

use crate::{
    binding, execute, receipt_key, sha,
    storage::{Store, SyncMode, Writer},
    Config, Conflict, DispatchFailed, Receipt, Request,
};
use anyhow::{ensure, Context, Result};
use clap::{Args, Subcommand};
use serde::Serialize;
use serde_json::{json, Value};
use std::{
    fs::{self, File},
    io,
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
    time::Instant,
};
use task::Task;
use verifier::Rewards;

#[derive(Subcommand)]
pub enum Command {
    /// Run or resume a dataset against this deployment.
    Eval(Options),
    /// Score persisted outputs only. Never dispatch a backend request.
    Regrade(Options),
}

#[derive(Args)]
pub struct Options {
    #[arg(long)]
    dataset: PathBuf,
    /// Stable job ID. Choose a fresh one for an independent experiment.
    #[arg(long)]
    job: String,
    #[arg(long,default_value_t=1,value_parser=clap::value_parser!(u16).range(1..=1000))]
    attempts: u16,
    /// Opt in to running tests/test.sh in this preinstalled local Docker image.
    #[arg(long)]
    verifier_image: Option<String>,
    /// Include the prompt and output in a private ATIF v2 transcript per trial.
    #[arg(long)]
    atif: bool,
    /// Return nonzero below this average reward. Invalid trials always fail the job.
    #[arg(long, default_value_t = 1.0)]
    min_score: f64,
}

fn identifier(name: &str) -> Result<()> {
    ensure!(
        (1..=80).contains(&name.len())
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-'),
        "expected a 1-80 character ASCII identifier with letters, digits, _ or -"
    );
    Ok(())
}

struct Job<'a> {
    config: &'a Config,
    store: &'a Store,
    writer: Writer,
    dir: PathBuf,
    opts: &'a Options,
    regrade: bool,
}

#[derive(Serialize)]
struct Trial {
    task: String,
    attempt: u16,
    request_id: String,
    source: Option<&'static str>,
    output_sha256: Option<String>,
    usage_tokens: Option<u64>,
    execution_ms: Option<f64>,
    verification_ms: Option<f64>,
    schema_valid: Option<bool>,
    rewards: Rewards,
    score: Option<f64>,
    error: Option<&'static str>,
}

impl Job<'_> {
    fn prepare(&self, tasks: &[Task]) -> Result<File> {
        let manifest = self.dir.join("manifest.json");
        if !self.regrade {
            fs::create_dir_all(&self.dir)?;
        }
        let lock = File::open(&self.dir).context("job does not exist")?;
        lock.try_lock().context("job already running")?;
        // Pin the complete input set before the first dispatch. A changed grader
        // can be used offline, but cannot silently replace the original benchmark.
        let inputs = tasks
            .iter()
            .map(|task| {
                let first = task.request(self.config, &self.opts.job, 1);
                Ok(json!({"task":task.name,"binding":binding(self.config,&first)?}))
            })
            .collect::<Result<Vec<_>>>()?;
        let identity = json!({"attempts":self.opts.attempts,"tasks":inputs});
        let graders = tasks.iter().map(|t| &t.verifier.digest).collect::<Vec<_>>();
        if manifest.try_exists()? {
            let saved: Value = serde_json::from_reader(File::open(manifest)?)?;
            ensure!(
                saved["inputs"] == identity,
                "job inputs changed, use a new job ID or restore original inputs"
            );
            ensure!(
                self.regrade || saved["graders"] == json!(graders),
                "grading rules changed, use regrade or a new job ID"
            );
        } else {
            ensure!(!self.regrade, "job manifest missing");
            self.writer.save(
                &manifest,
                &serde_json::to_vec(&json!({"inputs":identity,"graders":graders}))?,
            )?;
        }
        Ok(lock)
    }

    fn obtain(&self, request: &Request) -> Result<Receipt> {
        if self.regrade {
            let bytes = self
                .store
                .read(&self.config.state, &receipt_key(request)?)?;
            return Ok(Receipt {
                bytes,
                replay: true,
            });
        }
        execute(self.config, self.store, request)
    }

    fn trial(&self, task: &Task, attempt: u16) -> Result<Trial> {
        let request = task.request(self.config, &self.opts.job, attempt);
        let mut trial = Trial {
            task: task.name.clone(),
            attempt,
            request_id: request.request_id.clone(),
            source: None,
            output_sha256: None,
            usage_tokens: None,
            execution_ms: None,
            verification_ms: None,
            schema_valid: None,
            rewards: Rewards::new(),
            score: None,
            error: None,
        };
        let start = Instant::now();
        let result = self.obtain(&request);
        let elapsed = start.elapsed().as_secs_f64() * 1000.0;
        let receipt = match result {
            Ok(receipt) => receipt,
            Err(e) => {
                trial.error = Some(match e.downcast_ref::<Conflict>() {
                    Some(Conflict::Binding) => "binding_conflict",
                    Some(Conflict::Running) => "running",
                    Some(Conflict::Pending) => "pending",
                    None if e.is::<DispatchFailed>() => "unconfirmed",
                    None if self.regrade => "receipt_unavailable",
                    None => "execution_error",
                });
                return Ok(trial);
            }
        };
        let Ok(saved) = serde_json::from_slice::<Value>(&receipt.bytes) else {
            trial.error = Some("invalid_receipt");
            return Ok(trial);
        };
        if saved["binding"] != binding(self.config, &request)?
            || saved["request_id"] != request.request_id
        {
            trial.error = Some("binding_conflict");
            return Ok(trial);
        }
        if saved["status"] != "returned" {
            trial.error = Some("pending");
            return Ok(trial);
        }
        let output = &saved["output"];
        let digest = sha(serde_json::to_vec(output)?);
        if !output.is_object() || saved["output_sha256"] != digest {
            trial.error = Some("invalid_receipt");
            return Ok(trial);
        }
        trial.source = Some(if self.regrade {
            "regrade"
        } else if receipt.replay {
            "replay"
        } else {
            "backend"
        });
        trial.output_sha256 = Some(digest);
        trial.usage_tokens = saved["usage_tokens"].as_u64();
        if !receipt.replay {
            trial.execution_ms = Some(elapsed);
        }
        if self.opts.atif {
            let path = self
                .dir
                .join(format!("{}.{}.atif.jsonl", task.name, attempt));
            self.writer
                .save(&path, &atif::export(self.config, &request, &saved)?)?;
        }
        let started = Instant::now();
        let grade = task.verifier.grade(output);
        trial.verification_ms = Some(started.elapsed().as_secs_f64() * 1000.0);
        match grade {
            Ok((valid, rewards)) => {
                trial.schema_valid = Some(valid);
                trial.score = Some(if valid {
                    rewards.values().sum::<f64>() / rewards.len() as f64
                } else {
                    0.0
                });
                trial.rewards = rewards;
            }
            Err(_) => trial.error = Some("verifier_error"),
        }
        Ok(trial)
    }

    fn schedule(&self, tasks: &[Task], capacity: usize) -> Result<Vec<Trial>> {
        let attempts = usize::from(self.opts.attempts);
        let total = tasks.len() * attempts;
        // Keep pooled HTTP connections alive across all scoped worker threads.
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()?;
        let cursor = AtomicUsize::new(0);
        let mut trials = Vec::with_capacity(total);
        std::thread::scope(|scope| -> Result<()> {
            let workers = (0..capacity.min(total))
                .map(|_| {
                    scope.spawn(|| {
                        let _runtime = runtime.enter();
                        let mut results = vec![];
                        loop {
                            let i = cursor.fetch_add(1, Ordering::Relaxed);
                            if i >= total {
                                break;
                            }
                            results
                                .push(self.trial(&tasks[i / attempts], (i % attempts + 1) as u16)?);
                        }
                        Ok::<_, anyhow::Error>(results)
                    })
                })
                .collect::<Vec<_>>();
            for worker in workers {
                trials.extend(
                    worker
                        .join()
                        .map_err(|_| anyhow::anyhow!("trial worker failed"))??,
                );
            }
            Ok(())
        })?;
        trials.sort_by(|a, b| (&a.task, a.attempt).cmp(&(&b.task, b.attempt)));
        Ok(trials)
    }
}

impl Command {
    pub fn run(
        &self,
        config: &Config,
        store: &Store,
        sync: SyncMode,
        capacity: usize,
    ) -> Result<()> {
        let regrade = matches!(self, Self::Regrade(_));
        let (Self::Eval(opts) | Self::Regrade(opts)) = self;
        identifier(&opts.job)?;
        ensure!(
            (0.0..=1.0).contains(&opts.min_score),
            "min-score must be in [0,1]"
        );
        let image = opts
            .verifier_image
            .as_deref()
            .map(verifier::image_id)
            .transpose()?;
        let tasks = task::dataset(
            &opts.dataset,
            config,
            &opts.job,
            opts.attempts,
            image.as_deref(),
        )?;
        let job = Job {
            config,
            store,
            writer: Writer::new(sync),
            dir: config.state.join("jobs").join(&opts.job),
            opts,
            regrade,
        };
        let _lock = job.prepare(&tasks)?;
        let trials = job.schedule(&tasks, capacity)?;
        let mut times = trials
            .iter()
            .filter_map(|t| t.execution_ms)
            .collect::<Vec<_>>();
        times.sort_by(f64::total_cmp);
        let percentile = |p: usize| {
            times
                .get((times.len() * p).div_ceil(100).saturating_sub(1))
                .copied()
        };
        let valid = trials.iter().filter(|t| t.score.is_some()).count();
        let mean =
            (valid > 0).then(|| trials.iter().filter_map(|t| t.score).sum::<f64>() / valid as f64);
        let passed = valid == trials.len() && mean.is_some_and(|m| m >= opts.min_score);
        let graders = tasks
            .iter()
            .map(|t| (&t.name, &t.verifier.digest))
            .collect::<std::collections::BTreeMap<_, _>>();
        let fresh = trials.iter().filter(|t| t.execution_ms.is_some());
        let tokens = fresh
            .clone()
            .filter_map(|t| t.usage_tokens)
            .try_fold(0u64, u64::checked_add);
        let unknown_usage = fresh.filter(|t| t.usage_tokens.is_none()).count();
        let report = json!({
            "job":opts.job,"agent":config.agent,"model":config.model,"revision":config.revision,
            "regrade":regrade,"graders":graders,"min_score":opts.min_score,"passed":passed,
            "total":trials.len(),"valid":valid,"invalid":trials.len()-valid,"mean_reward":mean,
            "replayed":trials.iter().filter(|t|t.source==Some("replay")).count(),
            "fresh_p50_ms":percentile(50),"fresh_p95_ms":percentile(95),
            "known_fresh_tokens":tokens,"unknown_fresh_usage":unknown_usage,
            "trials":trials
        });
        let file = if regrade {
            "regrade.json"
        } else if trials.iter().all(|t| t.source == Some("replay"))
            && job.dir.join("result.json").try_exists()?
        {
            "replay.json"
        } else {
            "result.json"
        };
        job.writer
            .save(&job.dir.join(file), &serde_json::to_vec_pretty(&report)?)?;
        serde_json::to_writer(io::stdout().lock(), &report)?;
        println!();
        ensure!(
            passed,
            "job did not meet the quality threshold or has invalid trials"
        );
        Ok(())
    }
}
