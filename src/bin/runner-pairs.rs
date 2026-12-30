//! Check independently collected rows against a precommitted cohort before NOX prepare.
use anyhow::{ensure, Context, Result};
use clap::Parser;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashSet},
    fs::File,
    io::{self, Read, Seek, Write},
    path::PathBuf,
    process::Command,
};

#[derive(Parser)]
#[command(about = "Check a frozen replay/shadow cohort and emit an unsigned NOX panel")]
struct Cli {
    #[arg(long)]
    manifest: PathBuf,
    /// Digest recorded by the independent evaluator before either arm ran.
    #[arg(long)]
    expect_sha256: String,
    #[arg(long)]
    nox_bin: PathBuf,
    #[arg(long)]
    nox_config: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Manifest {
    schema: String,
    tenant: String,
    project: String,
    repository: String,
    experiment: Experiment,
    cases: Vec<Case>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Case {
    case_id: String,
    input_sha256: String,
}

#[derive(Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Experiment {
    epoch: String,
    snapshot: String,
    kind: String,
    baseline: String,
    candidate: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Batch {
    manifest_sha256: String,
    experiment: Experiment,
    rows: Vec<Row>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Row {
    case_id: String,
    input_sha256: String,
    arm: String,
    result: Observation,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Observation {
    strategy_version: String,
    source_record_id: String,
    evidence_id: String,
    accepted: bool,
    contract_passed: bool,
    policy_violations: u64,
    cost: serde_json::Number,
    elapsed_ms: u64,
    repair_attempts: u64,
}

fn read(src: impl Read) -> Result<Vec<u8>> {
    const LIMIT: u64 = 16 * 1024 * 1024;
    let mut bytes = vec![];
    src.take(LIMIT + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= LIMIT, "input exceeds 16 MiB");
    Ok(bytes)
}

fn parse<T: DeserializeOwned>(bytes: &[u8]) -> Result<T> {
    serde_json::from_slice(bytes)
        .map_err(|e| anyhow::anyhow!("invalid data at line {} column {}", e.line(), e.column()))
}

fn id(s: &str) -> bool {
    (1..=256).contains(&s.len())
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_./:@+".contains(&b))
}

fn check<'a>(m: &'a Manifest, b: &Batch, pin: &str) -> Result<BTreeMap<&'a str, &'a str>> {
    let e = &m.experiment;
    ensure!(
        m.schema == "llm-runner.repair-cohort/v1"
            && !m.cases.is_empty()
            && b.manifest_sha256 == pin
            && b.experiment == *e
            && matches!(e.kind.as_str(), "replay" | "shadow")
            && e.baseline != e.candidate
            && [
                &m.tenant,
                &m.project,
                &m.repository,
                &e.epoch,
                &e.snapshot,
                &e.baseline,
                &e.candidate
            ]
            .into_iter()
            .all(|s| id(s)),
        "invalid or mismatched cohort"
    );
    let mut inputs = BTreeMap::new();
    let mut pending = HashSet::new();
    for c in &m.cases {
        ensure!(
            id(&c.case_id)
                && c.input_sha256.len() == 64
                && c.input_sha256
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                && inputs
                    .insert(c.case_id.as_str(), c.input_sha256.as_str())
                    .is_none(),
            "duplicate or invalid frozen case"
        );
        for arm in ["baseline", "candidate"] {
            pending.insert((c.case_id.as_str(), arm));
        }
    }
    for r in &b.rows {
        ensure!(
            pending.remove(&(r.case_id.as_str(), r.arm.as_str()))
                && inputs[r.case_id.as_str()] == r.input_sha256,
            "duplicate, unexpected or changed case/arm"
        );
        let version = if r.arm == "baseline" {
            &e.baseline
        } else {
            &e.candidate
        };
        ensure!(
            &r.result.strategy_version == version
                && id(&r.result.evidence_id)
                && id(&r.result.source_record_id),
            "wrong strategy or invalid evidence reference"
        );
    }
    ensure!(
        pending.is_empty(),
        "incomplete cohort: {} missing rows",
        pending.len()
    );
    Ok(inputs)
}

fn scope_matches(m: &Manifest, v: &Value) -> bool {
    v["tenant"] == m.tenant && v["project"] == m.project && v["repository"] == m.repository
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    let bytes = read(File::open(cli.manifest)?)?;
    ensure!(
        format!("{:x}", Sha256::digest(&bytes)) == cli.expect_sha256,
        "manifest digest mismatch"
    );
    let manifest: Manifest = parse(&bytes)?;
    let batch: Batch = parse(&read(io::stdin().lock())?)?;
    let inputs = check(&manifest, &batch, &cli.expect_sha256)?;
    let config: Value = parse(&read(File::open(&cli.nox_config)?)?)?;
    ensure!(
        scope_matches(&manifest, &config),
        "NOX configuration scope mismatch"
    );

    // Leave pairing, source uniqueness, execution IDs and measurement math to NOX.
    // A private unlinked file avoids pipe backpressure on large batches.
    #[derive(Serialize)]
    struct Measurements<'a> {
        #[serde(flatten)]
        experiment: &'a Experiment,
        rows: &'a [Row],
    }
    let mut input = tempfile::tempfile()?;
    {
        let mut writer = io::BufWriter::new(&mut input);
        serde_json::to_writer(
            &mut writer,
            &Measurements {
                experiment: &batch.experiment,
                rows: &batch.rows,
            },
        )?;
        writer.flush()?;
    }
    input.rewind()?;
    let output = Command::new(cli.nox_bin.canonicalize()?)
        .env_clear()
        .arg("--config")
        .arg(cli.nox_config.canonicalize()?)
        .arg("prepare")
        .stdin(input)
        .output()
        .context("could not start NOX prepare")?;
    ensure!(
        output.status.success(),
        "NOX prepare rejected configuration or measurements"
    );
    let panel: Value = parse(&output.stdout)?;
    let p = &panel["panel"];
    let summary = &panel["measurements"];
    ensure!(
        panel["schema"] == "nox.paired/v1"
            && scope_matches(&manifest, &panel)
            && panel["epoch"] == batch.experiment.epoch
            && p["snapshot"] == batch.experiment.snapshot
            && p["kind"] == batch.experiment.kind
            && panel["inputs"] == json!(inputs)
            && summary["pairs"] == inputs.len(),
        "NOX scope or cohort mismatch"
    );
    let pairs = p["pairs"].as_array().context("missing pairs")?;
    let mut actual = BTreeMap::new();
    for pair in pairs {
        let case = pair["case_id"].as_str().context("missing case")?;
        ensure!(
            actual.insert(case, pair).is_none() && pair["snapshot_id"] == batch.experiment.snapshot,
            "duplicate or detached pair"
        );
    }
    ensure!(actual.len() == inputs.len(), "wrong pair count");
    for r in &batch.rows {
        ensure!(
            actual
                .get(r.case_id.as_str())
                .is_some_and(|pair| pair[&r.arm] == json!(r.result)),
            "NOX changed an observation"
        );
    }
    eprintln!(
        "{}",
        json!({"manifest_sha256":cli.expect_sha256,"panel_bytes_sha256":format!("{:x}", Sha256::digest(&output.stdout)),
        "pairs":inputs.len(),"kind":batch.experiment.kind,"status":"unsigned"})
    );
    io::stdout().lock().write_all(&output.stdout)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> (Manifest, Batch) {
        let exp = json!({"epoch":"trial","snapshot":"s1","kind":"replay","baseline":"v1","candidate":"v2"});
        let mut cases = vec![];
        let mut rows = vec![];
        for case in ["first", "second"] {
            let hash = format!("{:x}", Sha256::digest(case));
            cases.push(json!({"case_id":case,"input_sha256":hash}));
            for arm in ["candidate", "baseline"] {
                rows.push(json!({"case_id":case,"input_sha256":hash,"arm":arm,
                    "result":{"strategy_version":exp[arm],"source_record_id":format!("{case}-{arm}"),
                    "evidence_id":format!("e-{case}-{arm}"),"accepted":false,"contract_passed":false,
                    "policy_violations":0,"cost":1,"elapsed_ms":10,"repair_attempts":1}}));
            }
        }
        let m = json!({"schema":"llm-runner.repair-cohort/v1","tenant":"example","project":"p",
            "repository":"example/p","experiment":exp,"cases":cases});
        let b = json!({"manifest_sha256":"pin","experiment":exp,"rows":rows});
        (
            serde_json::from_value(m).unwrap(),
            serde_json::from_value(b).unwrap(),
        )
    }

    #[test]
    fn missing_whole_case_is_detected_even_when_remaining_arms_match() {
        let (m, mut b) = fixture();
        b.rows.reverse();
        assert_eq!(check(&m, &b, "pin").unwrap().len(), 2);
        b.rows.truncate(2);
        assert!(check(&m, &b, "pin").is_err());
    }

    #[test]
    fn experiment_and_inputs_are_frozen() {
        let (mut m, mut b) = fixture();
        assert!(check(&m, &b, "other").is_err());
        b.rows[0].input_sha256 = "0".repeat(64);
        assert!(check(&m, &b, "pin").is_err());
        b.rows[0].input_sha256.clone_from(&m.cases[0].input_sha256);
        m.experiment.kind = "observed".into();
        b.experiment.kind = "observed".into();
        assert!(check(&m, &b, "pin").is_err());
    }
}
