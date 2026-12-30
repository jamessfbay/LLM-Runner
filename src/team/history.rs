//! Snapshot historical evidence at admission. A restart must not change a bound prompt.
use super::*;
use rusqlite::Transaction;
use std::collections::BTreeMap;

#[derive(Clone, Default, Serialize, Deserialize)]
pub(super) struct History {
    pub examples: Vec<Example>,
    members: BTreeMap<String, Stats>,
}

#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Example {
    pub id: String,
    goal: String,
}

#[derive(Clone, Default, Serialize, Deserialize)]
struct Stats {
    attempts: u64,
    accepted: u64,
    total_ms: u64,
}

impl History {
    pub fn snapshot(tx: &Transaction, window: u16) -> Result<Self> {
        let mut history = Self::default();
        let mut jobs = tx.prepare_cached(
            "SELECT id,substr(json_extract(goal,'$.goal'),1,256),status FROM jobs
             WHERE status IN ('succeeded','exhausted') AND json_extract(progress,'$.guidance') IS NULL
             ORDER BY seq DESC LIMIT ?1",
        )?;
        let mut events=tx.prepare_cached(
            "SELECT json_extract(detail,'$.scores[0].member'),json_extract(detail,'$.final_ms'),status
             FROM events WHERE job=?1 AND json_extract(detail,'$.final_ms') IS NOT NULL")?;
        let mut rows = jobs.query([window])?;
        while let Some(row) = rows.next()? {
            let id: String = row.get(0)?;
            let successful = row.get::<_, String>(2)? == "succeeded";
            let mut scores = events.query([&id])?;
            while let Some(score) = scores.next()? {
                let entry = history.members.entry(score.get(0)?).or_default();
                entry.attempts += 1;
                entry.total_ms += score.get::<_, u64>(1)?;
                if successful
                    && matches!(
                        score.get::<_, String>(2)?.as_str(),
                        "succeeded" | "awaiting_approval"
                    )
                {
                    entry.accepted += 1;
                }
            }
            if successful {
                history.examples.push(Example {
                    id,
                    goal: row.get(1)?,
                });
            }
        }
        Ok(history)
    }

    // Laplace smoothing gives an untried model a 1/2 prior. Break ties by rate,
    // latency and finally roster order. Never let a plan introduce a new model.
    pub fn select<'a>(&self, workers: &'a [Member], remaining: Option<u64>) -> Option<&'a Member> {
        workers
            .iter()
            .filter(|m| remaining.is_none_or(|lim| m.cost_microusd.unwrap_or(0) <= lim))
            .min_by_key(|m| {
                let stats = self.members.get(&m.name).cloned().unwrap_or_default();
                let reliability = (stats.accepted + 1) * 1_000_000 / (stats.attempts + 2);
                let latency = stats
                    .total_ms
                    .checked_div(stats.attempts)
                    .unwrap_or(u64::MAX);
                (
                    std::cmp::Reverse(reliability),
                    m.cost_microusd.unwrap_or(u64::MAX),
                    latency,
                )
            })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn automatic_selection_respects_price_then_latency_for_equal_records() {
        let mut h = History::default();
        let workers: Vec<Member> = serde_json::from_value(json!([
            {"name":"slow","instructions":"a","cost_microusd":2},
            {"name":"fast","instructions":"b","cost_microusd":2},
            {"name":"expert","instructions":"c","cost_microusd":4}
        ]))
        .unwrap();
        for (name, accepted, total_ms) in [("slow", 1, 50), ("fast", 1, 10), ("expert", 2, 100)] {
            h.members.insert(
                name.into(),
                Stats {
                    attempts: 2,
                    accepted,
                    total_ms,
                },
            );
        }
        assert_eq!(h.select(&workers, None).unwrap().name, "expert");
        assert_eq!(h.select(&workers, Some(3)).unwrap().name, "fast");
        assert!(h.select(&workers, Some(1)).is_none());
    }
}
