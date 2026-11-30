//! Install transaction (F5) and upgrade/downgrade policy (F7).
//!
//! Order of operations (each mutation is journaled before it runs):
//! 1. preflight (read-only): elevation, OS, payload hashes, current state,
//!    version policy, slot choice in both views, target folder;
//! 2. journal `install.journal` written first;
//! 3. stage the versioned folder, the manifest and the helper copy, set the
//!    ACLs, read every written file back and compare hashes;
//! 4. registry: `Drivers32` slot per view (64-bit, then 32-bit), the
//!    `HKLM\SOFTWARE\VEXT\MIDI` record (with `Installed=1` last), then the
//!    Uninstall entry last;
//! 5. verify: read both views back, enumerate the port (informational);
//! 6. commit the journal, then (upgrade) clean the old version, delete backups
//!    and the journal.
//! Any failure before step 6 replays the journal backwards.

use std::path::{Path, PathBuf};

use crate::error::{Error, ErrorCode, Result};
use crate::journal::{rollback, Journal, JournalTarget, JournalWriter, Operation, Step};
use crate::layout::{ensure_registry_safe, Layout, ADMINISTRATORS_SID, SYSTEM_SID};
use crate::manifest::{eq_hex, load_payload, parse_version, sha256_hex, Arch, Payload, PORT_NAME};
use crate::report::Report;
use crate::slots::{choose_slot, path_eq, slot_index, RecordedSlot, SlotChoice};
use crate::status::{inspect, Inspection, State};
use crate::traits::{Context, RegKey, RegView};

/// Display name of the Uninstall entry (F2).
pub const UNINSTALL_DISPLAY_NAME: &str = "VEXT virtual MIDI port";
pub const PUBLISHER: &str = "VEXT";

pub struct InstallRequest<'a> {
    pub payload_dir: &'a Path,
    pub dry_run: bool,
    /// Allows a downgrade (F7).
    pub force: bool,
}

/// Runs the install transaction and returns the report. Never panics; every
/// failure is in `report.error`.
pub fn install(ctx: &Context<'_>, layout: &Layout, req: &InstallRequest<'_>) -> Report {
    let mut report = Report::new(State::NotInstalled);
    if let Err(err) = install_inner(ctx, layout, req, &mut report) {
        report = report.failed(err);
    }
    refresh_state(ctx, layout, &mut report);
    report
}

/// Re-reads the state after an operation (read-only).
pub(crate) fn refresh_state(ctx: &Context<'_>, layout: &Layout, report: &mut Report) {
    match inspect(ctx, layout) {
        Ok(inspection) => {
            report.state = inspection.state;
            report.detail = Some(inspection.detail);
        }
        Err(err) => report.warn(format!("could not re-read the state: {err}")),
    }
}

/// Everything decided during preflight.
struct Plan {
    install_dir: PathBuf,
    version: String,
    version_dir: PathBuf,
    dll64: PathBuf,
    dll32: PathBuf,
    manifest_path: PathBuf,
    setup_copy: PathBuf,
    choice64: SlotChoice,
    choice32: SlotChoice,
    created_root: bool,
}

fn install_inner(
    ctx: &Context<'_>,
    layout: &Layout,
    req: &InstallRequest<'_>,
    report: &mut Report,
) -> Result<()> {
    ctx.require_elevation(req.dry_run)?;
    ctx.require_supported_windows()?;
    let payload = load_payload(ctx, req.payload_dir)?;
    let before = inspect(ctx, layout)?;
    let version = payload.manifest.version.clone();
    let new_version = parse_version(&version)?;
    // Hard guard, before any change (dry-run included): both values that will
    // be written to Drivers32 must be absolute and free of spaces and quotes.
    ensure_registry_safe(&layout.dll64_path(&version))?;
    ensure_registry_safe(&layout.dll32_path(&version))?;

    let mut replaces: Option<Inspection> = None;
    match before.state {
        State::NotInstalled => {}
        State::InstalledOk => {
            if !path_eq(&before.install_dir.to_string_lossy(), layout.install_dir()) {
                return Err(Error::new(
                    ErrorCode::StateConflict,
                    format!(
                        "VEXT MIDI is installed in {}, an older location; run uninstall first, then install again into {}",
                        before.install_dir.display(),
                        layout.install_dir().display()
                    ),
                ));
            }
            let installed = before.version.clone().unwrap_or_default();
            if installed == version {
                if same_content(&before, &payload) {
                    report.action(format!(
                        "VEXT MIDI {version} is already installed with identical files; nothing to do"
                    ));
                    return Ok(());
                }
                return Err(Error::new(
                    ErrorCode::SameVersionConflict,
                    format!(
                        "VEXT MIDI {version} is installed but its files differ from this payload; run repair"
                    ),
                ));
            }
            let installed_version = parse_version(&installed)?;
            if new_version < installed_version {
                if !req.force {
                    return Err(Error::new(
                        ErrorCode::DowngradeRefused,
                        format!(
                            "refusing to downgrade VEXT MIDI from {installed} to {version}; pass --force to do it anyway"
                        ),
                    ));
                }
                report.warn(format!("downgrading VEXT MIDI from {installed} to {version} (forced)"));
            } else {
                report.action(format!(
                    "upgrading VEXT MIDI from {installed} to {version}; the old folder is removed after the switch"
                ));
            }
            if let Some(old) = &before.manifest {
                if old.port_table_version != payload.manifest.port_table_version {
                    report.warn(format!(
                        "port table version changes from {} to {}: apps must restart to see the new port layout",
                        old.port_table_version, payload.manifest.port_table_version
                    ));
                }
            }
            replaces = Some(before.clone());
        }
        State::JournalPending => {
            return Err(Error::new(
                ErrorCode::JournalPending,
                "an operation was interrupted; run repair before installing",
            ))
        }
        other => {
            return Err(Error::new(
                ErrorCode::StateConflict,
                format!("VEXT MIDI is in state {}; run repair first", other.as_str()),
            ))
        }
    }

    let install_dir = layout.install_dir().to_path_buf();
    if let Some(parent) = install_dir.parent() {
        if !ctx.files.dir_exists(parent) {
            return Err(Error::new(
                ErrorCode::Io,
                format!("parent folder does not exist: {}", parent.display()),
            ));
        }
    }
    let version_dir = layout.version_dir(&version);
    if ctx.files.dir_exists(&version_dir) && !ctx.files.list_dir(&version_dir)?.is_empty() {
        return Err(Error::new(
            ErrorCode::StateConflict,
            format!("the version folder {} already exists; run repair", version_dir.display()),
        ));
    }
    // A folder that already exists must be owned by Administrators or SYSTEM:
    // a standard user who owns it could replace the driver after the install.
    if ctx.files.dir_exists(&install_dir) {
        require_admin_owned(ctx, &install_dir)?;
    }
    if ctx.files.dir_exists(&version_dir) {
        require_admin_owned(ctx, &version_dir)?;
    }

    let recorded64 = recorded(replaces.as_ref(), Arch::X64);
    let recorded32 = recorded(replaces.as_ref(), Arch::X86);
    let dll64 = layout.dll64_path(&version);
    let dll32 = layout.dll32_path(&version);
    let choice64 = choose_slot(ctx, RegView::Native64, &dll64, recorded64.as_ref())?;
    let choice32 = choose_slot(ctx, RegView::Wow32, &dll32, recorded32.as_ref())?;

    let plan = Plan {
        created_root: !ctx.files.dir_exists(&install_dir),
        install_dir: install_dir.clone(),
        version: version.clone(),
        version_dir,
        dll64,
        dll32,
        manifest_path: layout.manifest_path(),
        setup_copy: layout.setup_copy_path(),
        choice64,
        choice32,
    };
    describe(report, &plan, &payload, req.dry_run, ctx);

    if req.dry_run {
        return Ok(());
    }
    run_real(ctx, layout, &plan, &payload, replaces.as_ref(), report)
}

fn describe(report: &mut Report, plan: &Plan, payload: &Payload, dry: bool, ctx: &Context<'_>) {
    let prefix = if dry { "would " } else { "" };
    let mut push = |text: String| report.action(format!("{prefix}{text}"));
    if plan.created_root {
        push(format!("create folder {}", plan.install_dir.display()));
    }
    push(format!("create folder {}", plan.version_dir.display()));
    push(format!(
        "write {} (sha256 {})",
        plan.dll64.display(),
        payload.dll_sha256(Arch::X64)
    ));
    push(format!(
        "write {} (sha256 {})",
        plan.dll32.display(),
        payload.dll_sha256(Arch::X86)
    ));
    push(format!("write {}", plan.manifest_path.display()));
    if path_eq(&ctx.current_exe.to_string_lossy(), &plan.setup_copy) {
        push(format!("keep helper {} (already the running copy)", plan.setup_copy.display()));
    } else {
        push(format!("copy this helper to {}", plan.setup_copy.display()));
    }
    push("set ACL on both folders and the files: Administrators and SYSTEM full control, Users read and execute".into());
    push(slot_text("64-bit", &plan.choice64, &plan.dll64));
    push(slot_text("32-bit", &plan.choice32, &plan.dll32));
    push(format!(
        "write the installation record in HKLM\\SOFTWARE\\VEXT\\MIDI (version {})",
        plan.version
    ));
    push("write the Uninstall entry (last step of registration)".into());
    push("verify files, ACLs, both registry views and enumerate the port".into());
}

fn slot_text(view: &str, choice: &SlotChoice, dll: &Path) -> String {
    let reuse = if choice.reused { " (reusing VEXT's previous slot)" } else { "" };
    format!(
        "register Drivers32 {} in the {view} view -> {}{reuse}",
        choice.name,
        dll.display()
    )
}

fn same_content(insp: &Inspection, payload: &Payload) -> bool {
    insp.manifest.as_ref().is_some_and(|m| {
        eq_hex(m.sha256(Arch::X64), payload.dll_sha256(Arch::X64))
            && eq_hex(m.sha256(Arch::X86), payload.dll_sha256(Arch::X86))
    })
}

fn recorded(insp: Option<&Inspection>, arch: Arch) -> Option<RecordedSlot> {
    let insp = insp?;
    let (name, path) = match arch {
        Arch::X64 => (insp.slot64.as_ref()?, insp.dll64.as_ref()?),
        Arch::X86 => (insp.slot32.as_ref()?, insp.dll32.as_ref()?),
    };
    Some(RecordedSlot {
        index: slot_index(name)?,
        old_path: path.clone(),
    })
}

fn run_real(
    ctx: &Context<'_>,
    layout: &Layout,
    plan: &Plan,
    payload: &Payload,
    replaces: Option<&Inspection>,
    report: &mut Report,
) -> Result<()> {
    if plan.created_root {
        // ASSUMPTION: the install folder is created before the journal (the
        // journal lives inside it). A crash in this window leaves an empty
        // folder, which status reports as not installed.
        ctx.files.create_dir_all(&plan.install_dir)?;
        // The folder was absent at preflight. A standard user may have created it
        // in the meantime (ProgramData lets Users create folders), so check the owner.
        require_admin_owned(ctx, &plan.install_dir)?;
    }
    let mut journal = Journal::new(
        Operation::Install,
        JournalTarget {
            install_dir: plan.install_dir.to_string_lossy().into_owned(),
            version: Some(plan.version.clone()),
            slot64: Some(plan.choice64.name.clone()),
            slot32: Some(plan.choice32.name.clone()),
        },
        ctx.clock.now_unix(),
    );
    // The folder record is part of the very first journal write, so a crash
    // right after the folder was created is still recoverable.
    if plan.created_root {
        journal.steps.push(Step::CreatedDir {
            path: plan.install_dir.to_string_lossy().into_owned(),
        });
    }
    let mut writer = JournalWriter::new(ctx, layout.journal_path(), journal);
    if let Err(err) = transaction(ctx, &mut writer, plan, payload, report) {
        return Err(abort(ctx, &writer, plan, err));
    }
    finish(ctx, layout, &writer, replaces, report);
    Ok(())
}

/// The journaled steps. Returns only after the journal is committed.
fn transaction(
    ctx: &Context<'_>,
    w: &mut JournalWriter<'_>,
    plan: &Plan,
    payload: &Payload,
    report: &mut Report,
) -> Result<()> {
    w.save()?;
    w.create_dir_all(&plan.version_dir, true)?;
    require_admin_owned(ctx, &plan.version_dir)?;
    w.write_new_file(&plan.dll64, payload.dll(Arch::X64))?;
    w.write_new_file(&plan.dll32, payload.dll(Arch::X86))?;
    w.write_file_replacing(&plan.manifest_path, &payload.manifest_bytes)?;
    if !path_eq(&ctx.current_exe.to_string_lossy(), &plan.setup_copy) {
        let helper = ctx.files.read_file(&ctx.current_exe)?;
        w.write_file_replacing(&plan.setup_copy, &helper)?;
    }

    for dir in [&plan.install_dir, &plan.version_dir] {
        ctx.files.set_acl(dir)?;
    }
    for file in [&plan.dll64, &plan.dll32, &plan.manifest_path, &plan.setup_copy] {
        ctx.files.set_acl(file)?;
    }
    verify_files(ctx, plan, payload)?;

    w.write_value(RegKey::Drivers32, RegView::Native64, &plan.choice64.name, &path_text(&plan.dll64))?;
    w.write_value(RegKey::Drivers32, RegView::Wow32, &plan.choice32.name, &path_text(&plan.dll32))?;
    let mut expected = Vec::new();
    expected.push((RegKey::Drivers32, RegView::Native64, plan.choice64.name.clone(), path_text(&plan.dll64)));
    expected.push((RegKey::Drivers32, RegView::Wow32, plan.choice32.name.clone(), path_text(&plan.dll32)));
    for (name, value) in app_state_values(plan, payload) {
        w.write_value(RegKey::AppState, RegView::Native64, name, &value)?;
        expected.push((RegKey::AppState, RegView::Native64, name.to_string(), value));
    }
    for (name, value) in uninstall_values(plan) {
        w.write_value(RegKey::UninstallEntry, RegView::Native64, name, &value)?;
        expected.push((RegKey::UninstallEntry, RegView::Native64, name.to_string(), value));
    }
    verify_registry(ctx, &expected)?;

    match ctx.probe.probe() {
        Ok(ports) if ports.contains(PORT_NAME) => {
            report.action(format!("port {PORT_NAME} is enumerated by a fresh WinMM probe"));
        }
        Ok(_) => report.warn(format!(
            "port {PORT_NAME} is not visible to the probe yet; processes started after this install should see it"
        )),
        Err(err) => report.warn(format!("could not enumerate ports: {err}")),
    }
    w.journal.commit(ctx.files, &w.path)?;
    Ok(())
}

fn path_text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// Refuses an existing folder that a non-administrator owns.
fn require_admin_owned(ctx: &Context<'_>, path: &Path) -> Result<()> {
    let owner = ctx.files.owner_sid(path)?;
    if owner == ADMINISTRATORS_SID || owner == SYSTEM_SID {
        return Ok(());
    }
    Err(Error::new(
        ErrorCode::StateConflict,
        format!(
            "the folder {} already exists and is not owned by Administrators; remove it and run again",
            path.display()
        ),
    )
    .with_detail(format!("owner {owner}")))
}

fn app_state_values(plan: &Plan, payload: &Payload) -> Vec<(&'static str, String)> {
    vec![
        ("InstallDir", path_text(&plan.install_dir)),
        ("Version", plan.version.clone()),
        ("Slot64", plan.choice64.name.clone()),
        ("Slot32", plan.choice32.name.clone()),
        ("Sha256_64", payload.dll_sha256(Arch::X64).to_string()),
        ("Sha256_32", payload.dll_sha256(Arch::X86).to_string()),
        // Last: status treats the record as complete only with Installed=1.
        ("Installed", "1".to_string()),
    ]
}

fn uninstall_values(plan: &Plan) -> Vec<(&'static str, String)> {
    vec![
        ("DisplayName", UNINSTALL_DISPLAY_NAME.to_string()),
        ("DisplayVersion", plan.version.clone()),
        ("Publisher", PUBLISHER.to_string()),
        ("UninstallString", format!("\"{}\" uninstall", plan.setup_copy.display())),
    ]
}

fn verify_files(ctx: &Context<'_>, plan: &Plan, payload: &Payload) -> Result<()> {
    let checks = [
        (&plan.dll64, payload.dll_sha256(Arch::X64).to_string()),
        (&plan.dll32, payload.dll_sha256(Arch::X86).to_string()),
        (&plan.manifest_path, sha256_hex(&payload.manifest_bytes)),
    ];
    for (path, expected) in checks {
        let bytes = ctx.files.read_file(path)?;
        let actual = sha256_hex(&bytes);
        if !eq_hex(&actual, &expected) {
            return Err(Error::new(
                ErrorCode::Io,
                format!("the file on disk does not match the payload: {}", path.display()),
            )
            .with_detail(format!("expected {expected}, got {actual}")));
        }
    }
    let acl_paths = [
        &plan.install_dir,
        &plan.version_dir,
        &plan.dll64,
        &plan.dll32,
        &plan.manifest_path,
        &plan.setup_copy,
    ];
    for path in acl_paths {
        if !ctx.files.verify_acl(path)? {
            return Err(Error::new(
                ErrorCode::Io,
                format!("the ACL on {} is not the required one", path.display()),
            ));
        }
    }
    Ok(())
}

fn verify_registry(ctx: &Context<'_>, expected: &[(RegKey, RegView, String, String)]) -> Result<()> {
    for (key, view, name, value) in expected {
        let actual = ctx.registry.read(*key, *view, name)?;
        if actual.as_deref() != Some(value.as_str()) {
            return Err(Error::new(
                ErrorCode::Registry,
                format!("registry verification failed for {}/{}", key.label(), name),
            )
            .with_detail(format!("expected {value:?}, found {actual:?}")));
        }
    }
    Ok(())
}

/// Replays the journal backwards and removes it. Returns the error to report.
fn abort(ctx: &Context<'_>, w: &JournalWriter<'_>, plan: &Plan, err: Error) -> Error {
    match rollback(ctx, &w.journal) {
        Ok(()) => {
            let _ = Journal::remove(ctx.files, &w.path);
            if plan.created_root && ctx.files.dir_exists(&plan.install_dir) {
                if let Ok(children) = ctx.files.list_dir(&plan.install_dir) {
                    if children.is_empty() {
                        let _ = ctx.files.remove_dir(&plan.install_dir);
                    }
                }
            }
            err
        }
        Err(rb) => err.with_detail(format!(
            "rollback did not complete, so the journal was kept for repair: {}",
            rb.detail.unwrap_or(rb.message)
        )),
    }
}

/// After the commit point. Failures here are warnings: the installation is
/// complete and `repair` can clean up whatever is left.
fn finish(
    ctx: &Context<'_>,
    layout: &Layout,
    w: &JournalWriter<'_>,
    replaces: Option<&Inspection>,
    report: &mut Report,
) {
    report.restart_apps_required = true;
    if let Some(old_version) = replaces.and_then(|old| old.version.clone()) {
        let old_dir = layout.version_dir(&old_version);
        match crate::uninstall::cleanup_version_dir(ctx, &old_dir, None) {
            Ok(outcome) => {
                report.add_processes(&outcome.processes);
                report.pending_cleanup |= outcome.pending;
                report.action(format!("removed the old version folder {old_version}"));
            }
            Err(err) => report.warn(format!("old version {old_version} was not removed: {err}")),
        }
    }
    for step in &w.journal.steps {
        if let Step::BackedUpFile { backup, .. } = step {
            let backup = PathBuf::from(backup);
            if ctx.files.file_exists(&backup) {
                if let Err(err) = ctx.files.remove_file(&backup) {
                    report.warn(format!("could not delete backup {}: {err}", backup.display()));
                }
            }
        }
    }
    if let Err(err) = Journal::remove(ctx.files, &w.path) {
        report.warn(format!("could not delete the journal: {err}"));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fake::{FakeEnv, FAKE_USER_SID};
    use crate::testutil::*;
    use crate::traits::Files;

    fn run_install(env: &FakeEnv, dir: &Path, force: bool) -> Report {
        let ctx = env.context();
        install(&ctx, &layout(), &InstallRequest { payload_dir: dir, dry_run: false, force })
    }

    fn drivers(env: &FakeEnv, view: RegView) -> Vec<(String, String)> {
        env.snapshot()
            .registry
            .get(&(RegKey::Drivers32, view))
            .map(|m| m.iter().map(|(k, v)| (k.clone(), v.clone())).collect())
            .unwrap_or_default()
    }

    #[test]
    fn fresh_install_registers_both_views_and_reports_installed_ok() {
        let env = fixture();
        let report = run_install(&env, &payload_dir(), false);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.state, State::InstalledOk);
        assert!(report.restart_apps_required);
        let lay = layout();
        let v64 = lay.dll64_path(VERSION).to_string_lossy().into_owned();
        let v32 = lay.dll32_path(VERSION).to_string_lossy().into_owned();
        assert!(drivers(&env, RegView::Native64).contains(&("midi".into(), v64.clone())));
        assert!(drivers(&env, RegView::Wow32).contains(&("midi".into(), v32.clone())));
        assert!(env.snapshot().acl.contains(&lay.install_dir().to_string_lossy().to_lowercase()));
        assert!(!env.file_exists(&lay.journal_path()), "journal removed on commit");
    }

    #[test]
    fn reinstalling_the_same_payload_is_a_no_op() {
        let env = fixture();
        assert!(run_install(&env, &payload_dir(), false).ok);
        let before = env.snapshot();
        let report = run_install(&env, &payload_dir(), false);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.state, State::InstalledOk);
        assert!(report.actions.iter().any(|a| a.contains("nothing to do")));
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn fault_at_every_step_rolls_back_to_the_exact_initial_state() {
        // Measure how many mutations a clean install performs, and find the
        // commit point: the journal write that marks the transaction committed.
        let probe = fixture();
        assert!(run_install(&probe, &payload_dir(), false).ok);
        let total = probe.tick_count();
        assert!(total > 20, "expected many journaled steps, got {total}");
        let commit = probe
            .ops()
            .iter()
            .filter(|op| op.contains("files.write") && op.contains("install.journal"))
            .last()
            .and_then(|op| op.split(':').next()?.parse::<u32>().ok())
            .expect("commit write is logged");

        // Faults after the commit point are warnings, not failures: the install
        // is complete. They must leave a fully installed machine.
        for step in (commit + 1)..=total {
            let env = fixture();
            env.set_fault(Some(step));
            let report = run_install(&env, &payload_dir(), false);
            assert!(report.ok, "post-commit step {step}: {:?}", report.error);
            // Only a failed journal deletion may leave a state behind; it is a
            // committed journal, which repair removes.
            match report.state {
                State::InstalledOk => {}
                State::JournalPending => assert!(
                    env.snapshot().files.contains_key(&layout().journal_path().to_string_lossy().to_lowercase()),
                    "post-commit step {step}: journal_pending without a journal"
                ),
                other => panic!("post-commit step {step}: unexpected state {other:?}"),
            }
        }

        for step in 1..=commit {
            let env = fixture();
            let initial = env.snapshot();
            env.set_fault(Some(step));
            let report = run_install(&env, &payload_dir(), false);
            assert!(!report.ok, "step {step}: install must fail");
            assert_eq!(
                report.error.as_ref().map(|e| e.code),
                Some(ErrorCode::FaultInjected),
                "step {step}: wrong failure {:?}",
                report.error
            );
            env.set_fault(None);
            assert_eq!(
                env.snapshot(),
                initial,
                "step {step}: state after rollback differs from the initial state"
            );
            assert_eq!(report.state, State::NotInstalled, "step {step}");
        }
    }

    #[test]
    fn dry_run_never_mutates_the_fakes() {
        let env = fixture();
        let before = env.snapshot();
        let ctx = env.context();
        let report = install(
            &ctx,
            &layout(),
            &InstallRequest { payload_dir: &payload_dir(), dry_run: true, force: false },
        );
        assert!(report.ok, "{:?}", report.error);
        assert!(report.actions.iter().all(|a| a.starts_with("would ")));
        assert!(!report.actions.is_empty());
        assert_eq!(env.tick_count(), 0, "dry run performed a mutation");
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn install_requires_elevation_unless_dry_run() {
        let mut env = fixture();
        env.elevated = false;
        let report = run_install(&env, &payload_dir(), false);
        assert_eq!(report.error.map(|e| e.code), Some(ErrorCode::NotElevated));
        let dry = {
            let ctx = env.context();
            install(&ctx, &layout(), &InstallRequest { payload_dir: &payload_dir(), dry_run: true, force: false })
        };
        assert!(dry.ok);
    }

    #[test]
    fn slots_are_chosen_per_view_around_gaps_and_foreign_entries() {
        let env = fixture();
        // 64-bit: midi and midi1 foreign, midi2 free (gap ahead of midi3).
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi", r"C:\Windows\system32\wdmaud.drv");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi1", r"C:\Windows\system32\wdmaud2.drv");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi3", r"C:\Other\x.dll");
        // 32-bit: only midi taken.
        env.set_value(RegKey::Drivers32, RegView::Wow32, "midi", r"C:\Windows\SysWOW64\wdmaud.drv");
        let report = run_install(&env, &payload_dir(), false);
        assert!(report.ok, "{:?}", report.error);
        let v64 = layout().dll64_path(VERSION).to_string_lossy().into_owned();
        let v32 = layout().dll32_path(VERSION).to_string_lossy().into_owned();
        assert!(drivers(&env, RegView::Native64).contains(&("midi2".into(), v64)));
        assert!(drivers(&env, RegView::Wow32).contains(&("midi1".into(), v32)));
        // Foreign entries untouched.
        assert!(drivers(&env, RegView::Native64).contains(&("midi3".into(), r"C:\Other\x.dll".into())));
        assert!(drivers(&env, RegView::Wow32).contains(&("midi".into(), r"C:\Windows\SysWOW64\wdmaud.drv".into())));
    }

    #[test]
    fn full_slot_table_refuses_before_anything_is_written() {
        let env = fixture();
        for name in crate::slots::SLOT_NAMES {
            env.set_value(RegKey::Drivers32, RegView::Wow32, name, r"C:\Foreign\d.dll");
        }
        let before = env.snapshot();
        let report = run_install(&env, &payload_dir(), false);
        assert_eq!(report.error.as_ref().map(|e| e.code), Some(ErrorCode::SlotUnavailable));
        assert_eq!(report.error.as_ref().map(|e| e.exit_code()), Some(5));
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn refuses_while_a_journal_is_pending() {
        let env = fixture();
        env.add_file(&layout().journal_path(), b"{}");
        let report = run_install(&env, &payload_dir(), false);
        assert!(!report.ok);
        assert_eq!(report.error.map(|e| e.exit_code()), Some(6));
    }

    #[test]
    fn refuses_over_orphan_files_and_points_to_repair() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        env.delete_value_raw(RegKey::AppState, RegView::Native64, "Installed");
        let report = run_install(&env, &payload_dir(), false);
        assert_eq!(report.error.map(|e| e.code), Some(ErrorCode::StateConflict));
    }

    #[test]
    fn same_version_with_different_files_is_refused() {
        let env = fixture();
        assert!(run_install(&env, &payload_dir(), false).ok);
        let dir = payload_dir_v2();
        env.add_dir(&dir);
        env.add_file(&dir.join("manifest.json"), &manifest(VERSION, DLL64_V2, DLL32_V2).to_json());
        env.add_file(&dir.join("vextmidi64.dll"), DLL64_V2);
        env.add_file(&dir.join("vextmidi32.dll"), DLL32_V2);
        let report = run_install(&env, &dir, false);
        assert_eq!(report.error.map(|e| e.code), Some(ErrorCode::SameVersionConflict));
    }

    #[test]
    fn upgrade_switches_the_slot_in_place_and_removes_the_old_folder() {
        let env = fixture_v2();
        // Install 1.0.0 from payload_dir, then upgrade to 1.1.0 from payload_dir_v2.
        assert!(run_install(&env, &payload_dir(), false).ok);
        let slot_before = drivers(&env, RegView::Native64);
        let report = run_install(&env, &payload_dir_v2(), false);
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.state, State::InstalledOk);
        assert!(report.actions.iter().any(|a| a.contains("upgrading")));
        assert_eq!(drivers(&env, RegView::Native64).len(), slot_before.len(), "no slot added or renumbered");
        let lay = layout();
        let new64 = lay.dll64_path("1.1.0").to_string_lossy().into_owned();
        assert!(drivers(&env, RegView::Native64).contains(&("midi".into(), new64)));
        assert!(!env.dir_exists(&lay.version_dir(VERSION)), "old folder removed when nothing loaded it");
        assert!(env.snapshot().files.keys().all(|k| !k.contains("vextbak")));
    }

    #[test]
    fn upgrade_with_a_loaded_old_dll_defers_cleanup_and_lists_the_process() {
        let env = fixture_v2();
        assert!(run_install(&env, &payload_dir(), false).ok);
        let old64 = layout().dll64_path(VERSION);
        add_loaded_process(&env, 4242, "FL64.exe", &old64);
        let report = run_install(&env, &payload_dir_v2(), false);
        assert!(report.ok, "{:?}", report.error);
        assert!(report.pending_cleanup);
        assert!(report.restart_apps_required);
        assert_eq!(report.processes.len(), 1);
        assert_eq!(report.processes[0].name, "FL64.exe");
        assert!(env.snapshot().scheduled_deletes.contains(&old64.to_string_lossy().to_lowercase()));
    }

    #[test]
    fn downgrade_is_refused_unless_forced() {
        let env = fixture_v2();
        assert!(run_install(&env, &payload_dir_v2(), false).ok);
        let refused = run_install(&env, &payload_dir(), false);
        assert_eq!(refused.error.map(|e| e.code), Some(ErrorCode::DowngradeRefused));
        let forced = run_install(&env, &payload_dir(), true);
        assert!(forced.ok, "{:?}", forced.error);
        assert!(forced.warnings.iter().any(|w| w.contains("downgrading")));
        assert_eq!(forced.state, State::InstalledOk);
    }

    #[test]
    fn tampered_payload_is_rejected_before_any_change() {
        let env = fixture();
        env.add_file(&payload_dir().join("vextmidi64.dll"), b"tampered");
        let before = env.snapshot();
        let report = run_install(&env, &payload_dir(), false);
        assert_eq!(report.error.map(|e| e.code), Some(ErrorCode::PayloadHashMismatch));
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn copies_the_helper_into_the_install_folder() {
        let env = fixture();
        assert!(run_install(&env, &payload_dir(), false).ok);
        let copy = layout().setup_copy_path();
        assert_eq!(env.read_file(&copy).unwrap(), SETUP);
        assert!(env.verify_acl(&copy).unwrap());
    }

    #[test]
    fn a_registered_path_with_a_space_is_refused_before_anything_changes() {
        // The fake ProgramData root "C:\Program Data" would put a space into the
        // Drivers32 value; WinMM would then never load the driver.
        let env = fixture();
        let spaced = Layout::new(PathBuf::from(r"C:\Program Data\VEXTMIDI"));
        let before = env.snapshot();
        let ctx = env.context();
        for dry_run in [false, true] {
            let report = install(
                &ctx,
                &spaced,
                &InstallRequest { payload_dir: &payload_dir(), dry_run, force: false },
            );
            assert!(!report.ok, "dry_run={dry_run}");
            assert_eq!(report.error.as_ref().map(|e| e.code), Some(ErrorCode::PathContainsWhitespace));
            assert_eq!(report.error.as_ref().map(|e| e.exit_code()), Some(8));
            assert_eq!(env.snapshot(), before, "dry_run={dry_run}: fakes were changed");
            assert_eq!(env.tick_count(), 0, "dry_run={dry_run}: a mutation ran");
        }
    }

    #[test]
    fn install_creates_the_root_under_programdata_with_an_admin_owner() {
        let env = fixture();
        let report = run_install(&env, &payload_dir(), false);
        assert!(report.ok, "{:?}", report.error);
        let root = layout().install_dir().to_path_buf();
        assert!(root.starts_with(r"C:\ProgramData"));
        assert!(!root.to_string_lossy().contains(' '));
        assert_eq!(env.owner_sid(&root).unwrap(), ADMINISTRATORS_SID);
        assert_eq!(env.owner_sid(&layout().version_dir(VERSION)).unwrap(), ADMINISTRATORS_SID);
        assert!(env.verify_acl(&layout().dll64_path(VERSION)).unwrap());
    }

    #[test]
    fn an_existing_root_owned_by_a_standard_user_is_refused() {
        let env = fixture();
        env.add_dir(&layout().install_dir());
        env.set_owner(&layout().install_dir(), FAKE_USER_SID);
        let before = env.snapshot();
        let report = run_install(&env, &payload_dir(), false);
        assert_eq!(report.error.map(|e| e.code), Some(ErrorCode::StateConflict));
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn a_legacy_program_files_install_is_refused_with_the_uninstall_hint() {
        let env = fixture();
        let legacy = legacy_install_dir();
        env.add_dir(&program_data());
        seed_registered_in(&env, &Layout::new(legacy.clone()), VERSION, DLL64, DLL32);
        let before = env.snapshot();
        let report = run_install(&env, &payload_dir(), false);
        let err = report.error.expect("install must refuse");
        assert_eq!(err.code, ErrorCode::StateConflict);
        assert!(err.message.contains("run uninstall first"), "{}", err.message);
        assert!(err.message.contains(&legacy.display().to_string()), "{}", err.message);
        assert_eq!(env.snapshot(), before);
    }
}
