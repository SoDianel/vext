//! The result object every command produces, rendered either as human text or
//! as one JSON object (`--json`).
//!
//! JSON schema (stable; `ok`, `state`, `actions`, `warnings`,
//! `restart_apps_required`, `pending_cleanup`, `processes` are always present):
//! ```json
//! {
//!   "ok": true,
//!   "state": "installed_ok",
//!   "detail": "VEXT MIDI 1.0.0 is installed and registered in both views",
//!   "actions": ["created C:\\...\\1.0.0", "..."],
//!   "warnings": ["foreign_entry: ..."],
//!   "restart_apps_required": false,
//!   "pending_cleanup": false,
//!   "processes": [{"pid": 1234, "name": "FL64.exe"}],
//!   "error": {"code": "io", "message": "...", "detail": "..."}
//! }
//! ```
//! * `ok` is true when the command succeeded. For `status` it is true whenever
//!   the state could be read; the health of the installation is in `state`.
//! * `state` is one of `not_installed`, `installed_ok`, `broken_missing_file`,
//!   `unregistered`, `tampered`, `slot_conflict`, `journal_pending`.
//! * `detail` is optional (human summary of `state`).
//! * `error` is present only when `ok` is false: `code` is a stable snake_case
//!   identifier (see `error::ErrorCode::as_str`), `detail` is optional.
//! * `processes` lists processes that have a VEXT driver file loaded
//!   (Restart Manager), which keep the old driver until they restart.
//! * `pending_cleanup` is true when some files could only be deleted at the
//!   next reboot because a process still had them loaded.
//! * Warnings that concern a specific registry slot start with a stable code,
//!   for example `foreign_entry: ...`.

use serde::Serialize;

use crate::error::Error;
use crate::status::State;
use crate::traits::ProcessInfo;

#[derive(Debug, Clone, Serialize)]
pub struct Report {
    pub ok: bool,
    pub state: State,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub detail: Option<String>,
    pub actions: Vec<String>,
    pub warnings: Vec<String>,
    pub restart_apps_required: bool,
    pub pending_cleanup: bool,
    pub processes: Vec<ProcessInfo>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<Error>,
}

impl Report {
    pub fn new(state: State) -> Self {
        Report {
            ok: true,
            state,
            detail: None,
            actions: Vec::new(),
            warnings: Vec::new(),
            restart_apps_required: false,
            pending_cleanup: false,
            processes: Vec::new(),
            error: None,
        }
    }

    pub fn action(&mut self, text: impl Into<String>) {
        self.actions.push(text.into());
    }

    pub fn warn(&mut self, text: impl Into<String>) {
        self.warnings.push(text.into());
    }

    /// Adds processes, keeping one entry per pid.
    pub fn add_processes(&mut self, processes: &[ProcessInfo]) {
        for process in processes {
            if !self.processes.iter().any(|p| p.pid == process.pid) {
                self.processes.push(process.clone());
            }
        }
        self.processes.sort_by_key(|p| p.pid);
    }

    /// Appends another report's actions, warnings and flags (used when a
    /// repair runs an uninstall followed by an install).
    pub fn absorb(&mut self, other: Report) {
        self.actions.extend(other.actions);
        self.warnings.extend(other.warnings);
        self.restart_apps_required |= other.restart_apps_required;
        self.pending_cleanup |= other.pending_cleanup;
        self.add_processes(&other.processes);
        self.ok = other.ok;
        self.state = other.state;
        self.error = other.error;
        if other.detail.is_some() {
            self.detail = other.detail;
        }
    }

    pub fn failed(mut self, error: Error) -> Self {
        self.ok = false;
        self.error = Some(error);
        self
    }

    pub fn exit_code(&self) -> i32 {
        match &self.error {
            Some(error) => error.exit_code(),
            None => 0,
        }
    }

    pub fn to_json(&self) -> String {
        serde_json::to_string(self).expect("report serialization cannot fail")
    }

    /// Human-readable text. Errors go to stderr by the caller; this returns the
    /// full text so tests can check it.
    pub fn to_human(&self) -> String {
        let mut out = String::new();
        let status = if self.ok { "OK" } else { "FAILED" };
        out.push_str(&format!("{status}: state = {}\n", self.state.as_str()));
        if let Some(detail) = &self.detail {
            out.push_str(&format!("  {detail}\n"));
        }
        for action in &self.actions {
            out.push_str(&format!("  - {action}\n"));
        }
        for warning in &self.warnings {
            out.push_str(&format!("  ! {warning}\n"));
        }
        for process in &self.processes {
            out.push_str(&format!(
                "  process {} (pid {}) has a VEXT driver loaded\n",
                process.name, process.pid
            ));
        }
        if self.restart_apps_required {
            out.push_str(
                "  Restart apps that use MIDI (for example FL Studio) so they see the change.\n",
            );
        }
        if self.pending_cleanup {
            out.push_str(
                "  Some files will be removed at the next reboot (a running app still has them).\n",
            );
        }
        if let Some(error) = &self.error {
            out.push_str(&format!("  error: {error}\n"));
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::ErrorCode;

    #[test]
    fn json_has_the_documented_keys_and_omits_empty_error() {
        let report = Report::new(State::NotInstalled);
        let json: serde_json::Value = serde_json::from_str(&report.to_json()).unwrap();
        for key in [
            "ok",
            "state",
            "actions",
            "warnings",
            "restart_apps_required",
            "pending_cleanup",
            "processes",
        ] {
            assert!(json.get(key).is_some(), "missing {key}");
        }
        assert_eq!(json["state"], "not_installed");
        assert!(json.get("error").is_none());
    }

    #[test]
    fn failed_report_carries_error_and_exit_code() {
        let report = Report::new(State::InstalledOk)
            .failed(Error::new(ErrorCode::DowngradeRefused, "no"));
        assert!(!report.ok);
        assert_eq!(report.exit_code(), 7);
        let json: serde_json::Value = serde_json::from_str(&report.to_json()).unwrap();
        assert_eq!(json["error"]["code"], "downgrade_refused");
    }
}
