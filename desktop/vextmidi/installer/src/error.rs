//! Typed errors and the documented process exit codes.

use serde::{Serialize, Serializer};

/// Machine-readable error kind. Serialized as `snake_case` in `--json` output.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorCode {
    InvalidArguments,
    NotElevated,
    ElevationDenied,
    ResultFileRefused,
    PayloadInvalid,
    PayloadHashMismatch,
    InvalidVersion,
    SlotUnavailable,
    JournalPending,
    JournalInvalid,
    DowngradeRefused,
    PathContainsWhitespace,
    UnsafeInstallPath,
    SameVersionConflict,
    StateConflict,
    NotInstalled,
    ForeignEntry,
    OsUnsupported,
    Io,
    Registry,
    ProcessList,
    ProbeFailed,
    RollbackFailed,
    FaultInjected,
    Internal,
}

impl ErrorCode {
    pub fn as_str(self) -> &'static str {
        match self {
            ErrorCode::InvalidArguments => "invalid_arguments",
            ErrorCode::NotElevated => "not_elevated",
            ErrorCode::ElevationDenied => "elevation_denied",
            ErrorCode::ResultFileRefused => "result_file_refused",
            ErrorCode::PayloadInvalid => "payload_invalid",
            ErrorCode::PayloadHashMismatch => "payload_hash_mismatch",
            ErrorCode::InvalidVersion => "invalid_version",
            ErrorCode::SlotUnavailable => "slot_unavailable",
            ErrorCode::JournalPending => "journal_pending",
            ErrorCode::JournalInvalid => "journal_invalid",
            ErrorCode::DowngradeRefused => "downgrade_refused",
            ErrorCode::PathContainsWhitespace => "path_contains_whitespace",
            ErrorCode::UnsafeInstallPath => "unsafe_install_path",
            ErrorCode::SameVersionConflict => "same_version_conflict",
            ErrorCode::StateConflict => "state_conflict",
            ErrorCode::NotInstalled => "not_installed",
            ErrorCode::ForeignEntry => "foreign_entry",
            ErrorCode::OsUnsupported => "os_unsupported",
            ErrorCode::Io => "io",
            ErrorCode::Registry => "registry",
            ErrorCode::ProcessList => "process_list",
            ErrorCode::ProbeFailed => "probe_failed",
            ErrorCode::RollbackFailed => "rollback_failed",
            ErrorCode::FaultInjected => "fault_injected",
            ErrorCode::Internal => "internal",
        }
    }

    /// Process exit code. Documented in `cli` and in `--help`.
    ///
    /// 0 success; 1 runtime failure; 2 usage; 3 elevation required;
    /// 4 payload invalid; 5 no free WinMM slot; 6 journal present (run repair);
    /// 7 downgrade refused; 8 unsafe install path (whitespace or quote in a
    /// registered path, a relative path, or a root not on a local fixed drive).
    pub fn exit_code(self) -> i32 {
        match self {
            ErrorCode::InvalidArguments => 2,
            ErrorCode::NotElevated | ErrorCode::ElevationDenied => 3,
            ErrorCode::PayloadInvalid
            | ErrorCode::PayloadHashMismatch
            | ErrorCode::InvalidVersion => 4,
            ErrorCode::SlotUnavailable => 5,
            ErrorCode::JournalPending | ErrorCode::JournalInvalid => 6,
            ErrorCode::DowngradeRefused => 7,
            ErrorCode::PathContainsWhitespace | ErrorCode::UnsafeInstallPath => 8,
            _ => 1,
        }
    }
}

impl Serialize for ErrorCode {
    fn serialize<S: Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

/// A failure with a stable code, a human message and optional diagnostic detail.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Error {
    pub code: ErrorCode,
    pub message: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub detail: Option<String>,
}

impl Error {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Error {
            code,
            message: message.into(),
            detail: None,
        }
    }

    pub fn with_detail(mut self, detail: impl Into<String>) -> Self {
        self.detail = Some(detail.into());
        self
    }

    pub fn io(action: &str, path: &std::path::Path, err: &std::io::Error) -> Self {
        Error::new(ErrorCode::Io, format!("{action} failed for {}", path.display()))
            .with_detail(err.to_string())
    }

    pub fn fault(step: u32) -> Self {
        Error::new(
            ErrorCode::FaultInjected,
            format!("injected fault at install step {step}"),
        )
    }

    pub fn exit_code(&self) -> i32 {
        self.code.exit_code()
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} ({})", self.message, self.code.as_str())?;
        if let Some(detail) = &self.detail {
            write!(f, ": {detail}")?;
        }
        Ok(())
    }
}

impl std::error::Error for Error {}

pub type Result<T> = std::result::Result<T, Error>;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exit_codes_are_stable() {
        assert_eq!(ErrorCode::InvalidArguments.exit_code(), 2);
        assert_eq!(ErrorCode::NotElevated.exit_code(), 3);
        assert_eq!(ErrorCode::PayloadInvalid.exit_code(), 4);
        assert_eq!(ErrorCode::SlotUnavailable.exit_code(), 5);
        assert_eq!(ErrorCode::JournalPending.exit_code(), 6);
        assert_eq!(ErrorCode::DowngradeRefused.exit_code(), 7);
        assert_eq!(ErrorCode::PathContainsWhitespace.exit_code(), 8);
        assert_eq!(ErrorCode::UnsafeInstallPath.exit_code(), 8);
        assert_eq!(ErrorCode::Io.exit_code(), 1);
    }

    #[test]
    fn error_json_omits_empty_detail() {
        let json = serde_json::to_string(&Error::new(ErrorCode::Io, "x")).unwrap();
        assert_eq!(json, r#"{"code":"io","message":"x"}"#);
    }
}
