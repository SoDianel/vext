//! Filesystem layout of the fixed-port installation.
//!
//! Production layout (F3, revised for T-034):
//! ```text
//! %ProgramData%\VEXTMIDI\
//!   vextmidi-setup.exe
//!   manifest.json
//!   install.journal            (only while an operation is in flight)
//!   1.0.0\vextmidi64.dll
//!   1.0.0\vextmidi32.dll
//! ```
//!
//! The root must contain no whitespace and no quote character: WinMM does not
//! load a `Drivers32` driver whose registered path contains a space (measured
//! on Windows 11, build 26300). `%ProgramFiles%` is therefore not used. The
//! ACLs (see [`crate::real`]) keep the folder admin-only-writable.

use std::path::{Path, PathBuf};

use crate::error::{Error, ErrorCode, Result};
use crate::manifest::{DLL32_NAME, DLL64_NAME};

pub const INSTALL_DIR_NAME: &str = "VEXTMIDI";
pub const SETUP_EXE_NAME: &str = "vextmidi-setup.exe";
pub const MANIFEST_NAME: &str = "manifest.json";
pub const JOURNAL_NAME: &str = "install.journal";

/// Security identifiers of the only principals allowed to own the install
/// folders: Administrators and SYSTEM.
pub const ADMINISTRATORS_SID: &str = "S-1-5-32-544";
pub const SYSTEM_SID: &str = "S-1-5-18";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Layout {
    install_dir: PathBuf,
}

impl Layout {
    pub fn new(install_dir: PathBuf) -> Self {
        Layout { install_dir }
    }

    /// `%ProgramData%\VEXTMIDI`. The `ProgramData` environment variable is set
    /// by Windows for every process (32-bit and 64-bit alike).
    pub fn production() -> crate::error::Result<Self> {
        let pd = std::env::var_os("ProgramData").ok_or_else(|| {
            crate::error::Error::new(crate::error::ErrorCode::Internal, "ProgramData is not set")
        })?;
        Ok(Layout::new(PathBuf::from(pd).join(INSTALL_DIR_NAME)))
    }

    pub fn install_dir(&self) -> &Path {
        &self.install_dir
    }

    pub fn manifest_path(&self) -> PathBuf {
        self.install_dir.join(MANIFEST_NAME)
    }

    pub fn journal_path(&self) -> PathBuf {
        self.install_dir.join(JOURNAL_NAME)
    }

    pub fn setup_copy_path(&self) -> PathBuf {
        self.install_dir.join(SETUP_EXE_NAME)
    }

    pub fn version_dir(&self, version: &str) -> PathBuf {
        self.install_dir.join(version)
    }

    pub fn dll_path(&self, version: &str, arch: crate::manifest::Arch) -> PathBuf {
        self.version_dir(version).join(arch.file_name())
    }

    pub fn dll64_path(&self, version: &str) -> PathBuf {
        self.version_dir(version).join(DLL64_NAME)
    }

    pub fn dll32_path(&self, version: &str) -> PathBuf {
        self.version_dir(version).join(DLL32_NAME)
    }

    /// Recognise a directory that looks like one of our versioned folders.
    pub fn is_version_dir_name(name: &str) -> bool {
        !name.is_empty()
            && name.len() <= 32
            && name.split('.').all(|part| {
                !part.is_empty() && part.len() <= 9 && part.bytes().all(|b| b.is_ascii_digit())
            })
    }
}

/// The hard guard for a value written to `Drivers32`: the path must be
/// absolute and must contain no whitespace and no quote character. Called
/// before anything is registered, in dry-run too.
pub fn ensure_registry_safe(path: &Path) -> Result<()> {
    let text = path.to_string_lossy();
    if text.chars().any(|c| c.is_whitespace() || c == '"') {
        return Err(Error::new(
            ErrorCode::PathContainsWhitespace,
            format!("the driver path must contain no spaces, tabs or quotes: {text}"),
        )
        .with_detail(
            "WinMM does not load a Drivers32 driver whose path contains a space; \
             the install folder is %ProgramData%\\VEXTMIDI",
        ));
    }
    if !path.is_absolute() {
        return Err(Error::new(
            ErrorCode::UnsafeInstallPath,
            format!("the driver path must be absolute: {text}"),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_are_below_the_install_dir() {
        let layout = Layout::new(PathBuf::from(r"C:\PD\VEXTMIDI"));
        assert_eq!(
            layout.manifest_path(),
            PathBuf::from(r"C:\PD\VEXTMIDI\manifest.json")
        );
        assert_eq!(
            layout.dll64_path("1.2.3"),
            PathBuf::from(r"C:\PD\VEXTMIDI\1.2.3\vextmidi64.dll")
        );
        assert_eq!(
            layout.journal_path(),
            PathBuf::from(r"C:\PD\VEXTMIDI\install.journal")
        );
    }

    #[test]
    fn version_dir_names_are_strict() {
        assert!(Layout::is_version_dir_name("1.0.0"));
        assert!(Layout::is_version_dir_name("10"));
        assert!(!Layout::is_version_dir_name(".."));
        assert!(!Layout::is_version_dir_name("1.0.0-beta"));
        assert!(!Layout::is_version_dir_name(""));
    }

    #[test]
    fn registry_paths_refuse_whitespace_quotes_and_relative_paths() {
        assert!(ensure_registry_safe(Path::new(r"C:\ProgramData\VEXTMIDI\1.0.0\vextmidi64.dll")).is_ok());
        for bad in [
            r"C:\Program Files\VEXT MIDI\1.0.0\vextmidi64.dll",
            r"C:\Program Data\VEXTMIDI\1.0.0\vextmidi64.dll",
            "C:\\ProgramData\\VEXTMIDI\t\\1.0.0\\vextmidi64.dll",
            r#"C:\ProgramData\"VEXTMIDI"\1.0.0\vextmidi64.dll"#,
        ] {
            let err = ensure_registry_safe(Path::new(bad)).unwrap_err();
            assert_eq!(err.code, ErrorCode::PathContainsWhitespace, "{bad}");
            assert_eq!(err.exit_code(), 8);
        }
        let relative = ensure_registry_safe(Path::new(r"ProgramData\VEXTMIDI\1.0.0\vextmidi64.dll")).unwrap_err();
        assert_eq!(relative.code, ErrorCode::UnsafeInstallPath);
    }
}
