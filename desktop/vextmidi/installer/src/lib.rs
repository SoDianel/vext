//! VEXT virtual MIDI: elevated installer / uninstaller / repair helper.
//!
//! This crate implements F1-F9 of `docs/VIRTUAL_MIDI_DESIGN.md` for the fixed
//! WinMM port `VEXT`. All machine interaction goes through the traits in
//! [`traits`]; tests use [`fake`] and never touch HKLM or the ProgramData folder.
//!
//! JSON output contract (`--json`, one object on stdout). The full schema is
//! documented in [`report`]:
//! ```json
//! {
//!   "ok": true,
//!   "state": "installed_ok",
//!   "actions": ["..."],
//!   "warnings": ["..."],
//!   "restart_apps_required": true,
//!   "pending_cleanup": false,
//!   "processes": [{"pid": 1234, "name": "FL64.exe"}],
//!   "error": {"code": "io", "message": "...", "detail": "..."}
//! }
//! ```
//! `state` is one of `not_installed`, `installed_ok`, `broken_missing_file`,
//! `unregistered`, `tampered`, `slot_conflict`, `journal_pending`. `error` is
//! omitted when `ok` is true.
//!
//! Exit codes: `0` success, `1` runtime failure, `2` usage error, `3` elevation
//! required, `4` invalid payload, `5` no free WinMM slot, `6` pending journal
//! (run `repair`), `7` downgrade refused.

#![deny(unsafe_op_in_unsafe_fn)]

pub mod cli;
pub mod elevate;
pub mod error;
pub mod fake;
pub mod install;
pub mod journal;
pub mod layout;
pub mod manifest;
pub mod repair;
pub mod report;
pub mod slots;
pub mod status;
#[cfg(test)]
pub mod testutil;
pub mod traits;
pub mod uninstall;
#[cfg(windows)]
pub mod real;

pub use error::{Error, ErrorCode, Result};
pub use layout::Layout;
pub use manifest::{Arch, Manifest, Payload};
pub use traits::{Clock, Context, Files, ProcessInfo, ProcessList, RegKey, RegView, Registry};
