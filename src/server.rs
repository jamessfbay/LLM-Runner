use super::{
    eval::{Submission, Suite},
    run, Conflict, Engine, InvalidRequest, LIMIT,
};
use anyhow::{ensure, Result};
use axum::{
    body::to_bytes,
    extract::{Request, State},
    http::{header, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Router,
};
use sha2::{Digest, Sha256};
use std::{
    fs, net::SocketAddr, os::unix::fs::PermissionsExt, path::PathBuf, sync::Arc, time::Duration,
};
use tokio::sync::{mpsc, oneshot};

#[derive(clap::Args)]
pub struct Options {
    /// Enable persistent team jobs with a deployment-owned profile.
    #[arg(long, requires = "listen")]
    team_config: Option<PathBuf>,
    #[arg(long, requires = "team_config")]
    team_approval_file: Option<PathBuf>,
    /// Independent operator credential for failed-round guidance, not approval.
    #[arg(long, requires = "team_config")]
    team_guidance_file: Option<PathBuf>,
    #[arg(long,requires="team_config",value_parser=clap::value_parser!(u16).range(1..=4096))]
    team_queue: Option<u16>,
    #[arg(long,requires="team_config",value_parser=clap::value_parser!(u16).range(1..=64))]
    team_concurrency: Option<u16>,
    /// Enable authenticated eval and regrade for a dataset fixed at startup.
    #[arg(long, requires = "listen")]
    eval_dataset: Option<PathBuf>,
    #[arg(long, requires = "eval_dataset")]
    eval_verifier_image: Option<String>,
    /// Allow the configured dataset to persist prompts and outputs as ATIF.
    #[arg(long, requires = "eval_dataset")]
    eval_atif: bool,
    /// Pending jobs, in addition to one active job.
    #[arg(long,requires="eval_dataset",value_parser=clap::value_parser!(u16).range(1..=256))]
    eval_queue: Option<u16>,
}

struct Work {
    opts: Submission,
    regrade: bool,
    reply: oneshot::Sender<Response>,
}

struct Evaluator {
    suite: Arc<Suite>,
    queue: mpsc::Sender<Work>,
    atif: bool,
}

async fn consume(suite: Arc<Suite>, mut rx: mpsc::Receiver<Work>) {
    while let Some(work) = rx.recv().await {
        let dataset = suite.clone();
        let response = tokio::task::spawn_blocking(move || {
            // Finish accepted jobs even when their HTTP clients disconnect.
            match dataset.evaluate(work.opts, work.regrade) {
                Ok(report) => {
                    ([(header::CACHE_CONTROL, "no-store")], axum::Json(report)).into_response()
                }
                Err(e) if e.is::<super::Conflict>() => {
                    (StatusCode::CONFLICT, "job conflict").into_response()
                }
                Err(e)
                    if e.downcast_ref::<std::io::Error>()
                        .is_some_and(|err| err.kind() == std::io::ErrorKind::NotFound) =>
                {
                    (StatusCode::NOT_FOUND, "job not found").into_response()
                }
                Err(_) => (StatusCode::INTERNAL_SERVER_ERROR, "evaluation failed").into_response(),
            }
        })
        .await
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
        let _ = work.reply.send(response);
    }
}

struct Deployment {
    engine: Arc<Engine>,
    evaluator: Option<Evaluator>,
}

pub fn serve(
    engine: Arc<Engine>,
    addr: SocketAddr,
    file: PathBuf,
    opts: Options,
    pool: usize,
) -> Result<()> {
    ensure!(addr.ip().is_loopback(), "listen on loopback only");
    let token = read_token(file)?;
    let approval = opts.team_approval_file.map(read_token).transpose()?;
    let guidance = opts.team_guidance_file.map(read_token).transpose()?;
    ensure!(
        guidance
            .as_ref()
            .is_none_or(|g| g != &token && Some(g) != approval.as_ref()),
        "guidance token must be independent"
    );
    ensure!(
        approval.as_ref() != Some(&token),
        "approval token must be independent"
    );
    let team = opts
        .team_config
        .map(|path| {
            crate::team::Team::open(
                engine.clone(),
                &path,
                approval.map(|s| Sha256::digest(s).into()),
                guidance.map(|s| Sha256::digest(s).into()),
                opts.team_queue.unwrap_or(64),
            )
        })
        .transpose()?;
    let authorization: [u8; 32] = Sha256::digest(format!("Bearer {token}")).into();
    let (evaluator, worker) = if let Some(path) = &opts.eval_dataset {
        let suite = Suite::load(
            engine.clone(),
            path,
            opts.eval_verifier_image.as_deref(),
            pool,
        )?;
        let (queue, rx) = mpsc::channel(usize::from(opts.eval_queue.unwrap_or(8)));
        (
            Some(Evaluator {
                suite: suite.clone(),
                atif: opts.eval_atif,
                queue,
            }),
            Some(consume(suite, rx)),
        )
    } else {
        ensure!(pool == 0, "--sandbox-pool requires an evaluation dataset");
        (None, None)
    };
    let state = Arc::new(Deployment { engine, evaluator });
    let listener = std::net::TcpListener::bind(addr)?;
    listener.set_nonblocking(true)?;
    eprintln!("Listening on {}", listener.local_addr()?);
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(async {
            let mut app = Router::new()
                .route("/v1/run", post(dispatch))
                .route("/v1/worker", get(capacity));
            let worker = worker.map(tokio::spawn);
            if worker.is_some() {
                app = app
                    .route("/v1/eval", post(dispatch))
                    .route("/v1/regrade", post(dispatch));
            }
            let mut app = app.with_state(state);
            let (stop, rx) = tokio::sync::watch::channel(false);
            let mut workers = Vec::new();
            if let Some(t) = &team {
                app = app.merge(t.routes());
                workers = t.start(usize::from(opts.team_concurrency.unwrap_or(1)), rx);
            }
            let app = app.layer(axum::middleware::from_fn_with_state(
                authorization,
                authorize,
            ));
            axum::serve(tokio::net::TcpListener::from_std(listener)?, app)
                .with_graceful_shutdown(async {
                    let _ = tokio::signal::ctrl_c().await;
                })
                .await?;
            stop.send_replace(true);
            if let Some(t) = team {
                t.wake();
            }
            for handle in workers {
                handle.await??;
            }
            if let Some(worker) = worker {
                worker.await?;
            }
            Ok(())
        })
}

fn read_token(file: PathBuf) -> Result<String> {
    let meta = fs::symlink_metadata(&file)?;
    ensure!(
        file.is_absolute() && meta.is_file() && meta.permissions().mode() & 0o077 == 0,
        "private service token file required"
    );
    let token = fs::read_to_string(file)?;
    let token = token.trim();
    ensure!(
        (32..=512).contains(&token.len()) && token.bytes().all(|b| b.is_ascii_graphic()),
        "expected a 32-512 character service token"
    );
    Ok(token.to_owned())
}

async fn authorize(
    State(expected): State<[u8; 32]>,
    request: Request,
    next: axum::middleware::Next,
) -> Response {
    if request
        .headers()
        .get(header::AUTHORIZATION)
        .is_none_or(|auth| Sha256::digest(auth.as_bytes())[..] != expected)
    {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    next.run(request).await
}

async fn capacity(State(state): State<Arc<Deployment>>) -> Response {
    let c = &state.engine.config;
    let slots = state.engine.slots.available_permits();
    (
        [(header::CACHE_CONTROL, "no-store")],
        axum::Json(serde_json::json!({
            "protocol":crate::VERSION,"model":c.model,"scope":c.scope,"operations":c.operations,
            "agent":c.agent,"revision":c.revision,"available":slots
        })),
    )
        .into_response()
}

async fn dispatch(State(state): State<Arc<Deployment>>, request: Request) -> Response {
    let eval = request.uri().path() != "/v1/run";
    let regrade = request.uri().path() == "/v1/regrade";
    let permit = if eval {
        None
    } else {
        let Ok(permit) = state.engine.slots.clone().try_acquire_owned() else {
            return (
                StatusCode::TOO_MANY_REQUESTS,
                [("x-runner-admission", "rejected")],
                "runner busy",
            )
                .into_response();
        };
        Some(permit)
    };
    let body = match tokio::time::timeout(
        Duration::from_secs(10),
        to_bytes(
            request.into_body(),
            if eval { 4096 } else { LIMIT as usize },
        ),
    )
    .await
    {
        Ok(Ok(data)) => data,
        Ok(Err(_)) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
        Err(_) => return StatusCode::REQUEST_TIMEOUT.into_response(),
    };
    if eval {
        let Some(evaluator) = &state.evaluator else {
            return StatusCode::NOT_FOUND.into_response();
        };
        let Ok(mut opts) = serde_json::from_slice::<Submission>(&body) else {
            return StatusCode::BAD_REQUEST.into_response();
        };
        opts.atif = evaluator.atif;
        if evaluator.suite.validate(&opts).is_err() {
            return StatusCode::BAD_REQUEST.into_response();
        }
        let (reply, rx) = oneshot::channel();
        match evaluator.queue.try_send(Work {
            opts,
            regrade,
            reply,
        }) {
            Ok(()) => {
                return rx
                    .await
                    .unwrap_or_else(|_| StatusCode::SERVICE_UNAVAILABLE.into_response())
            }
            Err(mpsc::error::TrySendError::Full(_)) => {
                return (StatusCode::TOO_MANY_REQUESTS, "evaluation queue full").into_response()
            }
            Err(mpsc::error::TrySendError::Closed(_)) => {
                return StatusCode::SERVICE_UNAVAILABLE.into_response()
            }
        }
    }
    // Disconnection must not free a slot while a backend operation is still running.
    let result = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let input = serde_json::from_slice(&body).map_err(|_| anyhow::anyhow!(InvalidRequest))?;
        run(&state.engine.config, &state.engine.store, input)
    })
    .await;
    match result {
        Ok(Ok(receipt)) => (
            [
                (header::CONTENT_TYPE.as_str(), "application/json"),
                (header::CACHE_CONTROL.as_str(), "no-store"),
                (
                    "x-runner-replay",
                    if receipt.replay { "true" } else { "false" },
                ),
            ],
            receipt.bytes,
        )
            .into_response(),
        Ok(Err(err)) if err.is::<InvalidRequest>() => StatusCode::BAD_REQUEST.into_response(),
        Ok(Err(err)) if err.is::<super::SchemaMismatch>() => (
            StatusCode::UNPROCESSABLE_ENTITY,
            super::SchemaMismatch.to_string(),
        )
            .into_response(),
        Ok(Err(err)) if err.is::<super::DispatchFailed>() => {
            (StatusCode::BAD_GATEWAY, super::DispatchFailed.to_string()).into_response()
        }
        Ok(Err(err)) => match err.downcast_ref::<Conflict>() {
            Some(kind) => (StatusCode::CONFLICT, kind.to_string()).into_response(),
            None => (
                StatusCode::INTERNAL_SERVER_ERROR,
                "execution error; check receipt",
            )
                .into_response(),
        },
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}
