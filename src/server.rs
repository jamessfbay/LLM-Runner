use super::{run, Config, Conflict, InvalidRequest, LIMIT};
use anyhow::{ensure, Result};
use axum::{
    body::to_bytes,
    extract::{Request, State},
    http::{header, StatusCode},
    response::{IntoResponse, Response},
    routing::post,
    Router,
};
use sha2::{Digest, Sha256};
use std::{
    fs, net::SocketAddr, os::unix::fs::PermissionsExt, path::PathBuf, sync::Arc, time::Duration,
};
use tokio::sync::Semaphore;

struct Deployment {
    config: Config,
    writer: super::storage::Store,
    authorization: [u8; 32],
    slots: Arc<Semaphore>,
}

pub fn serve(
    config: Config,
    writer: super::storage::Store,
    addr: SocketAddr,
    file: PathBuf,
    capacity: usize,
) -> Result<()> {
    ensure!(addr.ip().is_loopback(), "listen on loopback only");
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
    let state = Arc::new(Deployment {
        config,
        writer,
        authorization: Sha256::digest(format!("Bearer {token}")).into(),
        slots: Arc::new(Semaphore::new(capacity)),
    });
    let listener = std::net::TcpListener::bind(addr)?;
    listener.set_nonblocking(true)?;
    eprintln!("Listening on {}", listener.local_addr()?);
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(async {
            let app = Router::new()
                .route("/v1/run", post(dispatch))
                .with_state(state);
            axum::serve(tokio::net::TcpListener::from_std(listener)?, app)
                .with_graceful_shutdown(async {
                    let _ = tokio::signal::ctrl_c().await;
                })
                .await?;
            Ok(())
        })
}

async fn dispatch(State(state): State<Arc<Deployment>>, request: Request) -> Response {
    let Some(auth) = request.headers().get(header::AUTHORIZATION) else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    if Sha256::digest(auth.as_bytes())[..] != state.authorization {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let Ok(permit) = state.slots.clone().try_acquire_owned() else {
        return (StatusCode::TOO_MANY_REQUESTS, "runner busy").into_response();
    };
    let body = match tokio::time::timeout(
        Duration::from_secs(10),
        to_bytes(request.into_body(), LIMIT as usize),
    )
    .await
    {
        Ok(Ok(data)) => data,
        Ok(Err(_)) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
        Err(_) => return StatusCode::REQUEST_TIMEOUT.into_response(),
    };
    // Disconnection must not free a slot while a backend operation is still running.
    let result = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let input = serde_json::from_slice(&body).map_err(|_| anyhow::anyhow!(InvalidRequest))?;
        run(&state.config, &state.writer, input)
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
