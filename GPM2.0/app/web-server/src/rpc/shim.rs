use serde::Serialize;
use serde_json::Value;
use tokio::sync::broadcast;

#[derive(Clone)]
pub struct AppHandle {
    tx: broadcast::Sender<(String, Value)>,
}

impl AppHandle {
    pub fn new(tx: broadcast::Sender<(String, Value)>) -> Self {
        Self { tx }
    }

    pub fn emit<T: Serialize>(&self, event: &str, payload: T) -> Result<(), String> {
        let value = serde_json::to_value(payload).map_err(|e| e.to_string())?;
        let _ = self.tx.send((event.to_string(), value));
        Ok(())
    }
}
