//! Repair: journal recovery (F5 step 6) and the orphan states of F6.
//!
//! * An interrupted install is rolled back (never rolled forward: a half-staged
//!   payload is not trusted).
//! * An interrupted uninstall is rolled forward, because its file deletions
//!   cannot be undone.
//! * `broken_missing_file`, `unregistered`, `tampered` and `slot_conflict` are
//!   repaired by removing the damaged installation (forced) and installing the
//!   payload given with `--payload`. Without a payload nothing is changed.
//!   Repair never invents the driver files itself.
//! * `installed_ok` with `--payload` is handed to the install policy (identical
//!   content is a no-op, a newer version is an upgrade, an older one needs
//!   `--force`).

use std::path::Path;

use crate::error::{Error, ErrorCode, Result};
use crate::install::{install, refresh_state, InstallRequest};
use crate::journal::{rollback, Journal, JournalWriter, Operation, Phase};
use crate::layout::Layout;
use crate::manifest::load_payload;
use crate::report::Report;
use crate::status::{inspect, State};
use crate::traits::Context;
use crate::uninstall::{self, UninstallRequest};

pub struct RepairRequest<'a> {
    pub payload_dir: Option<&'a Path>,
    pub dry_run: bool,
    pub force: bool,
}

pub fn repair(ctx: &Context<'_>, layout: &Layout, req: &RepairRequest<'_>) -> Report {
    let mut report = match repair_inner(ctx, layout, req) {
        Ok(report) => report,
        Err(err) => Report::new(State::JournalPending).failed(err),
    };
    refresh_state(ctx, layout, &mut report);
    report
}

fn repair_inner(ctx: &Context<'_>, layout: &Layout, req: &RepairRequest<'_>) -> Result<Report> {
    ctx.require_elevation(req.dry_run)?;

    if let Some(journal) = Journal::load(ctx.files, &layout.journal_path())? {
        return resume_journal(ctx, layout, journal, req.dry_run);
    }

    let mut report = Report::new(State::NotInstalled);
    if !req.dry_run {
        remove_empty_install_dir(ctx, layout, &mut report)?;
    }
    let insp = inspect(ctx, layout)?;
    match insp.state {
        State::NotInstalled => {
            report.action("nothing to repair: VEXT MIDI is not installed");
            Ok(report)
        }
        State::InstalledOk => match req.payload_dir {
            None => {
                report.action("nothing to repair: the installation is consistent");
                Ok(report)
            }
            Some(dir) => Ok(install(
                ctx,
                layout,
                &InstallRequest {
                    payload_dir: dir,
                    dry_run: req.dry_run,
                    force: req.force,
                },
            )),
        },
        State::JournalPending => Err(Error::new(
            ErrorCode::JournalPending,
            "an operation was interrupted; the journal could not be read",
        )),
        damaged => {
            let Some(dir) = req.payload_dir else {
                return Err(Error::new(
                    ErrorCode::InvalidArguments,
                    format!(
                        "state {} needs the driver files to be restored: pass --payload <dir>",
                        damaged.as_str()
                    ),
                )
                .with_detail(insp.detail));
            };
            // A bad payload is rejected before anything is removed.
            load_payload(ctx, dir)?;
            let prefix = if req.dry_run { "would " } else { "" };
            report.action(format!(
                "{prefix}remove the damaged installation ({}) and reinstall it from the payload",
                damaged.as_str()
            ));
            report.warn(insp.detail.clone());
            if req.dry_run {
                return Ok(report);
            }
            let removed = uninstall::uninstall(ctx, layout, &UninstallRequest { dry_run: false, force: true });
            if !removed.ok || removed.pending_cleanup {
                let mut out = report;
                out.absorb(removed);
                if out.ok {
                    out.warn("some files are still loaded by a running app; close it, reboot, then run repair again".to_string());
                }
                return Ok(out);
            }
            let installed = install(
                ctx,
                layout,
                &InstallRequest {
                    payload_dir: dir,
                    dry_run: false,
                    force: req.force,
                },
            );
            let mut combined = removed;
            combined.absorb(installed);
            Ok(combined)
        }
    }
}

/// An empty install folder holds nothing of VEXT. It is what a crash between
/// "create folder" and "write journal", or a failed final cleanup, leaves.
fn remove_empty_install_dir(ctx: &Context<'_>, layout: &Layout, report: &mut Report) -> Result<()> {
    let dir = layout.install_dir();
    if ctx.files.dir_exists(dir) && ctx.files.list_dir(dir)?.is_empty() {
        ctx.files.remove_dir(dir)?;
        report.action(format!("removed the empty folder {}", dir.display()));
    }
    Ok(())
}

/// Completes or rolls back an interrupted operation.
fn resume_journal(
    ctx: &Context<'_>,
    layout: &Layout,
    journal: Journal,
    dry: bool,
) -> Result<Report> {
    let mut report = Report::new(State::JournalPending);
    let path = layout.journal_path();
    match (journal.operation, journal.phase) {
        (Operation::Install, Phase::Committed) => {
            report.action("the install had already committed; removing the leftover journal");
            if dry {
                report.actions.iter_mut().for_each(|a| *a = format!("would {a}"));
                return Ok(report);
            }
            remove_backups(ctx, &journal, &mut report);
            Journal::remove(ctx.files, &path)?;
        }
        (Operation::Install, Phase::InProgress) => {
            if dry {
                report.action("would roll back the interrupted install");
                return Ok(report);
            }
            rollback(ctx, &journal)?;
            Journal::remove(ctx.files, &path)?;
            report.action("rolled back the interrupted install");
        }
        (Operation::Uninstall, Phase::Committed) => {
            if dry {
                report.action("would remove the leftover journal of a finished uninstall");
                return Ok(report);
            }
            Journal::remove(ctx.files, &path)?;
            report.action("removed the leftover journal of a finished uninstall");
        }
        (Operation::Uninstall, Phase::InProgress) => {
            if dry {
                report.action("would finish the interrupted uninstall");
                return Ok(report);
            }
            let mut writer = JournalWriter::new(ctx, path, journal);
            uninstall::resume(ctx, &mut writer, &mut report)?;
            report.action("finished the interrupted uninstall");
        }
    }
    if !dry {
        remove_empty_install_dir(ctx, layout, &mut report)?;
    }
    report.detail = Some("journal recovered".into());
    Ok(report)
}

fn remove_backups(ctx: &Context<'_>, journal: &Journal, report: &mut Report) {
    for step in &journal.steps {
        if let crate::journal::Step::BackedUpFile { backup, .. } = step {
            let backup = std::path::PathBuf::from(backup);
            if ctx.files.file_exists(&backup) {
                if let Err(err) = ctx.files.remove_file(&backup) {
                    report.warn(format!("could not delete backup {}: {err}", backup.display()));
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fake::FakeEnv;
    use crate::install::InstallRequest;
    use crate::journal::{JournalTarget, Operation, Phase};
    use std::path::PathBuf;
    use crate::testutil::*;
    use crate::traits::{Files, RegKey, RegView, Registry};

    fn install_fixture() -> FakeEnv {
        let env = fixture();
        let ctx = env.context();
        let r = install(&ctx, &layout(), &InstallRequest { payload_dir: &payload_dir(), dry_run: false, force: false });
        assert!(r.ok, "{:?}", r.error);
        env
    }

    fn run_repair(env: &FakeEnv, payload: Option<PathBuf>, dry: bool, force: bool) -> Report {
        let ctx = env.context();
        repair(&ctx, &layout(), &RepairRequest { payload_dir: payload.as_deref(), dry_run: dry, force })
    }

    fn state_of(env: &FakeEnv) -> State {
        inspect(&env.context(), &layout()).unwrap().state
    }

    fn recorded(env: &FakeEnv, name: &str) -> Option<String> {
        env.read(RegKey::AppState, RegView::Native64, name).unwrap()
    }

    /// Index of the last journal write in the operation log: the commit point.
    fn commit_tick(env: &FakeEnv) -> u32 {
        env.ops()
            .iter()
            .filter(|op| op.contains("files.write") && op.contains("install.journal"))
            .last()
            .and_then(|op| op.split(':').next()?.parse::<u32>().ok())
            .expect("commit write is logged")
    }

    #[test]
    fn crash_during_install_is_rolled_back_by_repair_at_every_step() {
        let probe = fixture();
        let ctx = probe.context();
        assert!(install(&ctx, &layout(), &InstallRequest { payload_dir: &payload_dir(), dry_run: false, force: false }).ok);
        let commit = commit_tick(&probe);

        for step in 1..=commit {
            let env = fixture();
            let initial = env.snapshot();
            env.set_fault_sticky(step);
            let ctx = env.context();
            let failed = install(&ctx, &layout(), &InstallRequest { payload_dir: &payload_dir(), dry_run: false, force: false });
            assert!(!failed.ok, "step {step}");
            if env.file_exists(&layout().journal_path()) {
                assert_eq!(failed.state, State::JournalPending, "step {step}: journal must be kept");
            }
            env.set_fault(None);
            let fixed = run_repair(&env, None, false, false);
            assert!(fixed.ok, "step {step}: {:?}", fixed.error);
            assert_eq!(env.snapshot(), initial, "step {step}: repair must restore the initial state");
            assert_eq!(fixed.state, State::NotInstalled, "step {step}");
        }
    }

    #[test]
    fn crash_during_uninstall_converges_to_installed_or_removed_after_repair() {
        let probe = install_fixture();
        probe.set_fault(Some(u32::MAX));
        let ctx = probe.context();
        assert!(uninstall::uninstall(&ctx, &layout(), &UninstallRequest { dry_run: false, force: false }).ok);
        let total = probe.tick_count();
        assert!(total > 5, "uninstall performed {total} mutations");

        for step in 1..=total {
            let env = install_fixture();
            let installed = env.snapshot();
            env.set_fault_sticky(step);
            let ctx = env.context();
            let _ = uninstall::uninstall(&ctx, &layout(), &UninstallRequest { dry_run: false, force: false });
            env.set_fault(None);
            let fixed = run_repair(&env, None, false, false);
            assert!(fixed.ok, "step {step}: {:?}", fixed.error);
            match fixed.state {
                State::InstalledOk => assert_eq!(env.snapshot(), installed, "step {step}: rolled back"),
                State::NotInstalled => {
                    assert!(
                        !env.dir_exists(&layout().install_dir()),
                        "step {step}: folder left behind: {:?} files={:?}",
                        env.snapshot().dirs,
                        env.snapshot().files.keys().collect::<Vec<_>>()
                    );
                    assert!(!env.file_exists(&layout().journal_path()), "step {step}");
                }
                other => panic!("step {step}: repair ended in {other:?}"),
            }
        }
    }

    #[test]
    fn committed_leftover_journal_is_removed_by_repair() {
        let env = install_fixture();
        let mut journal = crate::journal::Journal::new(
            Operation::Install,
            JournalTarget {
                install_dir: layout().install_dir().to_string_lossy().into_owned(),
                version: Some(VERSION.into()),
                slot64: Some("midi".into()),
                slot32: Some("midi".into()),
            },
            1,
        );
        journal.phase = Phase::Committed;
        journal.save(&env, &layout().journal_path()).unwrap();
        assert_eq!(state_of(&env), State::JournalPending);
        let r = run_repair(&env, None, false, false);
        assert!(r.ok, "{:?}", r.error);
        assert_eq!(r.state, State::InstalledOk);
        assert!(!env.file_exists(&layout().journal_path()));
    }

    #[test]
    fn broken_missing_file_needs_a_payload_and_is_then_reinstalled() {
        let env = install_fixture();
        env.remove_file(&layout().dll64_path(VERSION)).unwrap();
        assert_eq!(state_of(&env), State::BrokenMissingFile);
        let before = env.snapshot();
        let refused = run_repair(&env, None, false, false);
        assert_eq!(refused.error.as_ref().map(|e| e.exit_code()), Some(2));
        assert_eq!(env.snapshot(), before, "no payload, no change");

        let fixed = run_repair(&env, Some(payload_dir()), false, false);
        assert!(fixed.ok, "{:?}", fixed.error);
        assert_eq!(fixed.state, State::InstalledOk);
        assert_eq!(env.read_file(&layout().dll64_path(VERSION)).unwrap(), DLL64);
    }

    #[test]
    fn tampered_driver_is_detected_and_replaced_from_the_payload() {
        let env = install_fixture();
        env.add_file(&layout().dll64_path(VERSION), b"modified by someone");
        assert_eq!(state_of(&env), State::Tampered);
        let fixed = run_repair(&env, Some(payload_dir()), false, false);
        assert!(fixed.ok, "{:?}", fixed.error);
        assert_eq!(fixed.state, State::InstalledOk);
        assert_eq!(env.read_file(&layout().dll64_path(VERSION)).unwrap(), DLL64);
    }

    #[test]
    fn unregistered_files_are_reregistered_and_the_orphan_entry_is_cleaned() {
        let env = install_fixture();
        env.delete_tree(RegKey::AppState, RegView::Native64).unwrap();
        assert_eq!(state_of(&env), State::Unregistered);
        let fixed = run_repair(&env, Some(payload_dir()), false, false);
        assert!(fixed.ok, "{:?}", fixed.error);
        assert_eq!(fixed.state, State::InstalledOk);
        assert_eq!(recorded(&env, "Version").as_deref(), Some(VERSION));
    }

    #[test]
    fn slot_conflict_gets_a_new_slot_and_the_foreign_entry_survives() {
        let env = install_fixture();
        let slot = recorded(&env, "Slot64").unwrap();
        env.set_value(RegKey::Drivers32, RegView::Native64, &slot, r"C:\Other\theirs.dll");
        assert_eq!(state_of(&env), State::SlotConflict);
        let fixed = run_repair(&env, Some(payload_dir()), false, false);
        assert!(fixed.ok, "{:?}", fixed.error);
        assert_eq!(fixed.state, State::InstalledOk);
        assert_eq!(
            env.read(RegKey::Drivers32, RegView::Native64, &slot).unwrap().as_deref(),
            Some(r"C:\Other\theirs.dll"),
            "the foreign entry is never overwritten"
        );
        assert_ne!(recorded(&env, "Slot64").as_deref(), Some(slot.as_str()));
    }

    #[test]
    fn repair_dry_run_changes_nothing() {
        let env = install_fixture();
        env.remove_file(&layout().dll32_path(VERSION)).unwrap();
        let before = env.snapshot();
        let ticks = env.tick_count();
        let r = run_repair(&env, Some(payload_dir()), true, false);
        assert!(r.ok, "{:?}", r.error);
        assert!(r.actions.iter().all(|a| a.contains("would")));
        assert_eq!(env.tick_count(), ticks);
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn repair_of_a_healthy_install_is_a_no_op() {
        let env = install_fixture();
        let before = env.snapshot();
        let r = run_repair(&env, None, false, false);
        assert!(r.ok);
        assert_eq!(r.state, State::InstalledOk);
        assert_eq!(env.snapshot(), before);
    }
}
