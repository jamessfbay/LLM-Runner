use super::*;
use axum::{
    body::to_bytes,
    extract::{Path as Param, Request, State},
    http::{header, HeaderMap, StatusCode},
    response::{
        sse::{Event, KeepAlive},
        IntoResponse, Response, Sse,
    },
    routing::{get, post},
    Json, Router,
};
use futures_util::stream;
use sha2::{Digest, Sha256};
use std::{collections::VecDeque, convert::Infallible, time::Duration};
use tokio::task::spawn_blocking;

pub(super) fn routes(team: Arc<Team>) -> Router {
    Router::new()
        .route("/v1/teams", post(submit).get(list))
        .route("/v1/teams/{id}", get(status))
        .route("/v1/teams/{id}/events", get(events))
        .route("/v1/teams/{id}/cancel", post(cancel))
        .route("/v1/teams/{id}/guidance", post(guide))
        .route("/v1/teams/{id}/episode", get(episode))
        .route("/v1/teams/{id}/approve", post(approve))
        .with_state(team)
}

type HttpResult = Result<Response, StatusCode>;
async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> Result<T> + Send + 'static,
) -> Result<T, StatusCode> {
    spawn_blocking(f)
        .await
        .ok()
        .and_then(Result::ok)
        .ok_or(StatusCode::INTERNAL_SERVER_ERROR)
}

fn data(value: Value) -> Response {
    ([(header::CACHE_CONTROL, "no-store")], Json(value)).into_response()
}

async fn submit(State(team): State<Arc<Team>>, request: Request) -> HttpResult {
    let raw = tokio::time::timeout(
        Duration::from_secs(10),
        to_bytes(request.into_body(), 65536),
    )
    .await
    .map_err(|_| StatusCode::REQUEST_TIMEOUT)?
    .map_err(|_| StatusCode::PAYLOAD_TOO_LARGE)?;
    let goal: Goal = serde_json::from_slice(&raw).map_err(|_| StatusCode::BAD_REQUEST)?;
    if identifier(&goal.id).is_err()
        || (team.guidance.is_some() && goal.id.starts_with("mil-"))
        || goal.goal.trim().is_empty()
        || goal
            .memory_from
            .as_ref()
            .is_some_and(|s| identifier(s).is_err())
    {
        return Err(StatusCode::BAD_REQUEST);
    }
    let id = goal.id.clone();
    use db::Submit::*;
    let result = blocking(move || {
        let result = team.queue.submit(
            &goal,
            &team.fingerprint,
            team.profile
                .commander
                .as_ref()
                .map_or(0, |c| c.history_window),
        )?;
        if matches!(result, Accepted) {
            team.wake();
        }
        Ok(result)
    })
    .await?;
    match result {
        Accepted | Duplicate => Ok((
            StatusCode::ACCEPTED,
            data(json!({"id":id,"duplicate":matches!(result,Duplicate)})),
        )
            .into_response()),
        Conflict => Err(StatusCode::CONFLICT),
        Full => Err(StatusCode::TOO_MANY_REQUESTS),
        InvalidMemory => Err(StatusCode::UNPROCESSABLE_ENTITY),
    }
}

async fn list(State(team): State<Arc<Team>>) -> HttpResult {
    Ok(data(blocking(move || team.queue.list()).await?))
}

async fn status(State(team): State<Arc<Team>>, Param(id): Param<String>) -> HttpResult {
    Ok(data(
        blocking(move || team.queue.status(&id))
            .await?
            .ok_or(StatusCode::NOT_FOUND)?,
    ))
}

async fn cancel(State(team): State<Arc<Team>>, Param(id): Param<String>) -> HttpResult {
    change(team, id, "active", "cancelled").await
}

async fn episode(State(team): State<Arc<Team>>, Param(id): Param<String>) -> HttpResult {
    Ok(data(
        blocking(move || team.queue.episode(&id))
            .await?
            .ok_or(StatusCode::NOT_FOUND)?,
    ))
}

async fn guide(
    State(team): State<Arc<Team>>,
    Param(id): Param<String>,
    request: Request,
) -> HttpResult {
    let token = request
        .headers()
        .get("x-team-guidance")
        .ok_or(StatusCode::FORBIDDEN)?;
    if team.guidance != Some(Sha256::digest(token.as_bytes()).into()) {
        return Err(StatusCode::FORBIDDEN);
    }
    let raw = tokio::time::timeout(
        Duration::from_secs(10),
        to_bytes(request.into_body(), 16384),
    )
    .await
    .map_err(|_| StatusCode::REQUEST_TIMEOUT)?
    .map_err(|_| StatusCode::PAYLOAD_TOO_LARGE)?;
    let input: guidance::Input =
        serde_json::from_slice(&raw).map_err(|_| StatusCode::BAD_REQUEST)?;
    if !input.valid(team.profile.allow_guidance_trials == Some(true)) {
        return Err(StatusCode::BAD_REQUEST);
    }
    use guidance::Outcome::*;
    let outcome = blocking(move || {
        let result = team.queue.guide(id, input)?;
        if matches!(result, Queued) {
            team.wake()
        }
        Ok(result)
    })
    .await?;
    match outcome {
        Queued | Duplicate => Ok((
            StatusCode::ACCEPTED,
            data(json!({"duplicate":matches!(outcome,Duplicate)})),
        )
            .into_response()),
        Conflict => Err(StatusCode::CONFLICT),
        Full => Err(StatusCode::TOO_MANY_REQUESTS),
    }
}

async fn approve(
    State(team): State<Arc<Team>>,
    Param(id): Param<String>,
    headers: HeaderMap,
) -> HttpResult {
    let Some(key) = headers.get("x-team-approval") else {
        return Err(StatusCode::FORBIDDEN);
    };
    if team.approval != Some(Sha256::digest(key.as_bytes()).into()) {
        return Err(StatusCode::FORBIDDEN);
    }
    change(team, id, "awaiting_approval", "succeeded").await
}

async fn change(team: Arc<Team>, id: String, from: &'static str, to: &'static str) -> HttpResult {
    if !blocking(move || team.queue.transition(&id, from, to, None, json!({}))).await? {
        return Err(StatusCode::CONFLICT);
    }
    Ok(data(json!({"status":to})))
}

async fn events(
    State(team): State<Arc<Team>>,
    Param(id): Param<String>,
    headers: HeaderMap,
) -> HttpResult {
    let cursor = headers
        .get("last-event-id")
        .map(|v| {
            v.to_str()
                .ok()
                .and_then(|s| s.parse::<i64>().ok())
                .filter(|v| *v >= 0)
                .ok_or(StatusCode::BAD_REQUEST)
        })
        .transpose()?
        .unwrap_or(0);
    let t = team.clone();
    let key = id.clone();
    let rx = blocking(move || t.queue.subscribe(&key))
        .await?
        .ok_or(StatusCode::NOT_FOUND)?;
    let buffer: VecDeque<(i64, String, String)> = VecDeque::new();
    let events = stream::unfold(
        (cursor, rx, buffer),
        move |(mut cursor, mut rx, mut buf)| {
            let team = team.clone();
            let id = id.clone();
            async move {
                loop {
                    if let Some((seq, status, detail)) = buf.pop_front() {
                        cursor = seq;
                        let event = Event::default()
                            .id(seq.to_string())
                            .event(status)
                            .data(detail);
                        return Some((Ok::<_, Infallible>(event), (cursor, rx, buf)));
                    }
                    let t = team.clone();
                    let key = id.clone();
                    buf = blocking(move || t.queue.events(&key, cursor))
                        .await
                        .ok()?
                        .into();
                    if buf.is_empty() {
                        rx.changed().await.ok()?;
                    }
                }
            }
        },
    );
    Ok((
        [(header::CACHE_CONTROL, "no-store")],
        Sse::new(events).keep_alive(KeepAlive::default()),
    )
        .into_response())
}
