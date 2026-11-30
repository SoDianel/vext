//! `manifest.json`: version, port-table version and SHA-256 of every payload
//! file. The same file is copied verbatim into the install directory so a
//! later `repair`/`uninstall` can verify and remove exactly what was installed.

use std::collections::BTreeMap;
use std::path::Path;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::error::{Error, ErrorCode, Result};
use crate::traits::{Context, Files};
use crate::Layout;

pub const MANIFEST_SCHEMA: u32 = 1;
pub const DLL64_NAME: &str = "vextmidi64.dll";
pub const DLL32_NAME: &str = "vextmidi32.dll";
pub const PORT_NAME: &str = "VEXT";
pub const PORT_TABLE_VERSION: u32 = 1;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Arch {
    X64,
    X86,
}

impl Arch {
    pub fn file_name(self) -> &'static str {
        match self {
            Arch::X64 => DLL64_NAME,
            Arch::X86 => DLL32_NAME,
        }
    }

    pub fn registry_value_name(self) -> &'static str {
        match self {
            Arch::X64 => "Sha256_64",
            Arch::X86 => "Sha256_32",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ManifestFile {
    pub sha256: String,
    /// Optional because older payloads may omit it; when present it must match
    /// the fixed file name.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub arch: Option<Arch>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Manifest {
    #[serde(default = "default_schema")]
    pub schema: u32,
    pub version: String,
    pub port_table_version: u32,
    /// File name (base name only) -> hash. Only `vextmidi64.dll` and
    /// `vextmidi32.dll` are installed; extra entries are ignored.
    pub files: BTreeMap<String, ManifestFile>,
}

fn default_schema() -> u32 {
    MANIFEST_SCHEMA
}

impl Manifest {
    pub fn new(version: impl Into<String>, sha256_64: impl Into<String>, sha256_32: impl Into<String>) -> Self {
        let mut files = BTreeMap::new();
        files.insert(
            DLL64_NAME.to_string(),
            ManifestFile {
                sha256: sha256_64.into(),
                arch: Some(Arch::X64),
            },
        );
        files.insert(
            DLL32_NAME.to_string(),
            ManifestFile {
                sha256: sha256_32.into(),
                arch: Some(Arch::X86),
            },
        );
        Manifest {
            schema: MANIFEST_SCHEMA,
            version: version.into(),
            port_table_version: PORT_TABLE_VERSION,
            files,
        }
    }

    pub fn parse(bytes: &[u8]) -> Result<Self> {
        // Windows PowerShell 5.1 writes `-Encoding utf8` with a BOM; tolerate it.
        let bytes = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes);
        let manifest: Manifest = serde_json::from_slice(bytes).map_err(|e| {
            Error::new(ErrorCode::PayloadInvalid, "manifest.json is not valid JSON").with_detail(e.to_string())
        })?;
        manifest.validate()?;
        Ok(manifest)
    }

    pub fn to_json(&self) -> Vec<u8> {
        let mut bytes = serde_json::to_vec_pretty(self).expect("manifest serialization cannot fail");
        bytes.push(b'\n');
        bytes
    }

    pub fn validate(&self) -> Result<()> {
        if self.schema != MANIFEST_SCHEMA {
            return Err(Error::new(
                ErrorCode::PayloadInvalid,
                format!("unsupported manifest schema {} (expected {MANIFEST_SCHEMA})", self.schema),
            ));
        }
        parse_version(&self.version)?;
        if self.port_table_version == 0 {
            return Err(Error::new(
                ErrorCode::PayloadInvalid,
                "manifest port_table_version must be >= 1",
            ));
        }
        for (name, expected_arch) in [(DLL64_NAME, Arch::X64), (DLL32_NAME, Arch::X86)] {
            let entry = self.files.get(name).ok_or_else(|| {
                Error::new(
                    ErrorCode::PayloadInvalid,
                    format!("manifest.json does not list {name}"),
                )
            })?;
            if !is_sha256_hex(&entry.sha256) {
                return Err(Error::new(
                    ErrorCode::PayloadInvalid,
                    format!("manifest.json has an invalid sha256 for {name}"),
                ));
            }
            if let Some(arch) = entry.arch {
                if arch != expected_arch {
                    return Err(Error::new(
                        ErrorCode::PayloadInvalid,
                        format!("manifest.json says {name} is {arch:?}, expected {expected_arch:?}"),
                    ));
                }
            }
        }
        Ok(())
    }

    pub fn sha256(&self, arch: Arch) -> &str {
        self.files
            .get(arch.file_name())
            .map(|f| f.sha256.as_str())
            .unwrap_or("")
    }
}

/// Validated payload: the parsed manifest, its exact bytes, and the two DLL
/// files read and hash-checked against the manifest.
#[derive(Debug, Clone)]
pub struct Payload {
    pub dir: std::path::PathBuf,
    pub manifest: Manifest,
    pub manifest_bytes: Vec<u8>,
    pub dll64: Vec<u8>,
    pub dll32: Vec<u8>,
}

impl Payload {
    pub fn dll(&self, arch: Arch) -> &[u8] {
        match arch {
            Arch::X64 => &self.dll64,
            Arch::X86 => &self.dll32,
        }
    }

    pub fn dll_sha256(&self, arch: Arch) -> &str {
        self.manifest.sha256(arch)
    }
}

/// Reads and fully validates `<dir>\manifest.json`, `vextmidi64.dll` and
/// `vextmidi32.dll`. Nothing outside `dir` is read.
pub fn load_payload(ctx: &Context<'_>, dir: &Path) -> Result<Payload> {
    let manifest_path = dir.join(crate::layout::MANIFEST_NAME);
    if !ctx.files.file_exists(&manifest_path) {
        return Err(Error::new(
            ErrorCode::PayloadInvalid,
            format!("payload manifest not found: {}", manifest_path.display()),
        ));
    }
    let manifest_bytes = ctx.files.read_file(&manifest_path)?;
    let manifest = Manifest::parse(&manifest_bytes)?;

    let mut dlls = Vec::new();
    for arch in [Arch::X64, Arch::X86] {
        let path = dir.join(arch.file_name());
        if !ctx.files.file_exists(&path) {
            return Err(Error::new(
                ErrorCode::PayloadInvalid,
                format!("payload file not found: {}", path.display()),
            ));
        }
        let bytes = ctx.files.read_file(&path)?;
        let actual = sha256_hex(&bytes);
        let expected = manifest.sha256(arch);
        if !eq_hex(&actual, expected) {
            return Err(Error::new(
                ErrorCode::PayloadHashMismatch,
                format!("payload hash mismatch for {}", path.display()),
            )
            .with_detail(format!("expected {expected}, got {actual}")));
        }
        dlls.push(bytes);
    }

    Ok(Payload {
        dir: dir.to_path_buf(),
        manifest,
        manifest_bytes,
        dll64: dlls.remove(0),
        dll32: dlls.remove(0),
    })
}

/// Reads the manifest installed at the root of the layout, without validating
/// the payload files (used by status/uninstall).
pub fn read_installed_manifest(files: &dyn Files, layout: &Layout) -> Result<Option<Manifest>> {
    let path = layout.manifest_path();
    if !files.file_exists(&path) {
        return Ok(None);
    }
    let bytes = files.read_file(&path)?;
    Ok(Some(Manifest::parse(&bytes)?))
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(out, "{byte:02x}");
    }
    out
}

pub fn is_sha256_hex(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|b| b.is_ascii_hexdigit())
}

pub fn eq_hex(a: &str, b: &str) -> bool {
    a.len() == b.len() && a.eq_ignore_ascii_case(b)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub struct Version(pub [u64; 4]);

impl Version {
    pub fn parse(value: &str) -> Result<Self> {
        let mut parts = [0u64; 4];
        let mut count = 0usize;
        for part in value.split('.') {
            if count == 4 || part.is_empty() || part.len() > 9 {
                return Err(invalid_version(value));
            }
            if !part.bytes().all(|b| b.is_ascii_digit()) {
                return Err(invalid_version(value));
            }
            parts[count] = part.parse::<u64>().map_err(|_| invalid_version(value))?;
            count += 1;
        }
        if count == 0 {
            return Err(invalid_version(value));
        }
        Ok(Version(parts))
    }
}

pub fn parse_version(value: &str) -> Result<Version> {
    Version::parse(value)
}

fn invalid_version(value: &str) -> Error {
    Error::new(
        ErrorCode::InvalidVersion,
        format!("invalid version {value:?}; expected 1-4 dotted numeric components, e.g. 1.0.0"),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_matches_known_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn manifest_round_trip_and_validation() {
        let manifest = Manifest::new("1.2.3", "a".repeat(64), "b".repeat(64));
        manifest.validate().unwrap();
        let parsed = Manifest::parse(&manifest.to_json()).unwrap();
        assert_eq!(parsed, manifest);
        assert_eq!(parsed.version, "1.2.3");
        assert_eq!(parsed.port_table_version, PORT_TABLE_VERSION);
    }

    #[test]
    fn rejects_bad_hashes_and_versions() {
        let mut manifest = Manifest::new("1.0.0", "a".repeat(64), "b".repeat(64));
        manifest.version = "../evil".into();
        assert_eq!(manifest.validate().unwrap_err().code, ErrorCode::InvalidVersion);

        let mut manifest = Manifest::new("1.0.0", "xyz", "b".repeat(64));
        manifest.version = "1.0.0".into();
        assert_eq!(manifest.validate().unwrap_err().code, ErrorCode::PayloadInvalid);

        let mut manifest = Manifest::new("1.0.0", "a".repeat(64), "b".repeat(64));
        manifest.files.insert(
            DLL64_NAME.into(),
            ManifestFile {
                sha256: "a".repeat(64),
                arch: Some(Arch::X86),
            },
        );
        assert!(manifest.validate().is_err());
    }

    #[test]
    fn parses_manifest_with_and_without_utf8_bom() {
        let manifest = Manifest::new("1.2.3", "a".repeat(64), "b".repeat(64));
        let plain = manifest.to_json();
        assert_eq!(Manifest::parse(&plain).unwrap(), manifest);

        let mut with_bom = vec![0xEF, 0xBB, 0xBF];
        with_bom.extend_from_slice(&plain);
        assert_eq!(Manifest::parse(&with_bom).unwrap(), manifest);
    }

    #[test]
    fn rejects_garbage_even_with_bom() {
        let err = Manifest::parse(b"not json").unwrap_err();
        assert_eq!(err.code, ErrorCode::PayloadInvalid);

        let mut with_bom = vec![0xEF, 0xBB, 0xBF];
        with_bom.extend_from_slice(b"not json");
        let err = Manifest::parse(&with_bom).unwrap_err();
        assert_eq!(err.code, ErrorCode::PayloadInvalid);
    }

    #[test]
    fn versions_compare_numerically() {
        assert!(Version::parse("1.10.0").unwrap() > Version::parse("1.9.9").unwrap());
        assert_eq!(Version::parse("1.0").unwrap(), Version::parse("1.0.0.0").unwrap());
        assert!(Version::parse("1.0.0.0.0").is_err());
        assert!(Version::parse("1.0.0-beta").is_err());
        assert!(Version::parse("").is_err());
    }
}
