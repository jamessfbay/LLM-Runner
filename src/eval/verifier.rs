//! Only the operator can select a local image. Task scripts never run on the host.
use super::{identifier, rules::Rules, sandbox::Pool, task::read};
use crate::{backend, sha};
use anyhow::{ensure, Context, Result};
use jsonschema::Validator;
use serde_json::Value;
use std::{collections::BTreeMap, fs, path::Path, process::Command, time::Duration};

pub type Rewards = BTreeMap<String, f64>;

enum Grader {
    Rules(Rules),
    Checks(BTreeMap<String, Validator>),
    Docker { image: String, script: Vec<u8> },
}

pub struct Verifier {
    schema: Validator,
    grader: Grader,
    pub digest: String,
}

// Resolve the tag before spending model tokens. All workers use the same image.
pub fn image_id(image: &str, pooled: bool) -> Result<String> {
    ensure!(
        !image.is_empty() && !image.starts_with('-') && !image.contains(char::is_whitespace),
        "invalid verifier image"
    );
    let mut inspect = Command::new("docker");
    let format = if pooled {
        "{{.Id}}{{if .Config.Volumes}} volumes{{end}}"
    } else {
        "{{.Id}}"
    };
    inspect.args(["image", "inspect", "--format", format, image]);
    let raw = backend::execute(&mut inspect, &[], Duration::from_secs(10))
        .context("Docker unavailable or verifier image missing locally")?;
    let id = std::str::from_utf8(&raw)?.trim();
    ensure!(
        !id.ends_with(" volumes"),
        "pooled image must not declare writable volumes"
    );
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
        let rules = tests.join("rules.json");
        ensure!(
            usize::from(checks.try_exists()?)
                + usize::from(script.try_exists()?)
                + usize::from(rules.try_exists()?)
                == 1,
            "provide exactly one of checks.json, rules.json or test.sh"
        );
        let (grader, digest) = if rules.try_exists()? {
            let bytes = read(&rules)?;
            (
                Grader::Rules(Rules::compile(&bytes)?),
                sha([b"rules-v1:".as_slice(), &bytes].concat()),
            )
        } else if checks.try_exists()? {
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

    pub fn grade(&self, output: &Value, encoded: &[u8], pool: &Pool) -> Result<(bool, Rewards)> {
        // Invalid model output is a valid zero. Never give malformed output to a script.
        if !self.schema.is_valid(output) {
            return Ok((false, Rewards::new()));
        }
        let rewards = match &self.grader {
            Grader::Checks(checks) => checks
                .iter()
                .map(|(k, v)| (k.clone(), f64::from(v.is_valid(output))))
                .collect(),
            Grader::Rules(rules) => rules.grade(output),
            Grader::Docker { image, script } => pool.grade(image, script, encoded)?,
        };
        Ok((true, rewards))
    }
}

pub(super) fn parse_rewards(raw: &[u8]) -> Result<Rewards> {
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
