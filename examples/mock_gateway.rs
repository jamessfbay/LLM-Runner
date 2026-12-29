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
    uri: axum::http::Uri,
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
    {
        let mut calls = calls.lock().unwrap();
        if !calls.ids.insert(binding.to_owned()) {
            return Err(StatusCode::CONFLICT);
        }
        calls.clients.insert(peer);
    }
    let reply = if uri.path() == "/commander" {
        let prompt: Value = serde_json::from_str(text).map_err(|_| StatusCode::BAD_REQUEST)?;
        json!({"output":commander(&prompt)?,"usage_tokens":10})
    } else if uri.path() == "/team" {
        let prompt: Value = serde_json::from_str(text).map_err(|_| StatusCode::BAD_REQUEST)?;
        let output = match prompt["role"].as_str() {
            Some("plan") => {
                json!({"builder":"Minimize the change.","operator":"Prioritize rollback."})
            }
            Some("work") => {
                let mut checks = vec!["Measure P95 before and after."];
                if prompt["context"]["feedback"]["feedback"].is_string()
                    && data["agent"] == "operator"
                {
                    checks.push("Restart during a write and verify the receipt.");
                }
                json!({"proposal":"Canary grouped writes on one worker.","checks":checks,"rollback":"Restore single writes."})
            }
            Some("review") => {
                json!({"accept":prompt["context"]["candidate"]["failed"]==json!([]),"feedback":"Add a restart check."})
            }
            _ => return Err(StatusCode::BAD_REQUEST),
        };
        json!({"output":output,"usage_tokens":10})
    } else {
        json!({"output":{"text":format!("mock: {text}")}})
    };
    Ok(Json(json!({
        "protocol":"llm-runner/v1", "binding":binding, "status":"returned",
        "reply":reply
    })))
}

// Deliberately exercise both rejection paths. The checker must overrule the reviewer.
fn commander(prompt: &Value) -> Result<Value, StatusCode> {
    let ctx = &prompt["context"];
    let previous = ctx["previous"]["check"]["status"].as_str();
    Ok(match prompt["role"].as_str() {
        Some("command") if previous.is_none() => json!({
            "tasks":[
                {"id":"design","member":"builder","instructions":"Choose an algorithm.","depends_on":[]},
                {"id":"cases","member":"operator","instructions":"Identify edge cases.","depends_on":[]},
                {"id":"implement","member":"builder","instructions":"Implement the function.","depends_on":["design","cases"]}
            ],"final_task":"implement"
        }),
        Some("command") => json!({
            "tasks":[{"id":"repair","member":"operator","instructions":"Correct the failing code.","depends_on":[]}],
            "final_task":"repair"
        }),
        Some("task") if ctx["task"] == "design" => json!({"artifact":"Sum the slice."}),
        Some("task") if ctx["task"] == "cases" => {
            json!({"artifact":"Include negative and empty input."})
        }
        Some("task") if ctx["final"] == true => {
            let source = match previous {
                Some("compile_failed") => "pub fn total(_: &[i32]) -> i32 { 0 }",
                Some("tests_failed") => {
                    "pub fn total(values: &[i32]) -> i32 { values.iter().sum() }"
                }
                None if ctx["inputs"]["design"].is_string()
                    && ctx["inputs"]["cases"].is_string() =>
                {
                    "pub fn total(values: &[i32]) -> i32 { values.sum() }"
                }
                _ => return Err(StatusCode::BAD_REQUEST),
            };
            json!({"source":source})
        }
        Some("review") => json!({"accept":true,"feedback":"Check compiler and test output."}),
        _ => return Err(StatusCode::BAD_REQUEST),
    })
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
                .route("/team", post(echo))
                .route("/commander", post(echo))
                .route("/stats", get(stats))
                .with_state(Shared::default());
            axum::serve(
                listener,
                app.into_make_service_with_connect_info::<SocketAddr>(),
            )
            .await
        })
}
