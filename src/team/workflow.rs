use super::*;
use crate::{execute, Request, VERSION};
use tokio::task::{spawn_blocking, JoinSet};

struct Round {
    goal: Goal,
    memory: Value,
    progress: Progress,
    scores: Vec<Value>,
}

enum Batch {
    Complete(Vec<Value>),
    Stop(&'static str),
}

impl Progress {
    // Reserve the entire parallel wave. Never silently drop an expensive member.
    fn reserve(&mut self, profile: &Profile, members: &[Member]) -> bool {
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
    async fn batch(
        self: &Arc<Self>,
        round: &mut Round,
        stage: &'static str,
        members: &[Member],
        schema: Value,
        context: Value,
    ) -> Result<Batch> {
        if !round.progress.reserve(&self.profile, members) {
            round.progress.reason = Some(format!("{stage}: reservation denied"));
            return Ok(Batch::Stop("budget_exhausted"));
        }
        let mut tasks = JoinSet::new();
        for (i, m) in members.iter().enumerate() {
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
            let prompt = json!({"role":stage,"member":m.name,"instructions":m.instructions,"goal":round.goal.goal,
                "round":round.progress.round,"memory":round.memory,"context":context,
                "token_limit":self.profile.tokens_per_call});
            let request = Request {
                protocol: VERSION.into(),
                scope: config.scope.clone(),
                request_id: format!("team:{id}:{}:{stage}:{}", round.progress.round, m.name),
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

    async fn step(self: &Arc<Self>, r: &mut Round) -> Result<&'static str> {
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
                    Batch::Stop(status) => return Ok(status),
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
            Batch::Stop(status) => return Ok(status),
            Batch::Complete(values) => values,
        };
        let mut candidates = Vec::new();
        for (member, output) in p.workers.iter().zip(outputs) {
            let schema_valid = self.schema.is_valid(&output);
            let failed: Vec<_> = self
                .rules
                .grade(&output)
                .into_iter()
                .filter_map(|(name, score)| (score < 1.).then_some(name))
                .collect();
            r.scores
                .push(json!({"member":member.name,"schema_valid":schema_valid,"failed":failed}));
            candidates.push(Candidate {
                member: member.name.clone(),
                round: r.progress.round,
                output,
                failed,
                schema_valid,
            });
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
            if p.require_approval {
                "awaiting_approval"
            } else {
                "succeeded"
            }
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
        let mut r = Round {
            goal,
            memory,
            progress,
            scores: Vec::new(),
        };
        loop {
            r.progress.round += 1;
            r.scores.clear();
            let status = self.step(&mut r).await.unwrap_or_else(|_| {
                r.progress.reason =
                    Some("invalid planning or review response, or interrupted stage".into());
                "blocked"
            });
            let team = self.clone();
            let (next, changed) = spawn_blocking(move || -> Result<_> {
                let progress = &r.progress;
                let detail = json!({
                    "round":progress.round, "calls":progress.calls, "tokens":progress.tokens,
                    "unmetered":progress.unmetered, "cost_microusd":progress.cost_microusd,
                    "scores":r.scores, "best":progress.best.as_ref().map(|c|&c.member),
                    "reason":progress.reason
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
