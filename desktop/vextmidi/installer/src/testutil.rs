//! Shared fixtures for the crate's unit tests. `#[cfg(test)]` only.

use std::path::{Path, PathBuf};

use crate::error::Result;
use crate::fake::FakeEnv;
use crate::layout::Layout;
use crate::manifest::{sha256_hex, Manifest, Payload};

pub const VERSION: &str = "1.0.0";
pub const OLD_VERSION: &str = "0.9.0";
pub const DLL64: &[u8] = b"VEXT-64-DLL-CONTENT-v1";
pub const DLL32: &[u8] = b"VEXT-32-DLL-CONTENT-v1";
pub const DLL64_V2: &[u8] = b"VEXT-64-DLL-CONTENT-v2";
pub const DLL32_V2: &[u8] = b"VEXT-32-DLL-CONTENT-v2";
pub const DLL64_V3: &[u8] = b"VEXT-64-DLL-CONTENT-v3";
pub const SETUP: &[u8] = b"FAKE-SETUP-EXE";

pub fn payload_dir() -> PathBuf {
    PathBuf::from(r"C:\payload")
}

pub fn payload_dir_v2() -> PathBuf {
    PathBuf::from(r"C:\payload-v2")
}

pub fn install_dir() -> PathBuf {
    PathBuf::from(r"C:\ProgramData\VEXTMIDI")
}

/// The pre-T-034 root under Program Files. Used only to seed migration tests:
/// WinMM does not load a driver from a path with a space, so new installs never
/// use it.
pub fn legacy_install_dir() -> PathBuf {
    PathBuf::from(r"C:\Program Files\VEXT MIDI")
}

pub fn layout() -> Layout {
    Layout::new(install_dir())
}

pub fn manifest(version: &str, dll64: &[u8], dll32: &[u8]) -> Manifest {
    Manifest::new(version, sha256_hex(dll64), sha256_hex(dll32))
}

pub fn seed_payload(
    env: &FakeEnv,
    dir: &Path,
    version: &str,
    dll64: &[u8],
    dll32: &[u8],
) {
    env.add_dir(dir);
    env.add_file(&dir.join("manifest.json"), &manifest(version, dll64, dll32).to_json());
    env.add_file(&dir.join("vextmidi64.dll"), dll64);
    env.add_file(&dir.join("vextmidi32.dll"), dll32);
}

/// Payload plus helper exe, elevated, supported OS, fixed clock.
/// ProgramData exists on every Windows machine; the install directory is
/// created below it.
pub fn program_data() -> PathBuf {
    PathBuf::from(r"C:\ProgramData")
}

/// Both Drivers32 keys exist on every Windows machine, empty or not.
fn seed_drivers32_keys(env: &FakeEnv) {
    use crate::traits::{RegKey, RegView};
    env.add_key(RegKey::Drivers32, RegView::Native64);
    env.add_key(RegKey::Drivers32, RegView::Wow32);
}

pub fn fixture() -> FakeEnv {
    let env = FakeEnv::new();
    seed_drivers32_keys(&env);
    env.add_dir(&program_data());
    seed_payload(&env, &payload_dir(), VERSION, DLL64, DLL32);
    env.add_file(&env.current_exe.clone(), SETUP);
    env
}

pub fn fixture_v2() -> FakeEnv {
    let env = FakeEnv::new();
    seed_drivers32_keys(&env);
    env.add_dir(&program_data());
    seed_payload(&env, &payload_dir(), VERSION, DLL64, DLL32);
    seed_payload(
        &env,
        &payload_dir_v2(),
        "1.1.0",
        DLL64_V2,
        DLL32_V2,
    );
    env.add_file(&env.current_exe.clone(), SETUP);
    env
}

pub fn load_default_payload(env: &FakeEnv) -> Result<Payload> {
    crate::manifest::load_payload(&env.context(), &payload_dir())
}

pub fn load_v2_payload(env: &FakeEnv) -> Result<Payload> {
    crate::manifest::load_payload(&env.context(), &payload_dir_v2())
}

/// Adds a process that has `path` loaded (Restart Manager fake).
pub fn add_loaded_process(env: &FakeEnv, pid: u32, name: &str, path: &Path) {
    env.add_process(pid, name, &[path.to_path_buf()]);
}

/// Seeds the complete state a successful default install leaves behind.
/// Used by status/uninstall tests without running install first.
pub fn seed_registered(env: &FakeEnv, version: &str, dll64: &[u8], dll32: &[u8]) {
    seed_registered_in(env, &layout(), version, dll64, dll32);
}

/// As [`seed_registered`], for an install at `layout`'s root.
pub fn seed_registered_in(env: &FakeEnv, layout: &Layout, version: &str, dll64: &[u8], dll32: &[u8]) {
    use crate::traits::{RegKey, RegView};
    let m = manifest(version, dll64, dll32);
    env.add_dir(&layout.version_dir(version));
    env.add_file(&layout.manifest_path(), &m.to_json());
    env.add_file(&layout.dll64_path(version), dll64);
    env.add_file(&layout.dll32_path(version), dll32);
    env.add_file(&layout.setup_copy_path(), SETUP);
    let values = [
        ("InstallDir", layout.install_dir().to_string_lossy().into_owned()),
        ("Version", version.to_string()),
        ("Slot64", "midi2".to_string()),
        ("Slot32", "midi".to_string()),
        ("Sha256_64", sha256_hex(dll64)),
        ("Sha256_32", sha256_hex(dll32)),
        ("Installed", "1".to_string()),
    ];
    for (name, value) in values {
        env.set_value(RegKey::AppState, RegView::Native64, name, &value);
    }
    env.set_value(
        RegKey::Drivers32,
        RegView::Native64,
        "midi2",
        &layout.dll64_path(version).to_string_lossy(),
    );
    env.set_value(
        RegKey::Drivers32,
        RegView::Wow32,
        "midi",
        &layout.dll32_path(version).to_string_lossy(),
    );
}
