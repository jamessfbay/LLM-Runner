//! Read-only, fixed-feature batch inference. Model, feature contract and rows are
//! bound to one snapshot. A batch identifies groups to score, never cached ranks.
use anyhow::{ensure, Result};
use serde::Deserialize;
use serde_json::json;
use sha2::{Digest, Sha256};
use std::io::{self, BufRead, Write};
use std::thread;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Forest {
    version: u32,
    trees: Vec<Vec<(i32, f64, i32, i32)>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    model: Forest,
    width: usize,
    top: usize,
    groups: Vec<Vec<(String, Vec<f64>)>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Batch {
    snapshot: String,
    groups: Vec<usize>,
    workers: usize,
}

impl Snapshot {
    fn validate(&self) -> Result<()> {
        ensure!(
            self.model.version == 1 && (1..=256).contains(&self.model.trees.len()),
            "invalid model"
        );
        ensure!(
            (1..=4096).contains(&self.width) && (1..=100).contains(&self.top),
            "invalid dimensions"
        );
        for tree in &self.model.trees {
            ensure!((1..=511).contains(&tree.len()), "bad tree length");
            for (i, &(column, value, left, right)) in tree.iter().enumerate() {
                let terminal = (column, left, right) == (-1, -1, -1);
                let branch = (0..self.width as i32).contains(&column)
                    && [left, right]
                        .iter()
                        .all(|&j| j > i as i32 && j < tree.len() as i32);
                ensure!(
                    (terminal || branch) && value.is_finite(),
                    "invalid tree node"
                );
            }
        }
        for rows in &self.groups {
            let mut seen = std::collections::HashSet::new();
            for (id, features) in rows {
                ensure!(
                    !id.trim().is_empty()
                        && seen.insert(id)
                        && features.len() == self.width
                        && features.iter().all(|x| x.is_finite()),
                    "invalid row"
                );
            }
        }
        Ok(())
    }

    fn rank(&self, group: usize) -> Result<Vec<&str>> {
        let mut scores = Vec::new();
        for (id, features) in &self.groups[group] {
            let mut score = 0.0;
            for tree in &self.model.trees {
                let mut node = 0;
                loop {
                    let (column, threshold, left, right) = tree[node];
                    if column == -1 {
                        score += threshold;
                        break;
                    }
                    node = if features[column as usize] <= threshold {
                        left
                    } else {
                        right
                    } as usize;
                }
            }
            ensure!(score.is_finite(), "score overflow");
            scores.push((id.as_str(), score));
        }
        scores.sort_by(|a, b| b.1.total_cmp(&a.1));
        Ok(scores
            .into_iter()
            .take(self.top)
            .map(|(id, _)| id)
            .collect())
    }

    fn predict(&self, batch: &Batch) -> Result<Vec<Vec<&str>>> {
        ensure!(
            (1..=16).contains(&batch.workers)
                && (1..=65536).contains(&batch.groups.len())
                && batch.groups.iter().all(|&i| i < self.groups.len()),
            "invalid request"
        );
        thread::scope(|s| {
            let workers: Vec<_> = batch
                .groups
                .chunks(batch.groups.len().div_ceil(batch.workers))
                .map(|part| {
                    s.spawn(move || {
                        part.iter()
                            .map(|&i| self.rank(i))
                            .collect::<Result<Vec<_>>>()
                    })
                })
                .collect();
            let mut output = Vec::with_capacity(batch.groups.len());
            for w in workers {
                output.extend(w.join().map_err(|_| anyhow::anyhow!("worker failure"))??);
            }
            Ok(output)
        })
    }
}

fn main() -> Result<()> {
    let mut input = io::stdin().lock().lines();
    let mut out = io::BufWriter::new(io::stdout().lock());
    let line = input
        .next()
        .ok_or_else(|| anyhow::anyhow!("expected snapshot"))??;
    let snapshot = format!("{:x}", Sha256::digest(line.as_bytes()));
    let state: Snapshot = serde_json::from_str(&line)?;
    drop(line);
    state.validate()?;
    writeln!(
        out,
        "{}",
        json!({"snapshot":snapshot,"groups":state.groups.len()})
    )?;
    out.flush()?;
    for request in input {
        let batch: Batch = serde_json::from_str(&request?)?;
        ensure!(batch.snapshot == snapshot, "snapshot mismatch");
        writeln!(
            out,
            "{}",
            json!({"snapshot":snapshot,"ranks":state.predict(&batch)?})
        )?;
        out.flush()?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preserves_ties_and_rejects_cycles() {
        let mut state: Snapshot = serde_json::from_value(json!({"model":{"version":1,"trees":[
            [[0,1,1,2],[-1,3,-1,-1],[-1,0,-1,-1]]]},"width":1,"top":2,
            "groups":[[["a",[3]],["b",[1]],["c",[0]]],[]]}))
        .unwrap();
        state.validate().unwrap();
        let mut request = Batch {
            snapshot: "test".into(),
            groups: vec![1, 0, 1],
            workers: 4,
        };
        assert_eq!(
            state.predict(&request).unwrap(),
            vec![vec![], vec!["b", "c"], vec![]]
        );
        request.groups.push(2);
        assert!(state.predict(&request).is_err());
        state.model.trees[0][0].2 = 0;
        assert!(state.validate().is_err());
    }
}
