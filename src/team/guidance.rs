//! One operator intervention at a durable, failed round boundary.
//! Raw hints stay in private state; the evidence view contains only bindings.
use super::*;
use rusqlite::{params, OptionalExtension};
use std::collections::BTreeMap;

#[derive(Clone, Copy, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Kind {
    Retry,
    Clarification,
    Information,
    Environment,
    Direction,
    Location,
    Solution,
    Implementation,
}
#[derive(Clone, Copy, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Actor {
    Human,
    Mentor,
    Script,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Input {
    checkpoint: String,
    actor: Actor,
    kind: Kind,
    seconds: u32,
    hint: Option<String>,
    // Supplying a distinct candidate explicitly requests the three additional arms.
    heuristic: Option<String>,
}

#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Receipt {
    checkpoint: String,
    pub(super) arm: String,
    actor: Actor,
    kind: Kind,
    seconds: u32,
    hint_sha256: Option<String>,
}

impl Input {
    pub fn valid(&self, trials: bool) -> bool {
        let text = |s: &String| !s.trim().is_empty() && s.len() <= 2048;
        self.checkpoint.len() == 64
            && self.checkpoint.bytes().all(|b| b.is_ascii_hexdigit())
            && self.seconds <= 86400
            && (self.actor == Actor::Human || self.seconds == 0)
            && (self.actor != Actor::Human || self.kind == Kind::Retry || self.seconds > 0)
            && match self.kind {
                Kind::Retry => self.hint.is_none() && self.heuristic.is_none(),
                _ => {
                    self.hint.as_ref().is_some_and(text)
                        && self.heuristic.as_ref().is_none_or(|s| {
                            trials
                                && text(s)
                                && self.hint.as_ref().unwrap().trim() != s.trim()
                                && matches!(
                                    self.kind,
                                    Kind::Direction | Kind::Location | Kind::Solution
                                )
                        })
                }
            }
    }
}

fn checkpoint(profile: &str, goal: &str, before: &str) -> String {
    sha(serde_json::to_vec(&("mil/v1", profile, goal, before)).unwrap())
}

pub(super) enum Outcome {
    Queued,
    Duplicate,
    Conflict,
    Full,
}

impl db::Queue {
    pub(super) fn hint(&self, id: &str, g: &Receipt) -> Result<Option<String>> {
        let hint: Option<String> = self.db().query_row(
            "SELECT hint FROM guidance WHERE job=?1 AND checkpoint=?2 AND arm=?3",
            params![id, g.checkpoint, g.arm],
            |r| r.get(0),
        )?;
        ensure!(hint.as_ref().map(sha) == g.hint_sha256, "guidance changed");
        Ok(hint)
    }

    pub(super) fn guide(&self, id: String, input: Input) -> Result<Outcome> {
        let limit = self.limit;
        self.writer.write(move |tx|{
            let binding=sha(serde_json::to_vec(&input)?);
            let prior:Option<String>=tx.query_row("SELECT request_hash FROM guidance WHERE job=?1 AND arm='primary'",[&id],|r|r.get(0)).optional()?;
            if let Some(s)=prior {
                return Ok(if s==binding {Outcome::Duplicate} else {Outcome::Conflict});
            }
            let Some((profile,goal,before))=tx.query_row(
                "SELECT profile,goal,progress FROM jobs WHERE id=?1 AND status='awaiting_guidance'",
                [&id], |r|Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,String>(2)?))
            ).optional()? else { return Ok(Outcome::Conflict); };
            if checkpoint(&profile,&goal,&before)!=input.checkpoint {return Ok(Outcome::Conflict)}
            let mut arms=vec![("primary",input.hint)];
            if let Some(rule)=input.heuristic {
                arms.extend([("retry",None),("reflection",Some("Reconsider the failure and check another explanation.".into())),("heuristic",Some(rule))]);
            }
            let queued:usize=tx.query_row("SELECT count(*) FROM jobs WHERE status='queued'",[],|r|r.get(0))?;
            if queued+arms.len()>usize::from(limit){return Ok(Outcome::Full)}
            let mut progress:Progress=serde_json::from_str(&before)?;
            let mut task:Goal=serde_json::from_str(&goal)?;
            for (arm,hint) in arms {
                let primary=arm=="primary";
                task.id=if primary {id.clone()} else {format!("mil-{}-{arm}",&binding[..32])};
                let receipt=Receipt{
                    checkpoint:input.checkpoint.clone(),arm:arm.into(),
                    kind:if primary {input.kind} else if hint.is_none() {Kind::Retry} else {Kind::Direction},
                    actor:if primary {input.actor} else {Actor::Script},
                    seconds:if primary {input.seconds} else {0},hint_sha256:hint.as_ref().map(sha)};
                let event=json!({"stage":"resume","guidance":receipt,"round":progress.round});
                progress.guidance=Some(receipt);
                let state=serde_json::to_string(&progress)?;
                if primary {
                    tx.execute("UPDATE jobs SET status='queued',progress=?1 WHERE id=?2",params![state,id])?;
                } else {
                    tx.execute("INSERT INTO jobs(id,profile,goal,status,progress) VALUES(?1,?2,?3,'queued',?4)",
                        params![task.id,profile,serde_json::to_string(&task)?,state])?;
                }
                tx.execute("INSERT INTO guidance(job,parent,arm,checkpoint,before_progress,request_hash,hint)
                     VALUES(?1,?2,?3,?4,?5,?6,?7)",params![task.id,id,arm,input.checkpoint,before,binding,hint])?;
                db::record(tx,&task.id,"queued",event)?;
            }
            Ok(Outcome::Queued)
        })
    }

    pub(super) fn episode(&self, id: &str) -> Result<Option<Value>> {
        let db = self.db();
        let tx = db.unchecked_transaction()?;
        let Some((profile, goal, status, current)) = tx
            .query_row(
                "SELECT profile,goal,status,progress FROM jobs WHERE id=?1",
                [id],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?,
                    ))
                },
            )
            .optional()?
        else {
            return Ok(None);
        };
        let mut arms = BTreeMap::new();
        let mut saved = current;
        let mut stmt=tx.prepare("SELECT g.job,g.arm,g.before_progress,j.status,j.progress,g.created_at FROM guidance g JOIN jobs j ON g.job=j.id WHERE g.parent=?1")?;
        let mut rows = stmt.query([id])?;
        while let Some(row) = rows.next()? {
            let arm: String = row.get(1)?;
            saved = row.get(2)?;
            let state: String = row.get(4)?;
            let p: Progress = serde_json::from_str(&state)?;
            let outcome: String = row.get(3)?;
            let g = p.guidance.as_ref().unwrap();
            ensure!(
                g.checkpoint == checkpoint(&profile, &goal, &saved),
                "checkpoint mismatch"
            );
            let verdict = match outcome.as_str() {
                "trial_passed" | "succeeded" | "awaiting_approval" => Some(true),
                "exhausted" => Some(false),
                _ => None,
            };
            arms.insert(arm,json!({"job":row.get::<_,String>(0)?,"status":outcome,"guidance":g,
                "guided_at":row.get::<_,String>(5)?,"checks_passed":verdict,"round":p.round,"calls":p.calls,
                "tokens":p.tokens,"cost_microusd":p.cost_microusd,"progress_sha256":sha(&state),
                "output_sha256":p.best.as_ref().map(|c|sha(c.output.to_string()))}));
        }
        let before: Progress = serde_json::from_str(&saved)?;
        let pin = if status == "awaiting_guidance" || !arms.is_empty() {
            Some(checkpoint(&profile, &goal, &saved))
        } else {
            None
        };
        Ok(Some(
            json!({"schema":"runner.episode/v1","job":id,"status":status,"checkpoint":pin,
            "profile_sha256":profile,"goal_sha256":sha(goal),"arms":arms,
            "before":{"round":before.round,"calls":before.calls,"tokens":before.tokens,
                "cost_microusd":before.cost_microusd,"output_sha256":before.best.map(|c|sha(c.output.to_string()))},
            "production_authorized":false}),
        ))
    }
}
