//! Explicit, typed comparisons for small, predictable checks on structured output.
use super::{identifier, verifier::Rewards};
use anyhow::{ensure, Result};
use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Rule {
    Equals { pointer: String, value: Value },
    Contains { pointer: String, value: String },
    Prefix { pointer: String, value: String },
    Range { pointer: String, min: f64, max: f64 },
    Exists { pointer: String },
}

pub struct Rules(BTreeMap<String, Rule>);

impl Rules {
    pub fn compile(bytes: &[u8]) -> Result<Self> {
        let rules: BTreeMap<String, Rule> = serde_json::from_slice(bytes)?;
        ensure!(!rules.is_empty(), "no rules");
        for (name, rule) in &rules {
            identifier(name)?;
            let pointer = match rule {
                Rule::Range { pointer, min, max } => {
                    ensure!(min <= max, "inverted range");
                    pointer
                }
                Rule::Contains { pointer, .. }
                | Rule::Prefix { pointer, .. }
                | Rule::Equals { pointer, .. }
                | Rule::Exists { pointer } => pointer,
            };
            ensure!(
                pointer.is_empty() || pointer.starts_with('/'),
                "expected a JSON Pointer"
            );
            let mut bytes = pointer.bytes();
            while let Some(ch) = bytes.next() {
                if ch == b'~' {
                    ensure!(
                        matches!(bytes.next(), Some(b'0' | b'1')),
                        "invalid JSON Pointer escape"
                    );
                }
            }
        }
        Ok(Self(rules))
    }
    pub fn grade(&self, output: &Value) -> Rewards {
        self.0
            .iter()
            .map(|(label, rule)| {
                let pass = match rule {
                    Rule::Equals { pointer, value } => output.pointer(pointer) == Some(value),
                    Rule::Contains { pointer, value } => output
                        .pointer(pointer)
                        .and_then(Value::as_str)
                        .is_some_and(|s| s.contains(value)),
                    Rule::Prefix { pointer, value } => output
                        .pointer(pointer)
                        .and_then(Value::as_str)
                        .is_some_and(|s| s.starts_with(value)),
                    Rule::Range { pointer, min, max } => output
                        .pointer(pointer)
                        .and_then(Value::as_f64)
                        .is_some_and(|v| (*min..=*max).contains(&v)),
                    Rule::Exists { pointer } => output.pointer(pointer).is_some(),
                };
                (label.clone(), f64::from(pass))
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn checks_nested_fields_without_coercion() {
        let rules = Rules::compile(
            br#"{
            "exact":{"op":"equals","pointer":"/a~1b/0","value":null},
            "missing":{"op":"equals","pointer":"/missing","value":null},
            "exists":{"op":"exists","pointer":"/a~1b"},
            "score":{"op":"range","pointer":"/n","min":0,"max":1},
            "prefix":{"op":"prefix","pointer":"/s","value":"ok"},
            "has":{"op":"contains","pointer":"/s","value":"result"}
        }"#,
        )
        .unwrap();
        let rewards = rules.grade(&serde_json::json!({"a/b":[null],"n":1,"s":"ok result"}));
        assert_eq!(rewards["missing"], 0.0);
        assert_eq!(rewards.values().sum::<f64>(), 5.0);
        assert!(Rules::compile(br#"{"bad":{"op":"exists","pointer":"/~2"}}"#).is_err());
    }
}
