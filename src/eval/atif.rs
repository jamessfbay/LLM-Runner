use crate::{Config, Request};
use anyhow::Result;
use serde_json::{json, Value};

// Only the two visible messages are available across all Runner backends.
pub fn export(config: &Config, request: &Request, receipt: &Value) -> Result<Vec<u8>> {
    let id = &receipt["binding"];
    let step = |index: u8, source: &str, text: &str| {
        json!({
            "type":"step", "session_id":id, "trajectory_id":id,
            "step":{"step_id":index,"source":source,"content":[{"type":"text","text":text}]}
        })
    };
    let mut data = Vec::new();
    for record in [
        json!({"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"trajectories"}}),
        json!({"type":"session","session_id":id,"session":{}}),
        json!({"type":"trajectory","session_id":id,"trajectory_id":id,
          "trajectory":{"agent":{"name":config.agent,"version":config.revision,"model":{"name":config.model}},
          "status":"completed","first_step_id":1,"step_count":2}}),
        step(1, "user", &request.prompt),
        step(2, "agent", &receipt["output"].to_string()),
    ] {
        serde_json::to_writer(&mut data, &record)?;
        data.push(b'\n');
    }
    Ok(data)
}
