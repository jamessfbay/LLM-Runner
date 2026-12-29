use serde_json::{json, Value};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    process::{Command, Output},
};
use tempfile::TempDir;

struct Fixture {
    root: TempDir,
    task: PathBuf,
    config: PathBuf,
    calls: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        let root = tempfile::tempdir().unwrap();
        let task = root.path().join("suite/a");
        fs::create_dir_all(task.join("tests")).unwrap();
        for file in [
            "instruction.md",
            "task.toml",
            "schema.json",
            "tests/checks.json",
        ] {
            fs::copy(format!("bench/quality/mock/echo/{file}"), task.join(file)).unwrap();
        }
        let binary = root.path().join("gateway");
        let calls = root.path().join("calls");
        fs::write(&binary,format!(r#"#!/bin/sh
set -eu
key=$(sed 's/.*"binding":"\([0-9a-f]*\)".*/\1/')
echo "$key" >> '{}'
printf '{{"protocol":"llm-runner/v1","binding":"%s","status":"returned","reply":{{"output":{{"text":"mock: Review this plan.\\n"}},"usage_tokens":7}}}}' "$key"
"#,calls.display())).unwrap();
        fs::set_permissions(&binary, fs::Permissions::from_mode(0o700)).unwrap();
        let config = root.path().join("config.json");
        fs::write(&config,json!({"scope":["local"],"agent":"test","revision":"1","model":"mock",
            "operations":["propose"],"timeout_seconds":5,"state":root.path().join("state"),"verify_schema":true,
            "backend":{"type":"stdio","binary":binary}}).to_string()).unwrap();
        Self {
            root,
            task,
            config,
            calls,
        }
    }

    fn invoke(&self, store: &str, action: &str, args: &[&str]) -> Output {
        Command::new(env!("CARGO_BIN_EXE_llm-runner"))
            .arg("--config")
            .arg(&self.config)
            .args([
                "--max-in-flight",
                "2",
                "--store",
                store,
                action,
                "--dataset",
            ])
            .arg(self.task.parent().unwrap())
            .args(["--job", "quality"])
            .args(args)
            .output()
            .unwrap()
    }

    fn report(&self, store: &str, action: &str, args: &[&str], pass: bool) -> Value {
        let out = self.invoke(store, action, args);
        assert_eq!(out.status.success(), pass, "{out:?}");
        let report: Value =
            serde_json::from_slice(&out.stdout).unwrap_or_else(|e| panic!("{e}: {out:?}"));
        assert_eq!(report["passed"], pass);
        report
    }
}

#[test]
fn independent_attempts_replay_and_offline_grading() {
    for store in ["files", "wal"] {
        let f = Fixture::new();
        let args = ["--attempts", "3", "--atif"];
        let original = f.report(store, "eval", &args, true);
        assert_eq!(original["total"], 3);
        assert_eq!(original["known_fresh_tokens"], 21);
        assert_eq!(original["replayed"], 0);
        let calls = fs::read_to_string(&f.calls).unwrap();
        assert_eq!(
            calls
                .lines()
                .collect::<std::collections::HashSet<_>>()
                .len(),
            3
        );
        let dir = f.root.path().join("state/jobs/quality");
        let trace = fs::read_to_string(dir.join("a.2.atif.jsonl")).unwrap();
        let records = trace
            .lines()
            .map(|l| serde_json::from_str::<Value>(l).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(records.len(), 5);
        assert_eq!(records[0]["meta"]["schema_version"], "ATIF-v2.0");
        assert_eq!(records[4]["step"]["source"], "agent");
        let saved = fs::read(dir.join("result.json")).unwrap();
        let damaged = dir.join("a.1.atif.jsonl");
        let original_trace = fs::read(&damaged).unwrap();
        fs::write(&damaged, vec![0u8; original_trace.len()]).unwrap();
        let resumed = f.report(store, "eval", &args, true);
        assert_eq!(resumed["atif_reused"], 2);
        assert_eq!(fs::read(&damaged).unwrap(), original_trace);
        assert_eq!(resumed["replayed"], 3);
        assert_eq!(resumed["known_fresh_tokens"], 0);
        assert!(resumed["fresh_p50_ms"].is_null());
        assert!(dir.join("replay.json").is_file());
        fs::write(
            f.task.join("tests/checks.json"),
            r#"{"one":true,"two":false}"#,
        )
        .unwrap();
        assert!(!f.invoke(store, "eval", &args).status.success());
        let changed = f.report(store, "regrade", &args, false);
        assert_eq!(changed["atif_reused"], 3);
        assert_eq!(changed["mean_reward"], 0.5);
        assert_eq!(changed["invalid"], 0);
        assert_eq!(fs::read(dir.join("result.json")).unwrap(), saved);
        assert!(dir.join("regrade.json").is_file());
        f.report(
            store,
            "regrade",
            &["--attempts", "3", "--min-score", "0.5"],
            true,
        );
        fs::write(f.task.join("instruction.md"), "changed").unwrap();
        assert!(!f.invoke(store, "regrade", &args).status.success());
        assert!(!f.invoke(store, "eval", &args).status.success());
        assert_eq!(fs::read_to_string(&f.calls).unwrap(), calls);
    }
}

#[test]
fn invalid_output_is_a_valid_zero_and_preflight_is_atomic() {
    let f = Fixture::new();
    let other = f.task.parent().unwrap().join("b");
    fs::create_dir(&other).unwrap();
    assert!(!f.invoke("files", "eval", &[]).status.success());
    assert!(!f.calls.exists());
    fs::remove_dir(other).unwrap();
    fs::write(
        f.task.join("schema.json"),
        r#"{"type":"object","required":["absent"]}"#,
    )
    .unwrap();
    let result = f.report("files", "eval", &[], false);
    assert_eq!(result["valid"], 1);
    assert_eq!(result["mean_reward"], 0.0);
    assert_eq!(result["trials"][0]["schema_valid"], false);
}

#[test]
fn regrade_does_not_dispatch_missing_or_corrupt_receipts() {
    let f = Fixture::new();
    f.report("files", "eval", &[], true);
    let path = fs::read_dir(f.root.path().join("state"))
        .unwrap()
        .map(|e| e.unwrap().path())
        .find(|p| p.extension().is_some_and(|v| v == "json"))
        .unwrap();
    let mut receipt: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    receipt["output"]["text"] = json!("edited");
    fs::write(&path, receipt.to_string()).unwrap();
    let corrupt = f.report("files", "regrade", &[], false);
    assert_eq!(corrupt["trials"][0]["error"], "invalid_receipt");
    fs::remove_file(&path).unwrap();
    let missing = f.report("files", "regrade", &["--min-score", "0"], false);
    assert_eq!(missing["invalid"], 1);
    assert!(missing["mean_reward"].is_null());
    assert!(!path.exists());
    assert_eq!(fs::read_to_string(f.calls).unwrap().lines().count(), 1);
}

#[test]
fn unconfirmed_attempts_stay_pending() {
    let f = Fixture::new();
    fs::write(f.root.path().join("gateway"), "#!/bin/sh\nexit 1\n").unwrap();
    let result = f.report("wal", "eval", &[], false);
    assert_eq!(result["trials"][0]["error"], "unconfirmed");
    for action in ["eval", "regrade"] {
        let repeat = f.report("wal", action, &[], false);
        assert_eq!(repeat["trials"][0]["error"], "pending");
        assert_eq!(repeat["invalid"], 1);
    }
}

fn docker_task() -> Fixture {
    let f = Fixture::new();
    fs::remove_file(f.task.join("tests/checks.json")).unwrap();
    fs::copy(
        "bench/quality/docker/echo/tests/test.sh",
        f.task.join("tests/test.sh"),
    )
    .unwrap();
    f
}

#[test]
fn scripts_require_an_explicit_image_before_inference() {
    let f = docker_task();
    assert!(!f.invoke("files", "eval", &[]).status.success());
    assert!(!f.calls.exists());
}

#[test]
#[ignore = "requires Docker and a cached debian:bookworm-slim"]
fn isolated_script_verifier() {
    let f = docker_task();
    let args = ["--verifier-image", "debian:bookworm-slim"];
    let report = f.report("files", "eval", &args, true);
    assert_eq!(report["trials"][0]["rewards"]["reward"], 1.0);
    let script = f.task.join("tests/test.sh");
    fs::write(
        &script,
        "echo '{\"a\":1,\"b\":0}' > /logs/verifier/reward.json",
    )
    .unwrap();
    let result = f.report("files", "regrade", &args, false);
    assert_eq!(result["mean_reward"], 0.5);
    fs::write(script, "echo 2 > /logs/verifier/reward.txt").unwrap();
    let result = f.report("files", "regrade", &args, false);
    assert_eq!(result["trials"][0]["error"], "verifier_error");
    assert_eq!(fs::read_to_string(f.calls).unwrap().lines().count(), 1);
}
