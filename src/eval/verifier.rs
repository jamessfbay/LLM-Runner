//! Only the operator can select a local image. Task scripts never run on the host.
use super::{identifier, task::read};
use crate::{backend, sha};
use anyhow::{ensure, Context, Result};
use jsonschema::Validator;
use serde_json::Value;
use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::PermissionsExt,
    path::Path,
    process::{Command, Stdio},
    time::Duration,
};

pub type Rewards = BTreeMap<String, f64>;

enum Grader {
    Checks(BTreeMap<String, Validator>),
    Docker { image: String, script: Vec<u8> },
}

pub struct Verifier {
    schema: Validator,
    grader: Grader,
    pub digest: String,
}

// Resolve the tag before spending model tokens. All workers use the same image.
pub fn image_id(image: &str) -> Result<String> {
    ensure!(
        !image.is_empty() && !image.starts_with('-') && !image.contains(char::is_whitespace),
        "invalid verifier image"
    );
    let mut inspect = Command::new("docker");
    inspect.args(["image", "inspect", "--format", "{{.Id}}", image]);
    let raw = backend::execute(&mut inspect, &[], Duration::from_secs(10))
        .context("Docker unavailable or verifier image missing locally")?;
    let id = std::str::from_utf8(&raw)?.trim();
    ensure!(
        id.strip_prefix("sha256:")
            .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit())),
        "invalid local image ID"
    );
    Ok(id.to_owned())
}

impl Verifier {
    pub fn load(dir: &Path, schema: &Value, image: Option<&str>) -> Result<Self> {
        let schema = jsonschema::validator_for(schema)?;
        let tests = dir.join("tests");
        ensure!(
            fs::symlink_metadata(&tests)?.is_dir(),
            "expected tests directory"
        );
        let checks = tests.join("checks.json");
        let script = tests.join("test.sh");
        ensure!(
            checks.try_exists()? != script.try_exists()?,
            "provide either checks.json or test.sh"
        );
        let (grader, digest) = if checks.try_exists()? {
            let bytes = read(&checks)?;
            let specs: BTreeMap<String, Value> = serde_json::from_slice(&bytes)?;
            ensure!(!specs.is_empty(), "no grading checks");
            let mut compiled = BTreeMap::new();
            for (name, spec) in specs {
                identifier(&name)?;
                compiled.insert(name, jsonschema::validator_for(&spec)?);
            }
            (Grader::Checks(compiled), sha(bytes))
        } else {
            let image = image.context("test.sh requires --verifier-image")?;
            let script = read(&script)?;
            let digest = sha(serde_json::to_vec(&(image, sha(&script)))?);
            (
                Grader::Docker {
                    image: image.to_owned(),
                    script,
                },
                digest,
            )
        };
        Ok(Self {
            schema,
            grader,
            digest,
        })
    }

    pub fn grade(&self, output: &Value) -> Result<(bool, Rewards)> {
        // Invalid model output is a valid zero. Never give malformed output to a script.
        if !self.schema.is_valid(output) {
            return Ok((false, Rewards::new()));
        }
        let rewards = match &self.grader {
            Grader::Checks(checks) => checks
                .iter()
                .map(|(k, v)| (k.clone(), f64::from(v.is_valid(output))))
                .collect(),
            Grader::Docker { image, script } => docker(image, script, output)?,
        };
        Ok((true, rewards))
    }
}

fn docker(image: &str, script: &[u8], output: &Value) -> Result<Rewards> {
    let tmp = tempfile::Builder::new().prefix("llm-grader-").tempdir()?;
    let dir = tmp.path().canonicalize()?;
    let name = dir
        .file_name()
        .unwrap()
        .to_str()
        .context("invalid sandbox path")?;
    let mut cmd = Command::new("docker");
    cmd.args([
        "run",
        "--rm",
        "--name",
        name,
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--memory=256m",
        "--cpus=1",
        "--pids-limit=64",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=16m,mode=1777",
        "--tmpfs",
        "/logs/verifier:rw,nosuid,nodev,noexec,size=1m,mode=1777",
    ]);
    for (file, target, data) in [
        ("test.sh", "/tests/test.sh", script),
        (
            "output.json",
            "/app/output.json",
            &serde_json::to_vec(output)?[..],
        ),
    ] {
        let path = dir.join(file);
        fs::write(&path, data)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
        cmd.arg("--mount").arg(format!(
            "type=bind,source={},target={target},readonly",
            path.display()
        ));
    }
    cmd.args([
        "--workdir=/app",
        "--entrypoint=/bin/sh",
        image,
        "-ec",
        "timeout 30 sh /tests/test.sh >/dev/null 2>&1
         if [ -f /logs/verifier/reward.json ]; then
             cat /logs/verifier/reward.json
         else
             cat /logs/verifier/reward.txt
         fi",
    ]);
    let raw = backend::execute(&mut cmd, &[], Duration::from_secs(45)).inspect_err(|_| {
        // Killing a timed-out Docker CLI alone may leave its container running.
        let _ = Command::new("docker")
            .args(["rm", "-f", name])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    })?;
    parse_rewards(&raw)
}

fn parse_rewards(raw: &[u8]) -> Result<Rewards> {
    let value: Value = serde_json::from_slice(raw)?;
    let rewards: Rewards = if let Some(score) = value.as_f64() {
        BTreeMap::from([("reward".into(), score)])
    } else {
        serde_json::from_value(value)?
    };
    ensure!(!rewards.is_empty(), "missing rewards");
    for (key, score) in &rewards {
        identifier(key)?;
        ensure!((0.0..=1.0).contains(score), "invalid reward");
    }
    Ok(rewards)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bounds_and_labels_for_script_rewards() {
        assert_eq!(parse_rewards(b"0.25\n").unwrap()["reward"], 0.25);
        assert_eq!(
            parse_rewards(br#"{"accuracy":1,"style":0}"#).unwrap().len(),
            2
        );
        for input in [
            "",
            "{}",
            "null",
            "-1",
            "true",
            "1.1",
            r#"{"":0}"#,
            r#"{"x":-0.1}"#,
        ] {
            assert!(parse_rewards(input.as_bytes()).is_err());
        }
    }
}
