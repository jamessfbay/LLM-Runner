use super::*;
use crate::{execute, Request, VERSION};
use tokio::task::{spawn_blocking, JoinSet};

#[derive(Clone, Serialize, Deserialize)]
pub(super) struct ReviewState {
    scores: Vec<Value>,
    final_ms: Option<u64>,
}

pub(super) struct Round {
    hint: Option<String>,
    pub(super) goal: Goal,
    pub(super) memory: Value,
    pub(super) progress: Progress,
    pub(super) scores: Vec<Value>,
    pub(super) final_ms: Option<u64>,
}

pub(super) struct Call<'a> {
    pub member: &'a Member,
    pub node: Option<&'a str>,
    pub context: Value,
}

pub(super) type Candidates = Vec<(String, Value)>;

pub(super) enum Batch<T = Vec<Value>> {
    Complete(T),
    Stop(&'static str),
}

impl Progress {
    // Reserve the entire parallel wave. Never silently drop an expensive member.
    pub(super) fn reserve(&mut self, profile: &Profile, members: &[&Member]) -> bool {
        let n = members.len() as u32;
        let Some(cost) = members.iter().try_fold(self.cost_microusd, |c, m| {
            c.checked_add(m.cost_microusd.unwrap_or(0))
        }) else {
            return false;
        };
        if self.calls + n > profile.max_calls
            || profile.max_cost_microusd.is_some_and(|max| cost > max)
        {
            return false;
        }
        if let Some(limit) = profile.max_tokens {
            let required = profile
                .tokens_per_call
                .unwrap()
                .checked_mul(n.into())
                .and_then(|v| self.tokens.checked_add(v));
            if required.is_none_or(|v| v > limit) {
                return false;
            }
        }
        self.calls += n;
        self.cost_microusd = cost;
        true
    }
}

impl Team {
    pub(super) async fn batch(
        self: &Arc<Self>,
        round: &mut Round,
        stage: &'static str,
        members: &[Member],
        schema: Value,
        context: Value,
    ) -> Result<Batch> {
        let calls = members
            .iter()
            .map(|member| Call {
                member,
                node: None,
                context: context.clone(),
            })
            .collect();
        self.wave(round, stage, calls, schema).await
    }

    pub(super) async fn wave(
        self: &Arc<Self>,
        round: &mut Round,
        stage: &'static str,
        calls: Vec<Call<'_>>,
        schema: Value,
    ) -> Result<Batch> {
        let members: Vec<_> = calls.iter().map(|call| call.member).collect();
        if !round.progress.reserve(&self.profile, &members) {
            round.progress.reason = Some(format!("{stage}: reservation denied"));
            return Ok(Batch::Stop("budget_exhausted"));
        }
        let mut tasks = JoinSet::new();
        for (
            i,
            Call {
                member: m,
                node,
                context,
            },
        ) in calls.into_iter().enumerate()
        {
            let permit = self.engine.slots.clone().acquire_owned().await?;
            let team = self.clone();
            let id = round.goal.id.clone();
            let mut config = self.engine.config.clone();
            config.agent.clone_from(&m.name);
            if let Some(model) = &m.model {
                config.model.clone_from(model);
            }
            if let Some(backend) = &m.backend {
                config.backend = backend.clone();
            }
            let mut prompt = json!({"role":stage,"member":m.name,"instructions":m.instructions,"goal":round.goal.goal,
                "round":round.progress.round,"memory":round.memory,"context":context,
                "token_limit":self.profile.tokens_per_call});
            if let Some(hint) = round.hint.as_ref().filter(|_| stage != "review") {
                prompt["advisory_context"] = json!(hint);
            }
            let mut request_id = format!("team:{id}:{}:{stage}:{}", round.progress.round, m.name);
            if let Some(node) = node {
                request_id.push(':');
                request_id.push_str(node);
            }
            let request = Request {
                protocol: VERSION.into(),
                scope: config.scope.clone(),
                request_id,
                operation: self.profile.operation.clone(),
                timeout_seconds: config.timeout_seconds,
                prompt: serde_json::to_string(&prompt)?,
                output_schema: schema.clone(),
                expected_model: Some(config.model.clone()),
            };
            tasks.spawn_blocking(move || -> Result<_> {
                let _permit = permit;
                ensure!(team.queue.running(&id)?, "job cancelled");
                ensure!(request.prompt.len() <= 512 * 1024, "context too large");
                let receipt = execute(&config, &team.engine.store, &request)?;
                let mut reply: Value = serde_json::from_slice(&receipt.bytes)?;
                let output = reply["output"].take();
                ensure!(
                    serde_json::to_vec(&output)?.len() <= 64 * 1024,
                    "output too large"
                );
                Ok((i, output, reply["usage_tokens"].as_u64()))
            });
        }
        // Drain the wave, including failures. Selection order is stable across replay.
        let mut outputs = vec![Value::Null; members.len()];
        let mut blocked = false;
        let mut exceeded = false;
        while let Some(result) = tasks.join_next().await {
            let Ok(Ok((i, output, tokens))) = result else {
                blocked = true;
                continue;
            };
            outputs[i] = output;
            if let Some(n) = tokens {
                round.progress.tokens = round.progress.tokens.saturating_add(n);
                exceeded |= self.profile.tokens_per_call.is_some_and(|limit| n > limit);
            } else {
                round.progress.unmetered += 1;
                blocked |= self.profile.max_tokens.is_some();
            }
        }
        Ok(if blocked {
            round.progress.reason = Some(format!("{stage}: check receipts and usage"));
            Batch::Stop("blocked")
        } else if exceeded {
            round.progress.reason = Some(format!("{stage}: token limit exceeded"));
            Batch::Stop("budget_exceeded")
        } else {
            Batch::Complete(outputs)
        })
    }

    async fn race(self: &Arc<Self>, r: &mut Round) -> Result<Batch<Candidates>> {
        let p = &self.profile;
        if r.progress.round == 1 {
            if let Some(planner) = &p.planner {
                let names: Vec<_> = p.workers.iter().map(|m| m.name.as_str()).collect();
                let properties = names
                    .iter()
                    .map(|name| ((*name).to_string(), json!({"type":"string"})))
                    .collect::<serde_json::Map<_, _>>();
                let schema = json!({"type":"object","required":names,"properties":properties,"additionalProperties":false});
                let output = match self
                    .batch(
                        r,
                        "plan",
                        std::slice::from_ref(planner),
                        schema,
                        json!({"workers":names,"deliverable":p.output_schema}),
                    )
                    .await?
                {
                    Batch::Stop(status) => return Ok(Batch::Stop(status)),
                    Batch::Complete(mut values) => values.remove(0),
                };
                ensure!(
                    names
                        .iter()
                        .all(|name| output[*name].as_str().is_some_and(|s| !s.trim().is_empty())),
                    "missing assignment"
                );
                r.progress.plan = output;
            }
        }
        let context = json!({"assignments":r.progress.plan,"previous":r.progress.best,"feedback":r.progress.feedback});
        let outputs = match self
            .batch(r, "work", &p.workers, p.output_schema.clone(), context)
            .await?
        {
            Batch::Stop(status) => return Ok(Batch::Stop(status)),
            Batch::Complete(values) => values,
        };
        Ok(Batch::Complete(
            p.workers
                .iter()
                .zip(outputs)
                .map(|(m, o)| (m.name.clone(), o))
                .collect(),
        ))
    }

    async fn step(self: &Arc<Self>, r: &mut Round) -> Result<&'static str> {
        let p = &self.profile;
        if let Some(saved) = r.progress.pending_review.take() {
            r.scores = saved.scores;
            r.final_ms = saved.final_ms;
            return self.finish(r).await;
        }
        let batch = match &p.commander {
            Some(commander) => self.graph_round(r, commander).await?,
            None => self.race(r).await?,
        };
        let outputs = match batch {
            Batch::Stop(status) => return Ok(status),
            Batch::Complete(outputs) => outputs,
        };
        let mut candidates = Vec::new();
        for (member, output) in outputs {
            let schema_valid = self.schema.is_valid(&output);
            let failed: Vec<_> = self
                .rules
                .grade(&output)
                .into_iter()
                .filter_map(|(name, score)| (score < 1.).then_some(name))
                .collect();
            candidates.push(Candidate {
                member,
                round: r.progress.round,
                output,
                failed,
                schema_valid,
                check: None,
            });
        }
        if p.code_check.is_some()
            && self
                .check_candidates(&r.goal.id, &mut candidates)
                .await
                .is_err()
        {
            r.progress.reason = Some("code check unavailable or interrupted".into());
            return Ok("blocked");
        }
        for c in &candidates {
            r.scores
                .push(json!({"member":c.member,"schema_valid":c.schema_valid,"failed":c.failed}));
        }
        let rank = |c: &Candidate| (!c.schema_valid, c.failed.len());
        let winner = candidates.into_iter().min_by_key(rank).unwrap();
        if r.progress
            .best
            .as_ref()
            .is_none_or(|old| rank(&winner) <= rank(old))
        {
            r.progress.best = Some(winner);
        }
        if p.code_check.is_some() && p.reviewer.is_some() {
            // Diagnostics can contain timing-dependent text. Freeze the exact review input
            // before binding a reviewer receipt, even after the grader process is gone.
            r.progress.artifacts = None;
            r.progress.pending_review = Some(ReviewState {
                scores: r.scores.clone(),
                final_ms: r.final_ms,
            });
            self.save_stage(
                r,
                json!({"stage":"verified","round":r.progress.round,
                "calls":r.progress.calls,"scores":r.scores}),
            )
            .await?;
            r.progress.pending_review = None;
        }
        self.finish(r).await
    }

    pub(super) async fn save_stage(self: &Arc<Self>, r: &Round, detail: Value) -> Result<()> {
        let team = self.clone();
        let id = r.goal.id.clone();
        let progress = r.progress.clone();
        let active = spawn_blocking(move || {
            team.queue
                .transition(&id, "running", "running", Some(&progress), detail)
        })
        .await??;
        ensure!(active, "job cancelled");
        Ok(())
    }

    async fn finish(self: &Arc<Self>, r: &mut Round) -> Result<&'static str> {
        let p = &self.profile;
        let best = r.progress.best.as_ref().unwrap();
        let mut passed =
            best.schema_valid && best.failed.is_empty() && best.round == r.progress.round;
        if let Some(reviewer) = &p.reviewer {
            let schema = json!({"type":"object","properties":{"accept":{"type":"boolean"},"feedback":{"type":"string"}},"required":["accept","feedback"],"additionalProperties":false});
            let context = json!({"candidate":best,"scores":r.scores,"deliverable":p.output_schema});
            let review = match self
                .batch(r, "review", std::slice::from_ref(reviewer), schema, context)
                .await?
            {
                Batch::Stop(status) => return Ok(status),
                Batch::Complete(mut values) => values.remove(0),
            };
            ensure!(
                review["accept"].is_boolean() && review["feedback"].is_string(),
                "invalid review"
            );
            passed &= review["accept"] == true;
            r.progress.feedback = review;
        }
        Ok(if passed {
            if r.progress
                .guidance
                .as_ref()
                .is_some_and(|g| g.arm != "primary")
            {
                "trial_passed"
            } else if p.require_approval {
                "awaiting_approval"
            } else {
                "succeeded"
            }
        } else if p.guidance_after_round == Some(r.progress.round) {
            "awaiting_guidance"
        } else if r.progress.round >= p.max_rounds {
            "exhausted"
        } else {
            "running"
        })
    }

    pub(super) async fn drive(self: &Arc<Self>, goal: Goal, progress: Progress) -> Result<()> {
        let memory = if let Some(source) = goal.memory_from.clone() {
            let team = self.clone();
            let mut saved = spawn_blocking(move || team.queue.status(&source))
                .await??
                .unwrap();
            saved["progress"]["best"]["output"].take()
        } else {
            Value::Null
        };
        let hint = if let Some(g) = progress.guidance.clone() {
            let team = self.clone();
            let id = goal.id.clone();
            spawn_blocking(move || team.queue.hint(&id, &g)).await??
        } else {
            None
        };
        let mut r = Round {
            hint,
            goal,
            memory,
            progress,
            scores: Vec::new(),
            final_ms: None,
        };
        loop {
            if r.progress.artifacts.is_none() && r.progress.pending_review.is_none() {
                r.progress.round += 1;
            }
            r.progress.reason = None;
            r.scores.clear();
            r.final_ms = None;
            let status = self.step(&mut r).await.unwrap_or_else(|_| {
                r.progress.reason =
                    Some("invalid planning or review response, or interrupted stage".into());
                "blocked"
            });
            r.progress.artifacts = None;
            let team = self.clone();
            let (next, changed) = spawn_blocking(move || -> Result<_> {
                let progress = &r.progress;
                let detail = json!({
                    "round":progress.round, "calls":progress.calls, "tokens":progress.tokens,
                    "unmetered":progress.unmetered, "cost_microusd":progress.cost_microusd,
                    "scores":r.scores, "best":progress.best.as_ref().map(|c|&c.member),
                    "reason":progress.reason, "final_ms":if r.scores.is_empty(){None}else{r.final_ms}
                });
                let changed =
                    team.queue
                        .transition(&r.goal.id, "running", status, Some(progress), detail)?;
                Ok((r, changed))
            })
            .await??;
            if !changed || status != "running" {
                break;
            }
            r = next;
        }
        Ok(())
    }
}
