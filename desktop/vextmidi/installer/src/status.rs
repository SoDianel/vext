//! Read-only state inspection (F6, F8). Never mutates the registry or disk,
//! except that Restart Manager itself may read process state.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::error::Result;
use crate::journal::{Journal, Phase};
use crate::layout::{Layout, JOURNAL_NAME};
use crate::manifest::{eq_hex, sha256_hex, Manifest, DLL32_NAME, DLL64_NAME};
use crate::slots::{check_slot, SlotCheck};
use crate::traits::{Context, ProcessInfo, RegKey, RegView};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum State {
    NotInstalled,
    InstalledOk,
    BrokenMissingFile,
    Unregistered,
    Tampered,
    SlotConflict,
    JournalPending,
}

impl State {
    pub fn as_str(self) -> &'static str {
        match self {
            State::NotInstalled => "not_installed",
            State::InstalledOk => "installed_ok",
            State::BrokenMissingFile => "broken_missing_file",
            State::Unregistered => "unregistered",
            State::Tampered => "tampered",
            State::SlotConflict => "slot_conflict",
            State::JournalPending => "journal_pending",
        }
    }
}

#[derive(Debug, Clone)]
pub struct Inspection {
    pub state: State,
    pub detail: String,
    pub install_dir: PathBuf,
    pub version: Option<String>,
    pub slot64: Option<String>,
    pub slot32: Option<String>,
    pub dll64: Option<PathBuf>,
    pub dll32: Option<PathBuf>,
    pub manifest: Option<Manifest>,
    pub processes: Vec<ProcessInfo>,
}

impl Inspection {
    pub fn slots(&self) -> Option<(String, String)> {
        match (&self.slot64, &self.slot32) {
            (Some(a), Some(b)) => Some((a.clone(), b.clone())),
            _ => None,
        }
    }

    pub fn dll_paths(&self) -> Vec<PathBuf> {
        [self.dll64.clone(), self.dll32.clone()]
            .into_iter()
            .flatten()
            .collect()
    }
}

#[derive(Debug, Default)]
struct AppState {
    present: bool,
    install_dir: Option<String>,
    version: Option<String>,
    slot64: Option<String>,
    slot32: Option<String>,
    sha256_64: Option<String>,
    sha256_32: Option<String>,
    installed: Option<String>,
}

fn read_app_state(ctx: &Context<'_>) -> Result<AppState> {
    let view = RegView::Native64;
    let read = |name: &str| ctx.registry.read(RegKey::AppState, view, name);
    Ok(AppState {
        present: ctx.registry.key_exists(RegKey::AppState, view)?,
        install_dir: read("InstallDir")?,
        version: read("Version")?,
        slot64: read("Slot64")?,
        slot32: read("Slot32")?,
        sha256_64: read("Sha256_64")?,
        sha256_32: read("Sha256_32")?,
        installed: read("Installed")?,
    })
}

pub fn inspect(ctx: &Context<'_>, layout: &Layout) -> Result<Inspection> {
    // A journal always wins: the machine may be half-modified.
    match Journal::load(ctx.files, &layout.journal_path()) {
        Ok(Some(journal)) => {
            let phase = match journal.phase {
                Phase::InProgress => "in progress",
                Phase::Committed => "committed",
            };
            return Ok(Inspection {
                state: State::JournalPending,
                detail: format!(
                    "{} journal is {phase}; run repair",
                    match journal.operation {
                        crate::journal::Operation::Install => "install",
                        crate::journal::Operation::Uninstall => "uninstall",
                    }
                ),
                install_dir: PathBuf::from(&journal.target.install_dir),
                version: journal.target.version.clone(),
                slot64: journal.target.slot64.clone(),
                slot32: journal.target.slot32.clone(),
                dll64: None,
                dll32: None,
                manifest: None,
                processes: Vec::new(),
            });
        }
        Ok(None) => {}
        Err(err) => {
            return Ok(Inspection {
                state: State::JournalPending,
                detail: format!("{}; run repair", err.message),
                install_dir: layout.install_dir().to_path_buf(),
                version: None,
                slot64: None,
                slot32: None,
                dll64: None,
                dll32: None,
                manifest: None,
                processes: Vec::new(),
            })
        }
    }

    let app = read_app_state(ctx)?;
    if !app.present {
        return if has_artifacts(ctx, layout)? {
            Ok(Inspection {
                state: State::Unregistered,
                detail: "VEXT MIDI files exist in the install directory but the registry state is gone"
                    .into(),
                install_dir: layout.install_dir().to_path_buf(),
                version: None,
                slot64: None,
                slot32: None,
                dll64: None,
                dll32: None,
                manifest: None,
                processes: Vec::new(),
            })
        } else {
            Ok(Inspection {
                state: State::NotInstalled,
                detail: "VEXT MIDI is not installed".into(),
                install_dir: layout.install_dir().to_path_buf(),
                version: None,
                slot64: None,
                slot32: None,
                dll64: None,
                dll32: None,
                manifest: None,
                processes: Vec::new(),
            })
        };
    }

    let install_dir = app
        .install_dir
        .as_deref()
        .map(PathBuf::from)
        .unwrap_or_else(|| layout.install_dir().to_path_buf());
    let state_layout = Layout::new(install_dir.clone());

    let Some(version) = app.version.clone() else {
        return Ok(unregistered(
            install_dir,
            "registry state has no Version value".into(),
            None,
            None,
        ));
    };
    if crate::manifest::parse_version(&version).is_err() {
        return Ok(unregistered(
            install_dir,
            format!("registry Version {version:?} is invalid"),
            Some(version),
            None,
        ));
    }

    let dll64 = state_layout.dll64_path(&version);
    let dll32 = state_layout.dll32_path(&version);

    let manifest = match crate::manifest::read_installed_manifest(ctx.files, &state_layout) {
        Ok(manifest) => manifest,
        Err(err) => {
            return Ok(Inspection {
                state: State::Tampered,
                detail: format!("installed manifest.json is invalid: {}", err.message),
                install_dir,
                version: Some(version),
                slot64: app.slot64,
                slot32: app.slot32,
                dll64: Some(dll64.clone()),
                dll32: Some(dll32.clone()),
                manifest: None,
                processes: Vec::new(),
            })
        }
    };

    for (path, name) in [(&dll64, DLL64_NAME), (&dll32, DLL32_NAME)] {
        if !ctx.files.file_exists(path) {
            return Ok(broken_missing(
                install_dir,
                version,
                app.slot64,
                app.slot32,
                path,
                name,
                manifest,
            ));
        }
    }

    for (arch, path, registry_hash) in [
        (
            crate::manifest::Arch::X64,
            &dll64,
            app.sha256_64.as_deref(),
        ),
        (
            crate::manifest::Arch::X86,
            &dll32,
            app.sha256_32.as_deref(),
        ),
    ] {
        let manifest_hash = manifest.as_ref().map(|m| m.sha256(arch)).filter(|h| !h.is_empty());
        let expected = registry_hash
            .filter(|h| crate::manifest::is_sha256_hex(h))
            .or(manifest_hash);
        let Some(expected) = expected else {
            return Ok(Inspection {
                state: State::BrokenMissingFile,
                detail: format!(
                    "no SHA-256 recorded for {}; cannot verify the installed driver",
                    path.display()
                ),
                install_dir,
                version: Some(version),
                slot64: app.slot64,
                slot32: app.slot32,
                dll64: Some(dll64.clone()),
                dll32: Some(dll32.clone()),
                manifest,
                processes: Vec::new(),
            });
        };
        let bytes = ctx.files.read_file(path)?;
        let actual = sha256_hex(&bytes);
        if !eq_hex(&actual, expected) {
            let processes = loaded_processes(ctx, &dll64, &dll32)?;
            return Ok(Inspection {
                state: State::Tampered,
                detail: format!(
                    "SHA-256 mismatch for {} (expected {expected}, got {actual})",
                    path.display()
                ),
                install_dir,
                version: Some(version),
                slot64: app.slot64,
                slot32: app.slot32,
                dll64: Some(dll64.clone()),
                dll32: Some(dll32.clone()),
                manifest,
                processes,
            });
        }
    }

    let Some((slot64_name, slot64_index)) = app.slot64.as_deref().and_then(slot_parts) else {
        return Ok(unregistered(
            install_dir,
            "registry state has no valid Slot64 value".into(),
            Some(version),
            None,
        ));
    };
    let Some((slot32_name, slot32_index)) = app.slot32.as_deref().and_then(slot_parts) else {
        return Ok(unregistered(
            install_dir,
            "registry state has no valid Slot32 value".into(),
            Some(version),
            None,
        ));
    };

    for (view, index, path) in [
        (RegView::Native64, slot64_index, &dll64),
        (RegView::Wow32, slot32_index, &dll32),
    ] {
        match check_slot(ctx, view, index, path)? {
            SlotCheck::Ok => {}
            SlotCheck::Missing => {
                return Ok(Inspection {
                    state: State::Unregistered,
                    detail: format!(
                        "Drivers32 {} slot is not registered",
                        if view == RegView::Native64 {
                            &slot64_name
                        } else {
                            &slot32_name
                        }
                    ),
                    install_dir,
                    version: Some(version),
                    slot64: app.slot64,
                    slot32: app.slot32,
                    dll64: Some(dll64.clone()),
                    dll32: Some(dll32.clone()),
                    manifest,
                    processes: Vec::new(),
                })
            }
            SlotCheck::Conflict(value) => {
                let processes = loaded_processes(ctx, &dll64, &dll32)?;
                return Ok(Inspection {
                    state: State::SlotConflict,
                    detail: format!(
                        "Drivers32 {} ({}) now points at a foreign driver: {value}",
                        if view == RegView::Native64 {
                            &slot64_name
                        } else {
                            &slot32_name
                        },
                        view.label()
                    ),
                    install_dir,
                    version: Some(version),
                    slot64: app.slot64,
                    slot32: app.slot32,
                    dll64: Some(dll64.clone()),
                    dll32: Some(dll32.clone()),
                    manifest,
                    processes,
                });
            }
        }
    }

    if app.installed.as_deref() != Some("1") {
        return Ok(unregistered(
            install_dir,
            "registry state exists but Installed is not 1".into(),
            Some(version),
            app.slot64.zip(app.slot32),
        ));
    }

    let processes = loaded_processes(ctx, &dll64, &dll32)?;
    Ok(Inspection {
        state: State::InstalledOk,
        detail: format!("VEXT MIDI {version} is installed and registered in both views"),
        install_dir,
        version: Some(version),
        slot64: Some(slot64_name),
        slot32: Some(slot32_name),
        dll64: Some(dll64.clone()),
        dll32: Some(dll32.clone()),
        manifest,
        processes,
    })
}

fn slot_parts(value: &str) -> Option<(String, usize)> {
    crate::slots::slot_index(value).map(|index| (value.to_string(), index))
}

fn loaded_processes(
    ctx: &Context<'_>,
    dll64: &Path,
    dll32: &Path,
) -> Result<Vec<ProcessInfo>> {
    let mut paths = Vec::new();
    if ctx.files.file_exists(dll64) {
        paths.push(dll64.to_path_buf());
    }
    if ctx.files.file_exists(dll32) {
        paths.push(dll32.to_path_buf());
    }
    if paths.is_empty() {
        return Ok(Vec::new());
    }
    let mut processes = ctx.processes.processes_using(&paths)?;
    processes.sort_by_key(|p| p.pid);
    processes.dedup_by_key(|p| p.pid);
    Ok(processes)
}

fn unregistered(
    install_dir: PathBuf,
    detail: String,
    version: Option<String>,
    slots: Option<(String, String)>,
) -> Inspection {
    Inspection {
        state: State::Unregistered,
        detail,
        install_dir,
        version,
        slot64: slots.as_ref().map(|s| s.0.clone()),
        slot32: slots.as_ref().map(|s| s.1.clone()),
        dll64: None,
        dll32: None,
        manifest: None,
        processes: Vec::new(),
    }
}

fn broken_missing(
    install_dir: PathBuf,
    version: String,
    slot64: Option<String>,
    slot32: Option<String>,
    path: &Path,
    name: &str,
    manifest: Option<Manifest>,
) -> Inspection {
    Inspection {
        state: State::BrokenMissingFile,
        detail: format!("registered file is missing: {} ({name})", path.display()),
        install_dir,
        version: Some(version),
        slot64,
        slot32,
        dll64: None,
        dll32: None,
        manifest,
        processes: Vec::new(),
    }
}

/// Does the install directory contain a manifest, helper exe or version folder
/// with one of our DLLs? Used to distinguish "never installed" from
/// "files present, registry gone".
pub fn has_artifacts(ctx: &Context<'_>, layout: &Layout) -> Result<bool> {
    let dir = layout.install_dir();
    if !ctx.files.dir_exists(dir) {
        return Ok(false);
    }
    if ctx.files.file_exists(&layout.manifest_path()) || ctx.files.file_exists(&layout.setup_copy_path())
    {
        return Ok(true);
    }
    let mut seen = BTreeSet::new();
    for name in ctx.files.list_dir(dir)? {
        if !seen.insert(name.clone()) {
            continue;
        }
        let child = dir.join(&name);
        if !Layout::is_version_dir_name(&name) && !ctx.files.dir_exists(&child) {
            continue;
        }
        let nested = Layout::new(child.clone());
        if ctx.files.file_exists(&nested.dll64_path(&name))
            || ctx.files.file_exists(&nested.dll32_path(&name))
            || ctx.files.file_exists(&child.join(DLL64_NAME))
            || ctx.files.file_exists(&child.join(DLL32_NAME))
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// True when a journal file is present (any phase).
pub fn journal_present(ctx: &Context<'_>, layout: &Layout) -> bool {
    ctx.files.file_exists(&layout.journal_path())
}

pub fn journal_file_name() -> &'static str {
    JOURNAL_NAME
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::*;
    use crate::traits::{Files, RegKey, RegView, Registry};

    #[test]
    fn fresh_machine_is_not_installed() {
        let env = fixture();
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::NotInstalled);
        assert_eq!(inspection.state.as_str(), "not_installed");
    }

    #[test]
    fn complete_installation_is_installed_ok() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::InstalledOk);
        assert_eq!(inspection.version.as_deref(), Some(VERSION));
        assert_eq!(inspection.slots(), Some(("midi2".into(), "midi".into())));
    }

    #[test]
    fn missing_dll_is_broken_missing_file() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        env
            .remove_file(&layout().dll64_path(VERSION))
            .unwrap();
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::BrokenMissingFile);
        assert!(inspection.detail.contains("vextmidi64.dll"));
    }

    #[test]
    fn files_without_registry_are_unregistered() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        env.delete_tree(RegKey::AppState, RegView::Native64).unwrap();
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::Unregistered);
    }

    #[test]
    fn modified_dll_is_tampered() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        env.add_file(&layout().dll64_path(VERSION), b"evil bytes");
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::Tampered);
    }

    #[test]
    fn changed_slot_value_is_slot_conflict() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        env.set_value(
            RegKey::Drivers32,
            RegView::Wow32,
            "midi",
            r"C:\Other\driver.dll",
        );
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::SlotConflict);
        assert!(inspection.detail.contains(r"C:\Other\driver.dll"));
    }

    #[test]
    fn missing_slot_is_unregistered() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        env.delete_value_raw(RegKey::Drivers32, RegView::Wow32, "midi");
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::Unregistered);
    }

    #[test]
    fn journal_makes_state_journal_pending() {
        let env = fixture();
        env.add_file(&layout().journal_path(), b"{ broken json");
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::JournalPending);
    }

    #[test]
    fn loaded_processes_are_reported() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        add_loaded_process(&env, 42, "FL64.exe", &layout().dll64_path(VERSION));
        let inspection = inspect(&env.context(), &layout()).unwrap();
        assert_eq!(inspection.state, State::InstalledOk);
        assert_eq!(inspection.processes.len(), 1);
        assert_eq!(inspection.processes[0].name, "FL64.exe");
    }

    #[test]
    fn all_states_have_the_documented_wire_names() {
        assert_eq!(State::NotInstalled.as_str(), "not_installed");
        assert_eq!(State::InstalledOk.as_str(), "installed_ok");
        assert_eq!(State::BrokenMissingFile.as_str(), "broken_missing_file");
        assert_eq!(State::Unregistered.as_str(), "unregistered");
        assert_eq!(State::Tampered.as_str(), "tampered");
        assert_eq!(State::SlotConflict.as_str(), "slot_conflict");
        assert_eq!(State::JournalPending.as_str(), "journal_pending");
    }
}
