//! Standalone, loopback-only benchmark target. No model calls, no reply cache.
use axum::{
    extract::{ConnectInfo, State},
    http::{HeaderMap, StatusCode},
    routing::{get, post},
    Json, Router,
};
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    net::SocketAddr,
    sync::{Arc, Mutex},
};

#[derive(Default)]
struct Calls {
    ids: HashSet<String>,
    clients: HashSet<SocketAddr>,
}

type Shared = Arc<Mutex<Calls>>;

async fn echo(
    State(calls): State<Shared>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Json(data): Json<Value>,
) -> Result<Json<Value>, StatusCode> {
    let binding = data["binding"].as_str().ok_or(StatusCode::BAD_REQUEST)?;
    let text = data["request"]["prompt"]
        .as_str()
        .ok_or(StatusCode::BAD_REQUEST)?;
    if data["mode"] != "read_only" || headers.get("idempotency-key").is_none_or(|v| v != binding) {
        return Err(StatusCode::BAD_REQUEST);
    }
    let mut calls = calls.lock().unwrap();
    if !calls.ids.insert(binding.to_owned()) {
        return Err(StatusCode::CONFLICT);
    }
    calls.clients.insert(peer);
    Ok(Json(json!({
        "protocol":"llm-runner/v1", "binding":binding, "status":"returned",
        "reply":{"output":{"text":format!("mock: {text}")}}
    })))
}

async fn stats(State(calls): State<Shared>) -> Json<Value> {
    let calls = calls.lock().unwrap();
    Json(json!({"calls":calls.ids.len(), "connections":calls.clients.len()}))
}

fn main() -> std::io::Result<()> {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?
        .block_on(async {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
            println!("{}", listener.local_addr()?.port());
            let app = Router::new()
                .route("/mock", post(echo))
                .route("/stats", get(stats))
                .with_state(Shared::default());
            axum::serve(
                listener,
                app.into_make_service_with_connect_info::<SocketAddr>(),
            )
            .await
        })
}
