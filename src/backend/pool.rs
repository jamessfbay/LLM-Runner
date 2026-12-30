//! Only probe operator-listed origins. Never fail over an uncertain dispatch.
use super::*;
use tokio::task::JoinSet;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Worker {
    origin: String,
    bearer_file: PathBuf,
    agent: String,
    revision: String,
}

pub(crate) fn validate_workers(workers: &[Worker]) -> Result<()> {
    ensure!((1..=16).contains(&workers.len()), "expected 1-16 workers");
    let mut origins = std::collections::HashSet::new();
    for worker in workers {
        let url = endpoint_url(&worker.origin)?;
        ensure!(
            url.path() == "/"
                && origins.insert(url)
                && !worker.agent.trim().is_empty()
                && !worker.revision.trim().is_empty(),
            "invalid or duplicate runner origin"
        );
        credential(&worker.bearer_file)?;
    }
    Ok(())
}

#[derive(Deserialize)]
struct Capacity {
    protocol: String,
    model: String,
    agent: String,
    revision: String,
    scope: Vec<String>,
    operations: Vec<String>,
    available: usize,
}

async fn probe(worker: Worker, budget: Duration) -> Result<(Worker, Capacity)> {
    let url = endpoint_url(&worker.origin)?.join("/v1/worker")?;
    let reply = gateway()?
        .get(url)
        .timeout(budget)
        .bearer_auth(credential(&worker.bearer_file)?)
        .send()
        .await?
        .error_for_status()?;
    let state: Capacity = serde_json::from_slice(&read_body(reply).await?)?;
    Ok((worker, state))
}

pub(super) async fn dispatch(
    workers: &[Worker],
    r: &Request,
    c: &Config,
    binding: &str,
    budget: Duration,
) -> Result<Reply> {
    let started = Instant::now();
    let mut probes = JoinSet::new();
    for w in workers {
        probes.spawn(probe(
            w.clone(),
            (budget / 3).min(Duration::from_millis(750)),
        ));
    }
    let mut ready = Vec::new();
    // Give healthy peers a short window to report their capacity. A slow
    // peer must not consume the entire probe budget on every dispatch.
    let mut selection_deadline = None;
    loop {
        let result = match selection_deadline {
            None => probes.join_next().await,
            Some(end) => tokio::time::timeout_at(end, probes.join_next())
                .await
                .unwrap_or(None),
        };
        let Some(result) = result else { break };
        let Ok(Ok((worker, s))) = result else {
            continue;
        };
        if s.available > 0
            && s.protocol == VERSION
            && s.model == c.model
            && s.scope == r.scope
            && s.operations.contains(&r.operation)
            && s.agent == worker.agent
            && s.revision == worker.revision
        {
            selection_deadline
                .get_or_insert_with(|| tokio::time::Instant::now() + Duration::from_millis(20));
            ready.push((
                std::cmp::Reverse(s.available),
                sha(format!("{binding}:{}", worker.origin)),
                worker,
            ));
        }
    }
    probes.abort_all();
    ready.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    let mut request = serde_json::to_value(r)?;
    let id = format!("worker:{binding}");
    request["request_id"] = json!(id);
    for (_, _, worker) in ready {
        let url = endpoint_url(&worker.origin)?.join("/v1/run")?;
        let remaining = budget
            .checked_sub(started.elapsed())
            .context("worker deadline exceeded")?;
        ensure!(!remaining.is_zero(), "worker deadline exceeded");
        let response = gateway()?
            .post(url)
            .timeout(remaining)
            .bearer_auth(credential(&worker.bearer_file)?)
            .json(&request)
            .send()
            .await?;
        // Our own service sets this header only before reading the body or claiming a receipt.
        if response.status() == reqwest::StatusCode::TOO_MANY_REQUESTS
            && response
                .headers()
                .get("x-runner-admission")
                .is_some_and(|v| v == "rejected")
        {
            continue;
        }
        ensure!(response.status().is_success(), "worker rejected dispatch");
        let mut receipt: Value = serde_json::from_slice(&read_body(response).await?)?;
        ensure!(
            receipt["protocol"] == VERSION
                && receipt["request_id"] == id
                && receipt["operation"] == r.operation
                && receipt["status"] == "returned"
                && receipt["agent"] == worker.agent
                && receipt["revision"] == worker.revision
                && receipt["output_sha256"] == sha(serde_json::to_vec(&receipt["output"])?),
            "unexpected worker receipt"
        );
        return Ok(Reply {
            output: receipt["output"].take(),
            usage_tokens: serde_json::from_value(receipt["usage_tokens"].take())?,
        });
    }
    anyhow::bail!("no available matching remote worker")
}
