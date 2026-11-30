//! Uninstall (F6) and the file-cleanup helper shared with upgrades (F7).
//!
//! Order: the `Drivers32` values VEXT recorded are removed FIRST in both views
//! (new processes stop loading the driver at once); then the
//! `HKLM\SOFTWARE\VEXT\MIDI` record and the Uninstall entry; then the files.
//! A file that a running process still has loaded is scheduled for deletion at
//! the next reboot, together with its folder, and the result reports the
//! processes. The helper deletes its own copy last.
//!
//! Registry changes are journaled. If they fail, they are rolled back. File
//! deletion is not reversible, so once it starts a failure keeps the journal
//! and `repair` rolls the uninstall forward.

use std::path::{Path, PathBuf};

use crate::error::{Error, Result};
use crate::journal::{rollback, Journal, JournalTarget, JournalWriter, Operation};
use crate::layout::Layout;
use crate::manifest::{DLL32_NAME, DLL64_NAME};
use crate::report::Report;
use crate::slots::{is_our_dll_path, path_eq, SLOT_NAMES};
use crate::status::{inspect, Inspection, State};
use crate::traits::{Context, ProcessInfo, RegKey, RegView};
use crate::install::{refresh_state, UNINSTALL_DISPLAY_NAME};

pub struct UninstallRequest {
    pub dry_run: bool,
    /// Also removes Drivers32 entries that point into the install folder even
    /// when they were not recorded (or no longer match), and removes the
    /// record for a damaged installation.
    pub force: bool,
}

/// What a folder cleanup found or did.
#[derive(Debug, Default, Clone)]
pub struct VersionCleanup {
    pub processes: Vec<ProcessInfo>,
    pub pending: bool,
}

/// A registry slot VEXT may own: the view, the value name and the absolute
/// DLL path VEXT wrote there (`None` when the version is unknown).
#[derive(Debug, Clone)]
pub struct SlotRef {
    pub view: RegView,
    pub name: String,
    pub expected: Option<PathBuf>,
}

#[derive(Debug, Clone)]
pub struct Plan {
    pub install_dir: PathBuf,
    pub slots: Vec<SlotRef>,
    pub force: bool,
}

pub fn uninstall(ctx: &Context<'_>, layout: &Layout, req: &UninstallRequest) -> Report {
    let mut report = Report::new(State::NotInstalled);
    if let Err(err) = uninstall_inner(ctx, layout, req, &mut report) {
        report = report.failed(err);
    }
    refresh_state(ctx, layout, &mut report);
    report
}

fn uninstall_inner(
    ctx: &Context<'_>,
    layout: &Layout,
    req: &UninstallRequest,
    report: &mut Report,
) -> Result<()> {
    ctx.require_elevation(req.dry_run)?;
    let insp = inspect(ctx, layout)?;
    if insp.state == State::JournalPending {
        return Err(Error::new(
            crate::error::ErrorCode::JournalPending,
            "an operation was interrupted; run repair first",
        ));
    }
    if insp.state == State::NotInstalled {
        report.action("nothing to remove: VEXT MIDI is not installed");
        return Ok(());
    }
    let plan = plan_from_inspection(&insp, req.force);

    if req.dry_run {
        unregister(ctx, &plan, None, report)?;
        remove_files(ctx, &plan, None, report)?;
        return Ok(());
    }

    let journal = Journal::new(
        Operation::Uninstall,
        JournalTarget {
            install_dir: plan.install_dir.to_string_lossy().into_owned(),
            version: insp.version.clone(),
            slot64: insp.slot64.clone(),
            slot32: insp.slot32.clone(),
        },
        ctx.clock.now_unix(),
    );
    // The journal lives in the RECORDED install folder: an install made under an
    // older root (Program Files) is removed from there, not from the current root.
    let recorded = Layout::new(plan.install_dir.clone());
    let mut w = JournalWriter::new(ctx, recorded.journal_path(), journal);
    w.save()?;
    if let Err(err) = unregister(ctx, &plan, Some(&mut w), report) {
        // Registry phase failed: nothing irreversible has happened yet.
        return Err(match rollback(ctx, &w.journal) {
            Ok(()) => {
                let _ = Journal::remove(ctx.files, &w.path);
                err
            }
            Err(rb) => err.with_detail(format!("rollback did not complete; repair will finish: {rb}")),
        });
    }
    let pending = remove_files(ctx, &plan, Some(&mut w), report)?;
    complete(ctx, &plan, &mut w, pending, report)
}

/// The slots and folder an installed (or half-installed) VEXT occupies.
pub fn plan_from_inspection(insp: &Inspection, force: bool) -> Plan {
    let install_dir = insp.install_dir.clone();
    let layout = Layout::new(install_dir.clone());
    let expected64 = insp.version.as_ref().map(|v| layout.dll64_path(v));
    let expected32 = insp.version.as_ref().map(|v| layout.dll32_path(v));
    let mut slots = Vec::new();
    if let Some(name) = &insp.slot64 {
        slots.push(SlotRef {
            view: RegView::Native64,
            name: name.clone(),
            expected: expected64,
        });
    }
    if let Some(name) = &insp.slot32 {
        slots.push(SlotRef {
            view: RegView::Wow32,
            name: name.clone(),
            expected: expected32,
        });
    }
    Plan {
        install_dir,
        slots,
        force,
    }
}

/// Plan for resuming an interrupted uninstall from its journal target.
pub fn plan_from_target(target: &JournalTarget) -> Plan {
    let layout = Layout::new(PathBuf::from(&target.install_dir));
    let expected = |version: &Option<String>, arch64: bool| {
        version.as_ref().map(|v| {
            if arch64 {
                layout.dll64_path(v)
            } else {
                layout.dll32_path(v)
            }
        })
    };
    let mut slots = Vec::new();
    if let Some(name) = &target.slot64 {
        slots.push(SlotRef {
            view: RegView::Native64,
            name: name.clone(),
            expected: expected(&target.version, true),
        });
    }
    if let Some(name) = &target.slot32 {
        slots.push(SlotRef {
            view: RegView::Wow32,
            name: name.clone(),
            expected: expected(&target.version, false),
        });
    }
    Plan {
        install_dir: PathBuf::from(&target.install_dir),
        slots,
        force: false,
    }
}

fn note(report: &mut Report, dry: bool, text: String) {
    report.action(if dry { format!("would {text}") } else { text });
}

/// Phase 1: remove VEXT's Drivers32 values (both views), then the record and
/// the Uninstall entry. `journal` is `None` for a dry run. Returns whether any
/// registration was removed.
pub fn unregister(
    ctx: &Context<'_>,
    plan: &Plan,
    mut journal: Option<&mut JournalWriter<'_>>,
    report: &mut Report,
) -> Result<bool> {
    let dry = journal.is_none();
    let mut removed = false;
    let mut handled: Vec<(RegView, String)> = Vec::new();
    for slot in &plan.slots {
        handled.push((slot.view, slot.name.clone()));
        let Some(current) = ctx.registry.read(RegKey::Drivers32, slot.view, &slot.name)? else {
            continue;
        };
        let ours = slot
            .expected
            .as_ref()
            .is_some_and(|expected| path_eq(&current, expected))
            || (plan.force && is_our_dll_path(&current, &plan.install_dir));
        if ours {
            delete_value(journal.as_deref_mut(), RegKey::Drivers32, slot.view, &slot.name)?;
            removed = true;
            note(report, dry, format!("unregister Drivers32 {} ({})", slot.name, slot.view.label()));
        } else {
            report.warn(format!(
                "foreign_entry: left Drivers32 {} ({}) alone; it points at {current}, not at VEXT",
                slot.name,
                slot.view.label()
            ));
        }
    }
    if plan.force {
        for view in [RegView::Native64, RegView::Wow32] {
            for name in SLOT_NAMES {
                if handled.iter().any(|(v, n)| *v == view && n == name) {
                    continue;
                }
                let Some(current) = ctx.registry.read(RegKey::Drivers32, view, name)? else {
                    continue;
                };
                if is_our_dll_path(&current, &plan.install_dir) {
                    delete_value(journal.as_deref_mut(), RegKey::Drivers32, view, name)?;
                    removed = true;
                    note(report, dry, format!("remove stale VEXT entry Drivers32 {name} ({})", view.label()));
                }
            }
        }
    }
    if ctx.registry.key_exists(RegKey::AppState, RegView::Native64)? {
        if let Some(w) = journal.as_deref_mut() {
            w.delete_key(RegKey::AppState, RegView::Native64)?;
        }
        note(report, dry, format!("delete the record {}", RegKey::AppState.label()));
        removed = true;
    }
    if ctx.registry.key_exists(RegKey::UninstallEntry, RegView::Native64)? {
        if let Some(w) = journal.as_deref_mut() {
            w.delete_key(RegKey::UninstallEntry, RegView::Native64)?;
        }
        note(report, dry, format!("remove the Uninstall entry \"{UNINSTALL_DISPLAY_NAME}\""));
    }
    if removed {
        report.restart_apps_required = true;
    }
    Ok(removed)
}

/// Journaled delete; a dry run (`None`) writes nothing.
fn delete_value(
    journal: Option<&mut JournalWriter<'_>>,
    key: RegKey,
    view: RegView,
    name: &str,
) -> Result<()> {
    if let Some(w) = journal {
        w.delete_value(key, view, name)?;
    }
    Ok(())
}

/// Phase 2: version folders, manifest and the helper copy. Returns whether any
/// file was scheduled for deletion at reboot.
pub fn remove_files(
    ctx: &Context<'_>,
    plan: &Plan,
    mut journal: Option<&mut JournalWriter<'_>>,
    report: &mut Report,
) -> Result<bool> {
    let dry = journal.is_none();
    let mut pending = false;
    if !ctx.files.dir_exists(&plan.install_dir) {
        return Ok(false);
    }
    let layout = Layout::new(plan.install_dir.clone());
    for name in ctx.files.list_dir(&plan.install_dir)? {
        let child = plan.install_dir.join(&name);
        if !(Layout::is_version_dir_name(&name) && ctx.files.dir_exists(&child)) {
            continue;
        }
        let outcome = if dry {
            inspect_version_dir(ctx, &child)?
        } else {
            cleanup_version_dir(ctx, &child, journal.as_deref_mut())?
        };
        if !outcome.processes.is_empty() {
            report.restart_apps_required = true;
        }
        report.add_processes(&outcome.processes);
        pending |= outcome.pending;
        note(report, dry, format!("remove the version folder {}", child.display()));
    }

    let manifest = layout.manifest_path();
    if ctx.files.file_exists(&manifest) {
        if !dry {
            ctx.files.remove_file(&manifest)?;
        }
        note(report, dry, format!("remove {}", manifest.display()));
    }

    // The helper deletes its own copy last; if it is the running process the
    // deletion is scheduled for reboot.
    let setup = layout.setup_copy_path();
    if ctx.files.file_exists(&setup) {
        let running = crate::slots::path_eq(&ctx.current_exe.to_string_lossy(), &setup);
        if running {
            if let Some(w) = journal.as_deref_mut() {
                w.schedule_delete_on_reboot(&setup)?;
            }
            pending = true;
            note(report, dry, format!("schedule {} for deletion at reboot (running copy)", setup.display()));
        } else {
            if !dry {
                ctx.files.remove_file(&setup)?;
            }
            note(report, dry, format!("remove {}", setup.display()));
        }
    }
    Ok(pending)
}

/// Read-only view of what `cleanup_version_dir` would do.
pub fn inspect_version_dir(ctx: &Context<'_>, dir: &Path) -> Result<VersionCleanup> {
    let mut out = VersionCleanup::default();
    let dlls = dll_paths(ctx, dir)?;
    if !dlls.is_empty() {
        out.processes = ctx.processes.processes_using(&dlls)?;
        out.pending = !out.processes.is_empty();
    }
    Ok(out)
}

/// Removes the files of a version folder, scheduling for reboot any DLL that a
/// process still has loaded, and then the folder itself.
pub fn cleanup_version_dir(
    ctx: &Context<'_>,
    dir: &Path,
    mut journal: Option<&mut JournalWriter<'_>>,
) -> Result<VersionCleanup> {
    let mut out = VersionCleanup::default();
    if !ctx.files.dir_exists(dir) {
        return Ok(out);
    }
    let dlls = dll_paths(ctx, dir)?;
    if !dlls.is_empty() {
        out.processes = ctx.processes.processes_using(&dlls)?;
    }
    for name in ctx.files.list_dir(dir)? {
        let path = dir.join(&name);
        if !ctx.files.file_exists(&path) {
            continue; // nested folders are never ours; leave them
        }
        let loaded = is_dll_name(&name) && !ctx.processes.processes_using(std::slice::from_ref(&path))?.is_empty();
        if loaded {
            match journal.as_deref_mut() {
                Some(w) => w.schedule_delete_on_reboot(&path)?,
                None => ctx.files.schedule_delete_on_reboot(&path)?,
            }
            out.pending = true;
        } else {
            ctx.files.remove_file(&path)?;
        }
    }
    if out.pending {
        match journal.as_deref_mut() {
            Some(w) => w.schedule_delete_on_reboot(dir)?,
            None => ctx.files.schedule_delete_on_reboot(dir)?,
        }
    } else {
        ctx.files.remove_dir(dir)?;
    }
    Ok(out)
}

fn dll_paths(ctx: &Context<'_>, dir: &Path) -> Result<Vec<PathBuf>> {
    let mut out = Vec::new();
    for name in ctx.files.list_dir(dir)? {
        if is_dll_name(&name) {
            out.push(dir.join(name));
        }
    }
    Ok(out)
}

fn is_dll_name(name: &str) -> bool {
    name.eq_ignore_ascii_case(DLL64_NAME) || name.eq_ignore_ascii_case(DLL32_NAME)
}

/// Phase 3: commit, remove the journal and the install folder if it is empty.
fn complete(
    ctx: &Context<'_>,
    plan: &Plan,
    w: &mut JournalWriter<'_>,
    pending: bool,
    report: &mut Report,
) -> Result<()> {
    w.journal.commit(ctx.files, &w.path)?;
    if let Err(err) = Journal::remove(ctx.files, &w.path) {
        report.warn(format!("could not delete the journal: {err}"));
    }
    remove_install_dir(ctx, plan, pending, report);
    report.pending_cleanup |= pending;
    Ok(())
}

fn remove_install_dir(ctx: &Context<'_>, plan: &Plan, pending: bool, report: &mut Report) {
    if !ctx.files.dir_exists(&plan.install_dir) {
        return;
    }
    let left = ctx.files.list_dir(&plan.install_dir).unwrap_or_default();
    if left.is_empty() {
        if let Err(err) = ctx.files.remove_dir(&plan.install_dir) {
            report.warn(format!("could not remove {}: {err}", plan.install_dir.display()));
        }
    } else if pending {
        if let Err(err) = ctx.files.schedule_delete_on_reboot(&plan.install_dir) {
            report.warn(format!("could not schedule {} for deletion: {err}", plan.install_dir.display()));
        }
    } else {
        report.warn(format!(
            "left {} in place; it still contains: {}",
            plan.install_dir.display(),
            left.join(", ")
        ));
    }
}

/// Used by repair to finish an uninstall whose journal exists.
pub(crate) fn resume(
    ctx: &Context<'_>,
    w: &mut JournalWriter<'_>,
    report: &mut Report,
) -> Result<()> {
    let plan = plan_from_target(&w.journal.target.clone());
    unregister(ctx, &plan, Some(&mut *w), report)?;
    let pending = remove_files(ctx, &plan, Some(&mut *w), report)?;
    complete(ctx, &plan, w, pending, report)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::ErrorCode;
    use crate::fake::FakeEnv;
    use crate::install::{install, InstallRequest};
    use crate::testutil::*;
    use crate::traits::{Files, RegKey, RegView, Registry};

    fn do_install(env: &FakeEnv) {
        let ctx = env.context();
        let r = install(&ctx, &layout(), &InstallRequest { payload_dir: &payload_dir(), dry_run: false, force: false });
        assert!(r.ok, "{:?}", r.error);
    }

    fn do_uninstall(env: &FakeEnv, dry: bool, force: bool) -> Report {
        let ctx = env.context();
        uninstall(&ctx, &layout(), &UninstallRequest { dry_run: dry, force })
    }

    fn value(env: &FakeEnv, view: RegView, name: &str) -> Option<String> {
        env.read(RegKey::Drivers32, view, name).unwrap()
    }

    #[test]
    fn install_then_uninstall_returns_to_not_installed() {
        let env = fixture();
        let initial = env.snapshot();
        do_install(&env);
        let report = do_uninstall(&env, false, false);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.state, State::NotInstalled);
        assert!(!report.pending_cleanup);
        assert_eq!(env.snapshot(), initial, "uninstall leaves the machine as before install");
    }

    #[test]
    fn uninstall_never_touches_foreign_entries_and_never_renumbers() {
        let env = fixture();
        do_install(&env);
        let slot = recorded_slot64(&env);
        // Someone else takes over VEXT's 64-bit slot and adds one after it.
        env.set_value(RegKey::Drivers32, RegView::Native64, &slot, r"C:\Other\driver.dll");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi3", r"C:\Other\two.dll");
        let report = do_uninstall(&env, false, false);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(value(&env, RegView::Native64, &slot).as_deref(), Some(r"C:\Other\driver.dll"));
        assert_eq!(value(&env, RegView::Native64, "midi3").as_deref(), Some(r"C:\Other\two.dll"));
        assert!(report.warnings.iter().any(|w| w.starts_with("foreign_entry")));
        assert_eq!(report.state, State::NotInstalled);
    }

    fn recorded_slot64(env: &FakeEnv) -> String {
        env.read(RegKey::AppState, RegView::Native64, "Slot64")
            .unwrap()
            .expect("install records Slot64")
    }

    #[test]
    fn uninstall_leaves_a_gap_and_never_compacts_slots() {
        let env = fixture();
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi", r"C:\Windows\system32\wdmaud.drv");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi1", r"C:\Windows\system32\wdmaud2.drv");
        do_install(&env); // takes midi2
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi3", r"C:\Other\three.dll");
        env.delete_value_raw(RegKey::Drivers32, RegView::Native64, "midi1");
        let report = do_uninstall(&env, false, false);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(value(&env, RegView::Native64, "midi2"), None, "slot removed");
        assert_eq!(value(&env, RegView::Native64, "midi"), Some(r"C:\Windows\system32\wdmaud.drv".into()));
        assert_eq!(value(&env, RegView::Native64, "midi3").as_deref(), Some(r"C:\Other\three.dll"));
    }

    #[test]
    fn loaded_file_means_pending_cleanup_with_process_list() {
        let env = fixture();
        do_install(&env);
        let slot = recorded_slot64(&env);
        let dll = layout().dll64_path(VERSION);
        add_loaded_process(&env, 777, "FL64.exe", &dll);
        let report = do_uninstall(&env, false, false);
        assert!(report.ok, "{:?}", report.error);
        assert!(report.pending_cleanup);
        assert!(report.restart_apps_required);
        assert_eq!(report.processes, vec![ProcessInfo { pid: 777, name: "FL64.exe".into() }]);
        assert!(env.snapshot().scheduled_deletes.contains(&dll.to_string_lossy().to_lowercase()));
        // The registry is still cleaned: new processes stop loading the driver now.
        assert_eq!(value(&env, RegView::Native64, &slot), None);
        // The loaded file is still on disk until reboot, so the honest state is
        // "files without registration", not "not installed".
        assert_eq!(report.state, State::Unregistered);
    }

    #[test]
    fn dry_run_changes_nothing() {
        let env = fixture();
        do_install(&env);
        let before = env.snapshot();
        let ticks = env.tick_count();
        let report = do_uninstall(&env, true, false);
        assert!(report.ok, "{:?}", report.error);
        assert!(report.actions.iter().all(|a| a.starts_with("would ")));
        assert_eq!(env.tick_count(), ticks, "dry run performed a mutation");
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn uninstall_when_not_installed_is_idempotent() {
        let env = fixture();
        let before = env.snapshot();
        let report = do_uninstall(&env, false, false);
        assert!(report.ok);
        assert_eq!(report.state, State::NotInstalled);
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn uninstall_refuses_while_a_journal_is_pending() {
        let env = fixture();
        do_install(&env);
        env.add_file(&layout().journal_path(), b"{\"schema\":1}");
        let before = env.snapshot();
        let report = do_uninstall(&env, false, false);
        assert_eq!(report.error.map(|e| e.code), Some(ErrorCode::JournalPending));
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn force_removes_a_stale_entry_inside_the_install_folder_only() {
        let env = fixture();
        do_install(&env);
        let stale = layout().install_dir().join("0.9.0").join("vextmidi64.dll");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi5", &stale.to_string_lossy());
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi6", r"C:\Other\keep.dll");
        let report = do_uninstall(&env, false, true);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(value(&env, RegView::Native64, "midi5"), None);
        assert_eq!(value(&env, RegView::Native64, "midi6").as_deref(), Some(r"C:\Other\keep.dll"));
    }

    #[test]
    fn cleanup_removes_unloaded_files_and_the_folder() {
        let env = fixture();
        do_install(&env);
        let dir = layout().version_dir(VERSION);
        let ctx = env.context();
        let out = cleanup_version_dir(&ctx, &dir, None).unwrap();
        assert!(!out.pending);
        assert!(!env.dir_exists(&dir));
    }

    #[test]
    fn uninstall_removes_a_legacy_install_from_its_recorded_folder() {
        // The record says Program Files; the current root is ProgramData. The
        // removal must follow the record, and a fresh install must then succeed.
        let env = fixture();
        env.add_dir(&program_data());
        let legacy = Layout::new(legacy_install_dir());
        seed_registered_in(&env, &legacy, VERSION, DLL64, DLL32);
        let ctx = env.context();
        let report = uninstall(&ctx, &layout(), &UninstallRequest { dry_run: false, force: false });
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.state, State::NotInstalled);
        assert!(!env.dir_exists(legacy.install_dir()), "legacy folder removed");
        assert!(!env.file_exists(&legacy.dll64_path(VERSION)));
        assert!(!env.file_exists(&legacy.journal_path()), "journal removed");
        let snapshot = env.snapshot();
        assert!(snapshot
            .registry
            .get(&(RegKey::AppState, RegView::Native64))
            .map_or(true, |values| !values.contains_key("Version")));
        for view in [RegView::Native64, RegView::Wow32] {
            let values = snapshot.registry.get(&(RegKey::Drivers32, view)).cloned().unwrap_or_default();
            assert!(values.values().all(|v| !v.contains("Program Files")), "{values:?}");
        }
        let reinstall = install(&ctx, &layout(), &InstallRequest { payload_dir: &payload_dir(), dry_run: false, force: false });
        assert!(reinstall.ok, "{:?}", reinstall.error);
        assert_eq!(reinstall.state, State::InstalledOk);
    }
}
