pub mod auto_pipeline_cancel;
pub mod commands;
pub mod dispatch;
pub mod import_cancel;
pub mod project_copy_cancel;
pub mod shim;

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use serde_json::Value;
use tokio::sync::Mutex as AsyncMutex;

pub use commands::CommandError;
pub use shim::AppHandle;

/// Per-workspace async mutex pool so concurrent browser requests never contend
/// on SQLite write locks over shared HPC filesystems (GPFS / Lustre / NFS).
#[derive(Clone, Default)]
pub struct WorkspaceWriteLocks {
    locks: Arc<Mutex<HashMap<String, Arc<AsyncMutex<()>>>>>,
}

impl WorkspaceWriteLocks {
    pub fn lock_for(&self, workspace_key: &str) -> Arc<AsyncMutex<()>> {
        let mut guard = self.locks.lock().expect("workspace lock pool poisoned");
        guard
            .entry(workspace_key.to_string())
            .or_insert_with(|| Arc::new(AsyncMutex::new(())))
            .clone()
    }
}

pub async fn execute_rpc(
    command: &str,
    args: Value,
    app: AppHandle,
    write_locks: &WorkspaceWriteLocks,
) -> Result<Value, CommandError> {
    if dispatch::is_mutating_command(command)
        && let Some(ws_key) = dispatch::workspace_key_from_args(&args)
    {
        let mutex = write_locks.lock_for(&ws_key);
        let _guard = mutex.lock().await;
        return dispatch::dispatch_command(command, args, app).await;
    }
    dispatch::dispatch_command(command, args, app).await
}
