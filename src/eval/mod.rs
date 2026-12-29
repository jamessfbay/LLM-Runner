mod atif;
pub(crate) mod rules;
mod sandbox;
mod task;
pub(crate) mod verifier;

use crate::{
    binding, execute, receipt_key, sha, storage::Writer, Conflict, DispatchFailed, Engine, Receipt,
    Request,
};
use anyhow::{ensure, Context, Result};
use clap::{Args, Subcommand};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    fs::{self, File},
    io,
    path::PathBuf,
    sync::Arc,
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
    /// Opt in to running tests/test.sh in this preinstalled local Docker image.
    #[arg(long)]
    verifier_image: Option<String>,
    #[command(flatten)]
    submission: Submission,
}

#[derive(Args, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Submission {
    /// Stable job ID. Choose a fresh one for an independent experiment.
    #[arg(long)]
    job: String,
    #[arg(long,default_value_t=1,value_parser=clap::value_parser!(u16).range(1..=1000))]
    #[serde(default = "one")]
    attempts: u16,
    /// Include the prompt and output in a private ATIF v2 transcript per trial.
    #[arg(long)]
    #[serde(skip)]
    pub(crate) atif: bool,
    /// Return nonzero below this average reward. Invalid trials always fail the job.
    #[arg(long, default_value_t = 1.0)]
    #[serde(default = "perfect")]
    min_score: f64,
}

fn one() -> u16 {
    1
}
fn perfect() -> f64 {
    1.0
}

pub struct Suite {
    engine: Arc<Engine>,
    tasks: Vec<Task>,
    pool: sandbox::Pool,
}

impl Suite {
    pub fn load(
        engine: Arc<Engine>,
        path: &std::path::Path,
        image: Option<&str>,
        limit: usize,
    ) -> Result<Arc<Self>> {
        ensure!(
            limit == 0 || image.is_some(),
            "--sandbox-pool requires a verifier image"
        );
        let image = image
            .map(|name| verifier::image_id(name, limit > 0))
            .transpose()?;
        let tasks = task::dataset(path, &engine.config, image.as_deref())?;
        Ok(Arc::new(Self {
            engine,
            tasks,
            pool: sandbox::Pool::new(limit),
        }))
    }

    pub fn validate(&self, opts: &Submission) -> Result<()> {
        identifier(&opts.job)?;
        ensure!(
            (1..=1000).contains(&opts.attempts)
                && self.tasks.len() * usize::from(opts.attempts) <= 10_000,
            "invalid job size"
        );
        ensure!(
            (0.0..=1.0).contains(&opts.min_score),
            "min-score must be in [0,1]"
        );
        Ok(())
    }

    pub fn evaluate(self: &Arc<Self>, opts: Submission, regrade: bool) -> Result<Value> {
        self.validate(&opts)?;
        let job = Arc::new(Job {
            suite: self.clone(),
            writer: Writer::new(self.engine.sync),
            dir: self.engine.config.state.join("jobs").join(&opts.job),
            opts,
            regrade,
        });
        let _lock = job.prepare(&self.tasks)?;
        let trials = tokio::runtime::Handle::current().block_on(job.schedule())?;
        job.report(trials)
    }
}

pub(crate) fn identifier(name: &str) -> Result<()> {
    ensure!(
        (1..=80).contains(&name.len())
            && name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-'),
        "expected a 1-80 character ASCII identifier with letters, digits, _ or -"
    );
    Ok(())
}

struct Job {
    suite: Arc<Suite>,
    writer: Writer,
    dir: PathBuf,
    opts: Submission,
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
    atif_reused: bool,
    execution_ms: Option<f64>,
    verification_ms: Option<f64>,
    schema_valid: Option<bool>,
    rewards: Rewards,
    score: Option<f64>,
    error: Option<&'static str>,
}

impl Job {
    fn prepare(&self, tasks: &[Task]) -> Result<File> {
        let manifest = self.dir.join("manifest.json");
        if !self.regrade {
            fs::create_dir_all(&self.dir)?;
        }
        let lock = File::open(&self.dir).context("job does not exist")?;
        lock.try_lock().context(Conflict::Running)?;
        // Pin the complete input set before the first dispatch. A changed grader
        // can be used offline, but cannot silently replace the original benchmark.
        let inputs = tasks
            .iter()
            .map(|task| {
                let first = task.request(&self.suite.engine.config, &self.opts.job, 1);
                let size = serde_json::to_vec(&first)?.len() + self.opts.attempts.ilog10() as usize;
                ensure!(size <= crate::LIMIT as usize, "task request too large");
                Ok(json!({"task":task.name,"binding":binding(&self.suite.engine.config,&first)?}))
            })
            .collect::<Result<Vec<_>>>()?;
        let identity = json!({"attempts":self.opts.attempts,"tasks":inputs});
        let graders = tasks.iter().map(|t| &t.verifier.digest).collect::<Vec<_>>();
        if manifest.try_exists()? {
            let saved: Value = serde_json::from_reader(File::open(manifest)?)?;
            ensure!(saved["inputs"] == identity, Conflict::Binding);
            ensure!(
                self.regrade || saved["graders"] == json!(graders),
                Conflict::Binding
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
                .suite
                .engine
                .store
                .read(&self.suite.engine.config.state, &receipt_key(request)?)?;
            return Ok(Receipt {
                bytes,
                replay: true,
            });
        }
        execute(&self.suite.engine.config, &self.suite.engine.store, request)
    }

    fn trial(&self, task: &Task, attempt: u16) -> Result<Trial> {
        let request = task.request(&self.suite.engine.config, &self.opts.job, attempt);
        let mut trial = Trial {
            task: task.name.clone(),
            attempt,
            request_id: request.request_id.clone(),
            source: None,
            output_sha256: None,
            usage_tokens: None,
            atif_reused: false,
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
        if saved["binding"] != binding(&self.suite.engine.config, &request)?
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
        let encoded = serde_json::to_vec(output)?;
        let digest = sha(&encoded);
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
            let bytes = atif::export(&self.suite.engine.config, &request, &saved)?;
            trial.atif_reused = self.writer.save_if_changed(&path, &bytes)?;
        }
        let started = Instant::now();
        let grade = task.verifier.grade(output, &encoded, &self.suite.pool);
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

    // Both CLI and daemon use the runtime's bounded blocking workers. At most
    // capacity trials are outstanding, including calls from the /v1/run route.
    async fn schedule(self: &Arc<Self>) -> Result<Vec<Trial>> {
        let engine = &self.suite.engine;
        let attempts = usize::from(self.opts.attempts);
        let total = self.suite.tasks.len() * attempts;
        let mut trials = Vec::with_capacity(total);
        let mut active = tokio::task::JoinSet::new();
        let mut next = 0;
        let mut failure = None;
        loop {
            while failure.is_none() && next < total && active.len() < engine.capacity {
                let slot = engine.slots.clone().acquire_owned().await?;
                let job = self.clone();
                let index = next;
                next += 1;
                active.spawn_blocking(move || {
                    let _slot = slot;
                    job.trial(
                        &job.suite.tasks[index / attempts],
                        (index % attempts + 1) as u16,
                    )
                });
            }
            let Some(joined) = active.join_next().await else {
                break;
            };
            match joined.context("trial worker failed").and_then(|v| v) {
                Ok(t) => trials.push(t),
                Err(e) => {
                    failure.get_or_insert(e);
                }
            }
        }
        if let Some(error) = failure {
            return Err(error);
        }
        trials.sort_by(|a, b| (&a.task, a.attempt).cmp(&(&b.task, b.attempt)));
        Ok(trials)
    }

    fn report(&self, trials: Vec<Trial>) -> Result<Value> {
        let config = &self.suite.engine.config;
        let tasks = &self.suite.tasks;
        let opts = &self.opts;
        let regrade = self.regrade;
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
            "atif_reused":trials.iter().filter(|t| t.atif_reused).count(),
            "replayed":trials.iter().filter(|t|t.source==Some("replay")).count(),
            "fresh_p50_ms":percentile(50),"fresh_p95_ms":percentile(95),
            "known_fresh_tokens":tokens,"unknown_fresh_usage":unknown_usage,
            "trials":trials
        });
        let file = if regrade {
            "regrade.json"
        } else if trials.iter().all(|t| t.source == Some("replay"))
            && self.dir.join("result.json").try_exists()?
        {
            "replay.json"
        } else {
            "result.json"
        };
        self.writer
            .save(&self.dir.join(file), &serde_json::to_vec_pretty(&report)?)?;
        Ok(report)
    }
}

impl Command {
    pub fn run(self, engine: Arc<Engine>, pool: usize) -> Result<()> {
        let regrade = matches!(self, Self::Regrade(_));
        let (Self::Eval(opts) | Self::Regrade(opts)) = self;
        let suite = Suite::load(engine, &opts.dataset, opts.verifier_image.as_deref(), pool)?;
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()?;
        let _guard = runtime.enter();
        let report = suite.evaluate(opts.submission, regrade)?;
        serde_json::to_writer(io::stdout().lock(), &report)?;
        println!();
        ensure!(
            report["passed"] == true,
            "job did not meet the quality threshold or has invalid trials"
        );
        Ok(())
    }
}
