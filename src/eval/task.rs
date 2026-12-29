use super::{identifier, verifier::Verifier};
use crate::{bounded, validate, Config, Request, LIMIT, VERSION};
use anyhow::{ensure, Context, Result};
use serde::Deserialize;
use serde_json::Value;
use std::{
    fs::{self, File},
    path::Path,
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Spec {
    operation: String,
    timeout_seconds: u64,
}

pub struct Task {
    pub name: String,
    spec: Spec,
    prompt: String,
    schema: Value,
    pub verifier: Verifier,
}

pub fn read(path: &Path) -> Result<Vec<u8>> {
    ensure!(
        fs::symlink_metadata(path)?.is_file(),
        "expected regular task file"
    );
    bounded(File::open(path)?).with_context(|| path.display().to_string())
}

impl Task {
    pub fn request(&self, c: &Config, job: &str, attempt: u16) -> Request {
        Request {
            protocol: VERSION.into(),
            scope: c.scope.clone(),
            request_id: format!("eval:{job}:{}:{attempt}", self.name),
            operation: self.spec.operation.clone(),
            prompt: self.prompt.clone(),
            timeout_seconds: self.spec.timeout_seconds,
            output_schema: self.schema.clone(),
            expected_model: Some(c.model.clone()),
        }
    }

    fn load(dir: &Path, image: Option<&str>) -> Result<Self> {
        let name = dir
            .file_name()
            .and_then(|s| s.to_str())
            .context("invalid task name")?;
        identifier(name)?;
        let spec = toml::from_str(std::str::from_utf8(&read(&dir.join("task.toml"))?)?)?;
        let prompt = String::from_utf8(read(&dir.join("instruction.md"))?)?;
        let schema = serde_json::from_slice(&read(&dir.join("schema.json"))?)?;
        let verifier = Verifier::load(dir, &schema, image)?;
        Ok(Self {
            name: name.to_owned(),
            spec,
            prompt,
            schema,
            verifier,
        })
    }
}

pub fn dataset(
    root: &Path,
    c: &Config,
    job: &str,
    attempts: u16,
    image: Option<&str>,
) -> Result<Vec<Task>> {
    let mut tasks = vec![];
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        if entry.file_name().as_encoded_bytes().starts_with(b".") {
            continue;
        }
        ensure!(
            !entry.file_type()?.is_symlink(),
            "dataset symlinks unsupported"
        );
        if !entry.file_type()?.is_dir() {
            continue;
        }
        let dir = entry.path();
        let task = Task::load(&dir, image).with_context(|| dir.display().to_string())?;
        let request = task.request(c, job, attempts);
        validate(c, &request).with_context(|| task.name.clone())?;
        ensure!(
            serde_json::to_vec(&request)?.len() <= LIMIT as usize,
            "task request too large"
        );
        tasks.push(task);
        ensure!(
            tasks.len() * attempts as usize <= 10_000,
            "job exceeds 10000 trials"
        );
    }
    ensure!(!tasks.is_empty(), "empty dataset");
    tasks.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(tasks)
}
