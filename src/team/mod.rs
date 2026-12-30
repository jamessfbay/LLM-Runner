//! One trusted profile per state directory. Only goals and references cross the API.
mod code_check;
mod db;
mod graph;
mod guidance;
mod history;
mod http;
mod workflow;
mod writer;

use crate::{
    backend::Backend,
    bounded,
    eval::{identifier, rules::Rules, verifier},
    sha, Engine,
};
use anyhow::{ensure, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{fs::File, path::Path, sync::Arc};
use tokio::sync::watch;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Member {
    name: String,
    instructions: String,
    model: Option<String>,
    backend: Option<Backend>,
    cost_microusd: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Profile {
    operation: String,
    planner: Option<Member>,
    // Omit new options in the original deployment fingerprint.
    #[serde(skip_serializing_if = "Option::is_none")]
    commander: Option<graph::Commander>,
    #[serde(skip_serializing_if = "Option::is_none")]
    code_check: Option<code_check::Check>,
    workers: Vec<Member>,
    reviewer: Option<Member>,
    output_schema: Value,
    rules: Value,
    max_rounds: u32,
    max_calls: u32,
    max_tokens: Option<u64>,
    tokens_per_call: Option<u64>,
    max_cost_microusd: Option<u64>,
    #[serde(default)]
    require_approval: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    guidance_after_round: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    allow_guidance_trials: Option<bool>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Goal {
    id: String,
    goal: String,
    memory_from: Option<String>,
}

#[derive(Clone, Default, Deserialize, Serialize)]
struct Progress {
    #[serde(skip_serializing_if = "Option::is_none")]
    guidance: Option<guidance::Receipt>,
    round: u32,
    calls: u32,
    tokens: u64,
    unmetered: u32,
    cost_microusd: u64,
    plan: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    artifacts: Option<std::collections::BTreeMap<String, Value>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    history: Option<history::History>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pending_review: Option<workflow::ReviewState>,
    best: Option<Candidate>,
    feedback: Value,
    reason: Option<String>,
}

#[derive(Clone, Deserialize, Serialize)]
struct Candidate {
    member: String,
    round: u32,
    output: Value,
    failed: Vec<String>,
    schema_valid: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    check: Option<code_check::Report>,
}

pub(crate) struct Team {
    engine: Arc<Engine>,
    profile: Profile,
    fingerprint: String,
    schema: jsonschema::Validator,
    rules: Rules,
    approval: Option<[u8; 32]>,
    guidance: Option<[u8; 32]>,
    queue: db::Queue,
    wake: watch::Sender<()>,
}

impl Team {
    pub fn open(
        engine: Arc<Engine>,
        path: &Path,
        approval: Option<[u8; 32]>,
        guidance: Option<[u8; 32]>,
        limit: u16,
    ) -> Result<Arc<Self>> {
        let mut profile: Profile = serde_json::from_slice(&bounded(File::open(path)?)?)?;
        ensure!(
            profile.guidance_after_round.is_some() == guidance.is_some()
                && profile
                    .guidance_after_round
                    .is_none_or(|n| n > 0 && n < profile.max_rounds)
                && (profile.allow_guidance_trials != Some(true) || guidance.is_some()),
            "guidance requires an independent key and a remaining round"
        );
        ensure!(
            profile.require_approval == approval.is_some(),
            "approval policy and --team-approval-file must match"
        );
        ensure!(
            engine.config.operations.contains(&profile.operation)
                && !profile.operation.trim().is_empty(),
            "team operation not allowed"
        );
        ensure!(
            (1..=32).contains(&profile.workers.len())
                && (1..=100).contains(&profile.max_rounds)
                && (1..=3400).contains(&profile.max_calls),
            "invalid team size or limits"
        );
        ensure!(
            profile.output_schema["type"] == "object",
            "object schema required"
        );
        ensure!(
            matches!(
                (profile.max_tokens, profile.tokens_per_call),
                (None, None) | (Some(1..), Some(1..))
            ),
            "set both token limits or neither"
        );
        let mut names = std::collections::HashSet::new();
        for m in profile
            .planner
            .iter_mut()
            .chain(&mut profile.workers)
            .chain(&mut profile.reviewer)
        {
            identifier(&m.name)?;
            ensure!(
                names.insert(m.name.clone())
                    && !m.instructions.trim().is_empty()
                    && m.model.as_ref().is_none_or(|s| !s.trim().is_empty()),
                "invalid or duplicate team member"
            );
            ensure!(
                profile.max_cost_microusd.is_none() || m.cost_microusd.is_some(),
                "missing per-call rate"
            );
            if let Some(Backend::RunnerPool { workers }) = &m.backend {
                crate::backend::pool::validate_workers(workers)?;
            }
            if let Some(Backend::Workspace { image, .. }) = &mut m.backend {
                *image = verifier::image_id(image, true)?;
            }
        }
        if let Some(commander) = &profile.commander {
            ensure!(
                profile.planner.is_some()
                    && (1..=32).contains(&commander.max_tasks)
                    && commander.history_window <= 64,
                "commander requires a planner, max_tasks in 1..=32 and history_window in 0..=64"
            );
        }
        if let Some(check) = &mut profile.code_check {
            check.prepare()?;
        }
        let fingerprint = sha(serde_json::to_vec(&("team/v1", &engine.config, &profile))?);
        let schema = jsonschema::validator_for(&profile.output_schema)?;
        let rules = Rules::compile(&serde_json::to_vec(&profile.rules)?)?;
        let queue = db::Queue::open(&engine, &fingerprint, limit)?;
        Ok(Arc::new(Self {
            engine,
            profile,
            fingerprint,
            schema,
            rules,
            approval,
            guidance,
            queue,
            wake: watch::channel(()).0,
        }))
    }

    pub fn routes(self: &Arc<Self>) -> axum::Router {
        http::routes(self.clone())
    }

    pub fn start(
        self: &Arc<Self>,
        count: usize,
        stop: watch::Receiver<bool>,
    ) -> Vec<tokio::task::JoinHandle<Result<()>>> {
        (0..count)
            .map(|_| {
                let team = self.clone();
                let mut wake = self.wake.subscribe();
                let stop = stop.clone();
                tokio::spawn(async move {
                    while !*stop.borrow() {
                        let t = team.clone();
                        let job = tokio::task::spawn_blocking(move || t.queue.claim()).await??;
                        let Some((goal, progress)) = job else {
                            if wake.changed().await.is_err() {
                                break;
                            }
                            continue;
                        };
                        let id = goal.id.clone();
                        let t = team.clone();
                        // A separate task catches panics without losing a scheduler slot.
                        let result =
                            tokio::spawn(async move { t.drive(goal, progress).await }).await;
                        if !matches!(result, Ok(Ok(()))) {
                            let t = team.clone();
                            tokio::task::spawn_blocking(move || {
                                t.queue.transition(
                                    &id,
                                    "running",
                                    "blocked",
                                    None,
                                    json!({"reason":"check_receipts"}),
                                )
                            })
                            .await??;
                        }
                    }
                    Ok(())
                })
            })
            .collect()
    }

    pub fn wake(&self) {
        self.wake.send_replace(());
    }
}
