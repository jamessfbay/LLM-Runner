use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    os::unix::fs::PermissionsExt,
    path::Path,
    process::{Command, Output, Stdio},
};

fn fixture(root: &Path, backend: &str, script: &str) -> Value {
    let binary = root.join("fixture");
    fs::write(&binary, format!("#!/bin/sh\nset -eu\n{script}")).unwrap();
    fs::set_permissions(&binary, fs::Permissions::from_mode(0o700)).unwrap();
    let mut driver = json!({"type":backend,"binary":binary});
    if backend == "codex" {
        let file = root.join("key");
        fs::write(&file, "test-only").unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(0o600)).unwrap();
        driver["api_key_file"] = json!(file);
    }
    let cfg = json!({"scope":["example"],"agent":"test","revision":"1","model":"fixture",
        "operations":["analyze"],"timeout_seconds":1,"state":root.join("state"),"backend":driver});
    fs::write(root.join("config"), cfg.to_string()).unwrap();
    json!({"protocol":"llm-runner/v1","scope":["example"],"request_id":"test",
        "operation":"analyze","timeout_seconds":1,"prompt":"Example","output_schema":{"type":"object"}})
}

fn invoke(root: &Path, r: &Value) -> Output {
    invoke_with(root, r, &[])
}

fn invoke_with(root: &Path, r: &Value, args: &[&str]) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_llm-runner"))
        .arg("--config")
        .arg(root.join("config"))
        .args(args)
        .env("RSI_TOKEN", "must-not-pass")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(r.to_string().as_bytes())
        .unwrap();
    child.wait_with_output().unwrap()
}

#[test]
fn codex_read_only_usage_and_replay() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let mut r = fixture(
        root,
        "codex",
        r#"
test -z "${RSI_TOKEN:-}"
test "$CODEX_API_KEY" = test-only
test "$1" = --sandbox
test "$2" = read-only
while [ "$1" != "--output-last-message" ]; do shift; done
printf '{"ok":true}' > "$2"
echo '{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":2}}'
"#,
    );
    let out = invoke(root, &r);
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let receipt: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(receipt["usage_tokens"], 5);
    fs::write(root.join("fixture"), "invalid").unwrap();
    assert_eq!(invoke(root, &r).stdout, out.stdout);
    r["prompt"] = json!("different");
    assert!(!invoke(root, &r).status.success());
}

#[test]
fn stdio_checks_scope_mode_and_result() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let r = fixture(
        root,
        "stdio",
        r#"
test -z "${RSI_TOKEN:-}"
body=$(cat)
echo "$body" | grep -q '"mode":"read_only"'
key=$(echo "$body" | sed 's/.*"binding":"\([0-9a-f]*\)".*/\1/')
printf '{"protocol":"llm-runner/v1","binding":"%s","status":"returned","reply":{"output":{"ok":true}}}' "$key"
"#,
    );
    for (k, v) in [
        ("scope", json!(["other"])),
        ("operation", json!("write")),
        ("executable", json!("bad")),
        ("expected_model", json!("other")),
    ] {
        let mut bad = r.clone();
        bad[k] = v;
        assert!(!invoke(root, &bad).status.success());
    }
    assert!(invoke(root, &r).status.success());
}

#[test]
fn mismatched_reply_and_timeout_require_reconciliation() {
    for body in ["echo '{\"protocol\":\"llm-runner/v1\",\"binding\":\"other\",\"status\":\"returned\",\"reply\":{\"output\":{}}}'","sleep 5"]{
        let dir=tempfile::tempdir().unwrap();
        let root=dir.path();
        let r=fixture(root,"stdio",body);
        assert!(!invoke(root,&r).status.success());
        assert!(String::from_utf8_lossy(&invoke(root,&r).stderr).contains("reconcile"));
    }
}

#[test]
fn evidence_is_redacted_and_never_dispatches() {
    for mode in ["files", "wal"] {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let mut r = fixture(
            root,
            "stdio",
            r#"
echo invoked >> "$0.calls"
body=$(cat)
key=$(echo "$body" | sed 's/.*"binding":"\([0-9a-f]*\)".*/\1/')
printf '{"protocol":"llm-runner/v1","binding":"%s","status":"returned","reply":{"output":{"private":"SECRET"}}}' "$key"
"#,
        );
        r["prompt"] = json!("SECRET");
        r["request_id"] = json!("SECRET");
        let export = |r: &Value| invoke_with(root, r, &["--store", mode, "evidence"]);
        assert!(!export(&r).status.success());
        assert!(!root.join("state").exists());
        let receipt = invoke_with(root, &r, &["--store", mode]);
        assert!(receipt.status.success(), "{:?}", receipt.stderr);
        let original: Value = serde_json::from_slice(&receipt.stdout).unwrap();
        let report = export(&r);
        assert!(report.status.success(), "{:?}", report.stderr);
        assert!(!String::from_utf8_lossy(&report.stdout).contains("SECRET"));
        let proof: Value = serde_json::from_slice(&report.stdout).unwrap();
        assert_eq!(proof["binding"], original["binding"]);
        assert_eq!(proof["output_sha256"], original["output_sha256"]);
        assert!(proof["usage_tokens"].is_null());
        let mut changed = r.clone();
        changed["prompt"] = json!("different");
        assert!(!export(&changed).status.success());
        if mode == "files" {
            let filename = root
                .join("state")
                .join(format!("{}.json", proof["receipt_key"].as_str().unwrap()));
            let mut damaged = original;
            damaged["output"] = json!({});
            fs::write(&filename, damaged.to_string()).unwrap();
            assert!(!export(&r).status.success());
            damaged["status"] = json!("pending");
            fs::write(&filename, damaged.to_string()).unwrap();
            assert!(!export(&r).status.success());
        }
        assert_eq!(
            fs::read_to_string(root.join("fixture.calls")).unwrap(),
            "invoked\n"
        );
    }
}
