pub(crate) mod pool;
use super::*;
use reqwest::{redirect, Client, Url};
use std::{
    fs,
    io::Seek,
    os::unix::process::CommandExt,
    process::{Command, Stdio},
    sync::OnceLock,
    time::Instant,
};

#[derive(Clone, Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Backend {
    RunnerPool {
        workers: Vec<pool::Worker>,
    },
    Workspace {
        image: String,
        #[serde(default)]
        args: Vec<String>,
    },
    Codex {
        binary: PathBuf,
        api_key_file: PathBuf,
    },
    Stdio {
        binary: PathBuf,
    },
    Http {
        endpoint: String,
        bearer_file: Option<PathBuf>,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reply {
    pub output: Value,
    pub usage_tokens: Option<u64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    protocol: String,
    binding: String,
    status: String,
    reply: Reply,
}

#[derive(Serialize)]
struct Payload<'a> {
    request: &'a Request,
    binding: &'a str,
    agent: &'a str,
    revision: &'a str,
    model: &'a str,
    mode: &'static str,
    timeout_seconds: u64,
}

// One deployment per process. Only the connection pool is shared, never credentials.
fn gateway() -> Result<&'static Client> {
    static CLIENT: OnceLock<reqwest::Result<Client>> = OnceLock::new();
    CLIENT
        .get_or_init(|| {
            Client::builder()
                .no_proxy()
                .redirect(redirect::Policy::none())
                .build()
        })
        .as_ref()
        .map_err(|_| anyhow::anyhow!("gateway unavailable"))
}

fn endpoint_url(endpoint: &str) -> Result<Url> {
    let url = Url::parse(endpoint)?;
    let local = matches!(url.host_str(), Some("127.0.0.1" | "[::1]"));
    ensure!(
        url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none()
            && (url.scheme() == "https" || (local && url.scheme() == "http")),
        "expected HTTPS or loopback gateway"
    );
    Ok(url)
}

fn credential(path: &PathBuf) -> Result<String> {
    let m = fs::symlink_metadata(path)?;
    ensure!(
        path.is_absolute() && m.is_file() && m.permissions().mode() & 0o077 == 0,
        "private token file required"
    );
    let token = fs::read_to_string(path)?;
    ensure!(!token.trim().is_empty(), "missing gateway credential");
    Ok(token.trim().to_owned())
}

async fn read_body(mut response: reqwest::Response) -> Result<Vec<u8>> {
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await? {
        ensure!(
            body.len() + chunk.len() <= LIMIT as usize,
            "message too large"
        );
        body.extend_from_slice(&chunk);
    }
    Ok(body)
}

async fn post(
    endpoint: &str,
    bearer_file: Option<&PathBuf>,
    payload: &Payload<'_>,
    budget: Duration,
) -> Result<Vec<u8>> {
    let url = endpoint_url(endpoint)?;
    let mut req = gateway()?
        .post(url)
        .timeout(budget)
        .header("Idempotency-Key", payload.binding)
        .json(payload);
    if let Some(path) = bearer_file {
        req = req.bearer_auth(credential(path)?);
    }
    let response = req
        .send()
        .await
        .map_err(|_| anyhow::anyhow!("agent gateway connection failed"))?;
    ensure!(
        response.status().is_success(),
        "agent gateway returned {}",
        response.status()
    );
    read_body(response).await
}

impl Backend {
    pub fn invoke(
        &self,
        r: &Request,
        c: &Config,
        binding: &str,
        budget: Duration,
    ) -> Result<Reply> {
        let mut payload = Payload {
            request: r,
            binding,
            agent: &c.agent,
            revision: &c.revision,
            model: &c.model,
            mode: "read_only",
            timeout_seconds: budget.as_secs(),
        };
        let raw = match self {
            Self::RunnerPool { workers } => {
                return tokio::runtime::Handle::try_current()?
                    .block_on(pool::dispatch(workers, r, c, binding, budget));
            }
            Self::Workspace { image, args } => {
                payload.mode = "ephemeral_workspace";
                let name = format!("runner-{}-{}", std::process::id(), &binding[..24]);
                let (status, raw) = container(
                    &name,
                    image,
                    None,
                    args,
                    &serde_json::to_vec(&payload)?,
                    budget,
                )?;
                ensure!(status.success(), "workspace process failed");
                raw
            }
            Self::Http {
                endpoint,
                bearer_file,
            } => {
                let future = post(endpoint, bearer_file.as_ref(), &payload, budget);
                // The daemon invokes us on a blocking worker, already inside its runtime.
                match tokio::runtime::Handle::try_current() {
                    Ok(handle) => handle.block_on(future)?,
                    Err(_) => tokio::runtime::Builder::new_current_thread()
                        .enable_all()
                        .build()?
                        .block_on(future)?,
                }
            }
            Self::Stdio { binary } => {
                let dir = tempfile::tempdir()?;
                let mut command = isolated(binary, dir.path())?;
                execute(&mut command, &serde_json::to_vec(&payload)?, budget)?
            }
            Self::Codex {
                binary,
                api_key_file,
            } => return codex(binary, api_key_file, r, c, budget),
        };
        let envelope: Envelope = serde_json::from_slice(&raw).context("invalid platform reply")?;
        ensure!(
            envelope.protocol == VERSION
                && envelope.binding == binding
                && envelope.status == "returned",
            "platform did not return the bound result"
        );
        Ok(envelope.reply)
    }
}

// The image and argv are deployment data. The model's content enters only via stdin.
pub(crate) fn container(
    name: &str,
    image: &str,
    entrypoint: Option<&str>,
    args: &[String],
    input: &[u8],
    budget: Duration,
) -> Result<(std::process::ExitStatus, Vec<u8>)> {
    let mut cmd = Command::new("docker");
    cmd.args([
        "run",
        "--pull=never",
        "--rm",
        "--name",
        name,
        "-i",
        "--network=none",
        "--read-only",
        "--log-driver=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--pids-limit=64",
        "--memory=512m",
        "--cpus=1",
        "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777",
        "--workdir=/workspace",
    ]);
    if let Some(program) = entrypoint {
        cmd.arg("--entrypoint").arg(program);
        cmd.arg("--tmpfs=/workspace:rw,exec,nosuid,nodev,size=64m,mode=0700,uid=65534,gid=65534");
    } else {
        cmd.arg("--tmpfs=/workspace:rw,nosuid,nodev,size=64m,mode=0700,uid=65534,gid=65534");
    }
    cmd.arg(image).args(args);
    let result = execute_status(&mut cmd, input, budget);
    if result.is_err() {
        let mut cleanup = Command::new("docker");
        cleanup.args(["rm", "-f", name]);
        let _ = execute(&mut cleanup, &[], Duration::from_secs(5));
    }
    result
}

fn isolated(binary: &std::path::Path, dir: &std::path::Path) -> Result<Command> {
    ensure!(binary.is_absolute(), "absolute backend binary required");
    let mut cmd = Command::new(binary);
    cmd.current_dir(dir)
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("HOME", dir);
    Ok(cmd)
}

// Adapted from CTOLoopRust process::run. Files avoid deadlocks on verbose CLIs.
pub(super) fn execute(cmd: &mut Command, input: &[u8], budget: Duration) -> Result<Vec<u8>> {
    let (status, stdout) = execute_status(cmd, input, budget)?;
    ensure!(status.success(), "agent process failed");
    Ok(stdout)
}

fn execute_status(
    cmd: &mut Command,
    input: &[u8],
    budget: Duration,
) -> Result<(std::process::ExitStatus, Vec<u8>)> {
    let mut stdin = tempfile::tempfile()?;
    stdin.write_all(input)?;
    stdin.rewind()?;
    let mut stdout = tempfile::tempfile()?;
    let mut child = cmd
        .stdin(stdin)
        .stdout(stdout.try_clone()?)
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()?;
    let started = Instant::now();
    let mut poll = Duration::from_micros(250);
    let status = loop {
        if let Some(status) = child.try_wait()? {
            break status;
        }
        if started.elapsed() >= budget || stdout.metadata()?.len() > LIMIT {
            // SAFETY: the still-unreaped child owns this process group.
            unsafe {
                libc::kill(-(child.id() as i32), libc::SIGKILL);
            }
            child.wait()?;
            anyhow::bail!("agent exceeded time or output limit")
        }
        std::thread::sleep(poll.min(budget.saturating_sub(started.elapsed())));
        poll = (poll * 2).min(Duration::from_millis(10));
    };
    stdout.rewind()?;
    Ok((status, bounded(stdout)?))
}

fn codex(
    binary: &std::path::Path,
    api_key_file: &std::path::Path,
    r: &Request,
    c: &Config,
    budget: Duration,
) -> Result<Reply> {
    let dir = tempfile::tempdir()?;
    let mut command = isolated(binary, dir.path())?;
    let schema = dir.path().join("schema.json");
    let output = dir.path().join("response.json");
    fs::write(&schema, serde_json::to_vec(&r.output_schema)?)?;
    let meta = fs::symlink_metadata(api_key_file)?;
    ensure!(
        api_key_file.is_absolute() && meta.is_file() && meta.permissions().mode() & 0o077 == 0,
        "private Codex key file required"
    );
    let token = fs::read_to_string(api_key_file)?;
    ensure!(!token.trim().is_empty(), "missing Codex key");
    command.env("CODEX_API_KEY", token.trim());
    command
        .args([
            "--sandbox",
            "read-only",
            "--ask-for-approval",
            "never",
            "--config",
            "mcp_servers={}",
            "--config",
            "shell_environment_policy.inherit=none",
            "--model",
            &c.model,
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--json",
            "--output-schema",
        ])
        .arg(schema)
        .arg("--output-last-message")
        .arg(&output)
        .arg("-");
    let events = execute(&mut command, r.prompt.as_bytes(), budget)?;
    let mut usage = None;
    for line in events.split(|b| *b == b'\n').filter(|l| !l.is_empty()) {
        let e: Value = serde_json::from_slice(line)?;
        ensure!(
            !matches!(e["type"].as_str(), Some("turn.failed" | "error")),
            "failed agent turn"
        );
        if e["type"] == "turn.completed" {
            let u = &e["usage"];
            usage = Some(
                usage
                    .unwrap_or(0u64)
                    .checked_add(u["input_tokens"].as_u64().context("missing input usage")?)
                    .and_then(|n| n.checked_add(u["output_tokens"].as_u64()?))
                    .context("invalid token usage")?,
            );
        }
    }
    ensure!(usage.is_some(), "missing completed turn");
    Ok(Reply {
        output: serde_json::from_slice(&bounded(File::open(output)?)?)?,
        usage_tokens: usage,
    })
}
