mod backend;
mod eval;
mod server;
mod storage;
mod team;

use anyhow::{ensure, Context, Result};
use clap::Parser;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs::File,
    io::{self, Read, Write},
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    sync::Arc,
    time::Duration,
};

const VERSION: &str = "llm-runner/v1";
const LIMIT: u64 = 2 * 1024 * 1024;

#[derive(Parser)]
#[command(version)]
struct Cli {
    #[command(subcommand)]
    command: Option<Command>,
    /// Deployment-owned, never taken from task data.
    #[arg(long)]
    config: PathBuf,
    /// Serve authenticated requests on a loopback socket instead of stdin.
    #[arg(long, requires = "auth_file")]
    listen: Option<std::net::SocketAddr>,
    #[arg(long, requires = "listen")]
    auth_file: Option<PathBuf>,
    #[arg(long, default_value_t = 16, value_parser = clap::value_parser!(u16).range(1..=256))]
    max_in_flight: u16,
    /// Retain up to this many stopped grading containers per dataset.
    #[arg(long, global=true, default_value_t=0, value_parser=clap::value_parser!(u16).range(0..=256))]
    sandbox_pool: u16,
    #[command(flatten)]
    service: server::Options,
    /// Keep full barriers unless explicitly opting into OS fsync semantics.
    #[arg(long, value_enum, default_value_t)]
    sync: storage::SyncMode,
    #[arg(long, value_enum, default_value_t)]
    store: storage::StoreMode,
}

#[derive(clap::Subcommand)]
enum Command {
    #[command(flatten)]
    Evaluation(eval::Command),
    /// Verify an existing receipt against the original stdin request, without dispatch.
    Evidence,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Config {
    scope: Vec<String>,
    agent: String,
    revision: String,
    model: String,
    operations: Vec<String>,
    timeout_seconds: u64,
    state: PathBuf,
    backend: backend::Backend,
    // A delivery policy, independent of the already-bound inference request.
    #[serde(default, skip_serializing)]
    verify_schema: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Request {
    protocol: String,
    scope: Vec<String>,
    request_id: String,
    operation: String,
    timeout_seconds: u64,
    prompt: String,
    output_schema: Value,
    #[serde(default)]
    expected_model: Option<String>,
}

fn sha(input: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(input))
}

fn bounded(reader: impl Read) -> Result<Vec<u8>> {
    let mut buf = Vec::new();
    reader.take(LIMIT + 1).read_to_end(&mut buf)?;
    ensure!(buf.len() as u64 <= LIMIT, "message too large");
    Ok(buf)
}

fn validate(c: &Config, r: &Request) -> Result<()> {
    ensure!(
        r.protocol == VERSION
            && r.scope == c.scope
            && !c.scope.is_empty()
            && c.scope.iter().all(|s| !s.trim().is_empty()),
        "wrong protocol or scope"
    );
    ensure!(
        c.operations.contains(&r.operation)
            && !r.operation.trim().is_empty()
            && !c.agent.is_empty()
            && !c.revision.is_empty()
            && !c.model.is_empty()
            && r.expected_model.as_ref().is_none_or(|m| m == &c.model),
        "operation or model not available"
    );
    ensure!(
        r.timeout_seconds > 0
            && (1..=3600).contains(&c.timeout_seconds)
            && !r.prompt.trim().is_empty()
            && !r.request_id.trim().is_empty()
            && r.request_id.len() <= 512
            && r.output_schema["type"] == "object",
        "invalid request"
    );
    Ok(())
}

struct Receipt {
    bytes: Vec<u8>,
    replay: bool,
}

#[derive(Debug)]
enum Conflict {
    Running,
    Binding,
    Pending,
}

impl std::fmt::Display for Conflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::Running => "request already running",
            Self::Binding => "request id conflict",
            Self::Pending => "unconfirmed execution; reconcile before retry",
        })
    }
}
impl std::error::Error for Conflict {}

#[derive(Debug)]
struct SchemaMismatch;

impl std::fmt::Display for SchemaMismatch {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("returned output failed schema verification")
    }
}

fn run(c: &Config, store: &storage::Store, r: Request) -> Result<Receipt> {
    ensure!(!r.request_id.starts_with("team:"), InvalidRequest);
    let validator = c
        .verify_schema
        .then(|| jsonschema::validator_for(&r.output_schema))
        .transpose()
        .context(InvalidRequest)?;
    let receipt = execute(c, store, &r)?;
    if let Some(validator) = validator {
        let saved: Value = serde_json::from_slice(&receipt.bytes)?;
        ensure!(validator.is_valid(&saved["output"]), SchemaMismatch);
    }
    Ok(receipt)
}

fn receipt_key(r: &Request) -> Result<String> {
    Ok(sha(serde_json::to_vec(&(&r.scope, &r.request_id))?))
}

fn binding(c: &Config, r: &Request) -> Result<String> {
    Ok(sha(serde_json::to_vec(&(r, c))?))
}

fn execute(c: &Config, store: &storage::Store, r: &Request) -> Result<Receipt> {
    validate(c, r).context(InvalidRequest)?;
    let key = receipt_key(r)?;
    let fingerprint = binding(c, r)?;
    let mut receipt = json!({"protocol":VERSION,"request_id":r.request_id,"binding":fingerprint,
        "agent":c.agent,"revision":c.revision,"operation":r.operation,"status":"pending"});
    let pending = serde_json::to_vec(&receipt)?;
    let _lock = match store.begin(&c.state, &key, &pending)? {
        storage::Claim::Acquired(lock) => lock,
        storage::Claim::Existing(bytes) => {
            let saved: Value = serde_json::from_slice(&bytes)?;
            ensure!(saved["binding"] == fingerprint, Conflict::Binding);
            ensure!(saved["status"] == "returned", Conflict::Pending);
            return Ok(Receipt {
                bytes,
                replay: true,
            });
        }
    };
    let budget = Duration::from_secs(r.timeout_seconds.min(c.timeout_seconds));
    let reply = c
        .backend
        .invoke(r, c, &fingerprint, budget)
        .context(DispatchFailed)?;
    ensure!(
        reply.output.is_object(),
        "expected a structured agent response"
    );
    receipt["status"] = json!("returned");
    receipt["output_sha256"] = json!(sha(serde_json::to_vec(&reply.output)?));
    receipt["output"] = reply.output;
    receipt["usage_tokens"] = json!(reply.usage_tokens);
    let bytes = serde_json::to_vec(&receipt)?;
    store.finish(&c.state, &key, &pending, &bytes)?;
    Ok(Receipt {
        bytes,
        replay: false,
    })
}

#[derive(Debug)]
struct DispatchFailed;
impl std::fmt::Display for DispatchFailed {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("unconfirmed backend result; reconcile before retry")
    }
}

#[derive(Debug)]
struct InvalidRequest;
impl std::fmt::Display for InvalidRequest {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("invalid request for this deployment")
    }
}

struct Engine {
    config: Config,
    store: storage::Store,
    sync: storage::SyncMode,
    slots: Arc<tokio::sync::Semaphore>,
    capacity: usize,
}

// Hash only the structured output for comparisons. A host may separately hash
// its entire CLI response, including the receipt envelope and a newline.
fn evidence(c: &Config, mode: storage::StoreMode) -> Result<()> {
    let r: Request = serde_json::from_slice(&bounded(io::stdin().lock())?)
        .map_err(|_| anyhow::anyhow!(InvalidRequest))?;
    validate(c, &r).context(InvalidRequest)?;
    ensure!(!r.request_id.starts_with("team:"), InvalidRequest);
    let key = receipt_key(&r)?;
    let bytes = storage::read_existing(&c.state, mode, &key)
        .map_err(|_| anyhow::anyhow!("receipt unavailable"))?;
    let saved: Value =
        serde_json::from_slice(&bytes).map_err(|_| anyhow::anyhow!("invalid receipt"))?;
    let fingerprint = binding(c, &r)?;
    ensure!(
        saved["protocol"] == VERSION
            && saved["binding"] == fingerprint
            && saved["request_id"] == r.request_id
            && saved["agent"] == c.agent
            && saved["revision"] == c.revision
            && saved["operation"] == r.operation,
        Conflict::Binding
    );
    ensure!(saved["status"] == "returned", Conflict::Pending);
    let output = &saved["output"];
    let digest = sha(serde_json::to_vec(output)?);
    ensure!(
        output.is_object()
            && saved["output_sha256"] == digest
            && saved
                .get("usage_tokens")
                .is_some_and(|v| v.is_null() || v.is_u64()),
        "invalid receipt"
    );
    if c.verify_schema {
        let validator = jsonschema::validator_for(&r.output_schema)
            .map_err(|_| anyhow::anyhow!(InvalidRequest))?;
        ensure!(validator.is_valid(output), SchemaMismatch);
    }
    println!(
        "{}",
        json!({"schema":"llm-runner.execution/v1",
        "receipt_key":key, "binding":fingerprint, "receipt_sha256":sha(bytes),
        "output_sha256":digest, "usage_tokens":saved["usage_tokens"],
        "schema_checked":c.verify_schema})
    );
    Ok(())
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    let config: Config = serde_json::from_slice(&bounded(File::open(cli.config)?)?)?;
    ensure!(
        !matches!(
            config.backend,
            backend::Backend::Workspace { .. } | backend::Backend::RunnerPool { .. }
        ),
        "workspace and runner_pool backends require a team profile"
    );
    if let Some(Command::Evidence) = cli.command {
        ensure!(
            cli.listen.is_none() && cli.sandbox_pool == 0,
            "evidence requires offline mode"
        );
        return evidence(&config, cli.store);
    }
    let writer = storage::Store::open(&config.state, cli.store, cli.sync)?;
    let capacity = usize::from(cli.max_in_flight);
    let engine = Arc::new(Engine {
        config,
        store: writer,
        sync: cli.sync,
        capacity,
        slots: Arc::new(tokio::sync::Semaphore::new(capacity)),
    });
    let pool = usize::from(cli.sandbox_pool);
    if let Some(Command::Evaluation(job)) = cli.command {
        ensure!(cli.listen.is_none(), "jobs cannot use --listen");
        return job.run(engine, pool);
    }
    if let (Some(addr), Some(token)) = (cli.listen, cli.auth_file) {
        return server::serve(engine, addr, token, cli.service, pool);
    }
    ensure!(pool == 0, "--sandbox-pool requires an evaluation dataset");
    let r = serde_json::from_slice(&bounded(io::stdin().lock())?)?;
    let result = run(&engine.config, &engine.store, r)?;
    let mut stdout = io::stdout().lock();
    stdout.write_all(&result.bytes)?;
    stdout.write_all(b"\n")?;
    Ok(())
}
