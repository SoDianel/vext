//! Side-effecting operations behind traits so every branch is unit-testable.
//!
//! Production implementations live in [`crate::real`] and always use explicit
//! `KEY_WOW64_64KEY` / `KEY_WOW64_32KEY` registry views. `fake` contains
//! in-memory implementations with fault injection for the tests.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::error::{Error, Result};

/// Registry view, mapped to `KEY_WOW64_64KEY` / `KEY_WOW64_32KEY` by the real
/// implementation. WinMM reads `Drivers32` from both views independently.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RegView {
    /// 64-bit view (`KEY_WOW64_64KEY`).
    Native64,
    /// 32-bit / WOW6432Node view (`KEY_WOW64_32KEY`).
    Wow32,
}

impl RegView {
    pub fn label(self) -> &'static str {
        match self {
            RegView::Native64 => "64-bit",
            RegView::Wow32 => "32-bit",
        }
    }
}

/// Logical registry keys owned or consulted by the installer.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RegKey {
    /// `SOFTWARE\Microsoft\Windows NT\CurrentVersion\Drivers32`.
    Drivers32,
    /// `SOFTWARE\VEXT\MIDI` (state manifest values).
    AppState,
    /// `SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\VEXT MIDI`.
    UninstallEntry,
}

impl RegKey {
    pub fn label(self) -> &'static str {
        match self {
            RegKey::Drivers32 => "Drivers32",
            RegKey::AppState => r"SOFTWARE\VEXT\MIDI",
            RegKey::UninstallEntry => r"Uninstall\VEXT MIDI",
        }
    }
}

pub trait Registry {
    /// `Ok(None)` when the key or value does not exist.
    fn read(&self, key: RegKey, view: RegView, name: &str) -> Result<Option<String>>;
    fn write(&self, key: RegKey, view: RegView, name: &str, value: &str) -> Result<()>;
    /// Deleting a value that does not exist is success (idempotent).
    fn delete(&self, key: RegKey, view: RegView, name: &str) -> Result<()>;
    fn key_exists(&self, key: RegKey, view: RegView) -> Result<bool>;
    /// All string values of a key; empty when the key is absent.
    fn list_values(&self, key: RegKey, view: RegView) -> Result<BTreeMap<String, String>>;
    /// Deleting a key that does not exist is success (idempotent).
    fn delete_tree(&self, key: RegKey, view: RegView) -> Result<()>;
}

pub trait Files {
    fn file_exists(&self, path: &Path) -> bool;
    fn dir_exists(&self, path: &Path) -> bool;
    fn read_file(&self, path: &Path) -> Result<Vec<u8>>;
    fn write_file(&self, path: &Path, bytes: &[u8]) -> Result<()>;
    fn create_dir_all(&self, path: &Path) -> Result<()>;
    fn remove_file(&self, path: &Path) -> Result<()>;
    /// Removes an empty directory. Delegates to `remove_dir`, not recursive.
    fn remove_dir(&self, path: &Path) -> Result<()>;
    /// Immediate child file and directory names, sorted.
    fn list_dir(&self, path: &Path) -> Result<Vec<String>>;
    fn move_file(&self, from: &Path, to: &Path) -> Result<()>;
    /// Applies the F3 ACL: administrators+SYSTEM full control, Users read+execute.
    fn set_acl(&self, path: &Path) -> Result<()>;
    fn verify_acl(&self, path: &Path) -> Result<bool>;
    /// `MoveFileExW(..., MOVEFILE_DELAY_UNTIL_REBOOT)`.
    fn schedule_delete_on_reboot(&self, path: &Path) -> Result<()>;
    /// Creates a new empty file. Fails when anything already exists at `path`
    /// (including a link). Used by the parent for the elevated child's result file.
    fn create_exclusive(&self, path: &Path) -> Result<()>;
    /// True only for an existing regular file that is not a directory and not a
    /// reparse point (symlink, junction). Never follows the final component.
    fn is_plain_file(&self, path: &Path) -> bool;
    /// The fully resolved path, with every link in every component followed.
    fn resolve(&self, path: &Path) -> Result<PathBuf>;
    /// Overwrites an existing plain file in place. Never creates a file and never
    /// follows a link at the final component (the file is opened as a reparse
    /// point and checked before it is truncated).
    fn write_existing_plain(&self, path: &Path, bytes: &[u8]) -> Result<()>;
    /// String SID of the user of the current process token.
    fn current_user_sid(&self) -> Result<String>;
    /// String SID of the owner of `path` (the link itself is not followed).
    fn owner_sid(&self, path: &Path) -> Result<String>;
    /// Makes `sid` the owner and gives only `sid` access (protected DACL).
    fn restrict_to_owner(&self, path: &Path, sid: &str) -> Result<()>;
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProcessInfo {
    pub pid: u32,
    pub name: String,
}

pub trait ProcessList {
    /// Processes that currently have one of `paths` loaded (Restart Manager).
    fn processes_using(&self, paths: &[PathBuf]) -> Result<Vec<ProcessInfo>>;
}

pub trait Clock {
    fn now_unix(&self) -> u64;
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Ports {
    pub outputs: Vec<String>,
    pub inputs: Vec<String>,
}

impl Ports {
    pub fn contains(&self, name: &str) -> bool {
        self.outputs.iter().any(|p| p == name) || self.inputs.iter().any(|p| p == name)
    }
}

pub trait PortProbe {
    /// Read-only WinMM enumeration, normally in a short-lived child process.
    fn probe(&self) -> Result<Ports>;
}

/// Everything an operation may touch, plus machine facts that would otherwise
/// make branches untestable.
pub struct Context<'a> {
    pub registry: &'a dyn Registry,
    pub files: &'a dyn Files,
    pub processes: &'a dyn ProcessList,
    pub clock: &'a dyn Clock,
    pub probe: &'a dyn PortProbe,
    pub elevated: bool,
    /// Windows build number; `0` means "unknown, do not enforce".
    pub os_build: u32,
    /// The running helper, copied into the install directory (F2).
    pub current_exe: PathBuf,
}

impl Context<'_> {
    pub fn require_elevation(&self, dry_run: bool) -> Result<()> {
        if !dry_run && !self.elevated {
            return Err(Error::new(
                crate::error::ErrorCode::NotElevated,
                "this command changes the machine and requires an elevated process; \
                 run vextmidi-setup.exe from an administrator prompt",
            ));
        }
        Ok(())
    }

    pub fn require_supported_windows(&self) -> Result<()> {
        // ASSUMPTION: Windows 10 (build 10240) is the minimum supported client;
        // the design targets Windows 10 and 11 only. `os_build == 0` means the
        // caller could not determine the build and is accepted.
        if self.os_build != 0 && self.os_build < 10_240 {
            return Err(Error::new(
                crate::error::ErrorCode::OsUnsupported,
                format!(
                    "Windows build {} is not supported; Windows 10 or 11 is required",
                    self.os_build
                ),
            ));
        }
        Ok(())
    }
}
