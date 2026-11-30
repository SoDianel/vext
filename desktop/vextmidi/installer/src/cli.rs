//! Command line of `vextmidi-setup.exe`.
//!
//! ```text
//! vextmidi-setup status [--json]
//! vextmidi-setup install --payload <dir> [--json] [--dry-run] [--force]
//! vextmidi-setup uninstall [--json] [--dry-run] [--force]
//! vextmidi-setup repair [--payload <dir>] [--json] [--dry-run] [--force]
//! ```
//!
//! * `status` is read-only and never elevates.
//! * `install`, `uninstall` and `repair` never elevate with `--dry-run` (they
//!   only read). Without `--dry-run` they change HKLM and the ProgramData install folder. When the
//!   process is not elevated it prints the consent note, asks Windows for
//!   administrator consent (UAC) by re-launching itself elevated with the same
//!   arguments, waits for it, and relays its report and exit code. Cancelling UAC
//!   gives exit code 3 with error code `elevation_denied`. An elevated process
//!   never re-launches.
//! * The elevated child writes its report to a result file the parent created.
//!   The child accepts that file only under **its own** temp directory (its own
//!   environment, never a command-line value) and only when the file is owned by
//!   the elevated token's user. If the child refuses (for example, it runs under a
//!   different administrator account, so the file is not in its temp directory or
//!   not owned by it), it writes nothing, still performs the command, and returns
//!   its exit code; the parent then prints `completed with exit code N; run
//!   status for details` and exits with N (JSON: the same message in `detail`).
//! * `--force`: install/repair may downgrade; uninstall also removes VEXT
//!   Drivers32 entries that point into the install folder without being
//!   recorded (and clears a damaged record). Foreign entries are never removed.
//! * `--payload <dir>` must contain `manifest.json`, `vextmidi64.dll` and
//!   `vextmidi32.dll`; every hash is checked before anything changes.
//!
//! Output: human text by default; with `--json` exactly one JSON object on
//! stdout (schema in [`crate::report`]). Usage errors go to stderr (or to the
//! JSON object with `--json`). The consent note goes to stderr in text mode and
//! into `actions` in JSON mode.
//!
//! Exit codes: `0` success, `1` runtime failure, `2` usage error, `3` elevation
//! required or denied (`not_elevated`, `elevation_denied`), `4` invalid payload,
//! `5` no free WinMM slot, `6` pending journal (run `repair`), `7` downgrade
//! refused, `8` unsafe install path (`path_contains_whitespace` when a registered
//! driver path holds a space, tab or quote; `unsafe_install_path` when it is not
//! absolute or the install root is not on a local fixed drive). A parent that
//! cannot read the child's report exits with the child's own exit code (see above).

use std::path::{Path, PathBuf};

use crate::elevate::{
    self, ChildResult, Elevator, Envelope, ELEVATED_CHILD_FLAG, RESULT_FILE_FLAG,
};
use crate::error::{Error, ErrorCode};
use crate::install::{install, InstallRequest};
use crate::layout::Layout;
use crate::report::Report;
use crate::repair::{repair, RepairRequest};
use crate::status::{inspect, State};
use crate::traits::Context;
use crate::uninstall::{uninstall, UninstallRequest};

pub const CONSENT_NOTE: &str =
    "administrator consent is required for this command: asking Windows for it (UAC)";

pub const USAGE: &str = "\
vextmidi-setup - VEXT virtual MIDI port: install, uninstall, repair, status

Usage:
  vextmidi-setup status [--json]
  vextmidi-setup install --payload <dir> [--json] [--dry-run] [--force]
  vextmidi-setup uninstall [--json] [--dry-run] [--force]
  vextmidi-setup repair [--payload <dir>] [--json] [--dry-run] [--force]

  --json      one JSON object on stdout instead of text
  --dry-run   print the plan and change nothing (no consent needed)
  --force     install/repair: allow a downgrade; uninstall: also remove
              unrecorded VEXT entries inside the install folder

Real install, uninstall and repair ask Windows for administrator consent (UAC).
Cancelling the prompt exits with code 3. If the elevated copy's report cannot be
read (for example, a different administrator account ran it), the exit code is
still returned: run `status` to see the result.

Exit codes:
  0  success
  1  runtime failure (see the error code in --json output)
  2  usage error
  3  administrator consent required or denied (elevation_denied)
  4  invalid payload (missing file or hash mismatch)
  5  no free WinMM Drivers32 slot in a view
  6  an interrupted operation is pending (run repair)
  7  downgrade refused (use --force)
  8  unsafe install path: a driver path with a space or quote
     (path_contains_whitespace), or a root that is not absolute or not on a
     local fixed drive (unsafe_install_path)
";

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    Status,
    Install { payload: PathBuf },
    Uninstall,
    Repair { payload: Option<PathBuf> },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Options {
    pub command: Command,
    pub json: bool,
    pub dry_run: bool,
    pub force: bool,
    /// Set only in the elevated child (internal flags).
    pub child: Option<ChildResult>,
}

/// What `run` produced: the exit code and the text for stdout / stderr.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Outcome {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

fn usage(message: impl Into<String>) -> Error {
    Error::new(ErrorCode::InvalidArguments, message)
}

/// Parses the arguments after the program name. `Ok(None)` means help.
pub fn parse(args: &[String]) -> Result<Option<Options>, Error> {
    if args.is_empty() || args.iter().any(|a| a == "--help" || a == "-h") {
        return Ok(None);
    }
    let mut iter = args.iter();
    let verb = iter.next().map(String::as_str).unwrap_or("");
    let mut json = false;
    let mut dry_run = false;
    let mut force = false;
    let mut payload: Option<PathBuf> = None;
    let mut payload_seen = false;
    let mut child_flag = false;
    let mut result_file: Option<PathBuf> = None;
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--json" => json = true,
            "--dry-run" => dry_run = true,
            "--force" => force = true,
            "--payload" => {
                let value = iter.next().ok_or_else(|| usage("--payload needs a directory"))?;
                if payload_seen {
                    return Err(usage("--payload given twice"));
                }
                payload_seen = true;
                payload = Some(PathBuf::from(value));
            }
            ELEVATED_CHILD_FLAG => child_flag = true,
            RESULT_FILE_FLAG => {
                let value = iter.next().ok_or_else(|| usage("--result-file needs a path"))?;
                result_file = Some(PathBuf::from(value));
            }
            other => return Err(usage(format!("unknown argument {other:?}"))),
        }
    }
    let child = match (child_flag, result_file) {
        (false, None) => None,
        (true, Some(path)) => Some(ChildResult { path }),
        _ => return Err(usage("internal elevation flags are incomplete")),
    };
    let command = match verb {
        "status" => Command::Status,
        "install" => Command::Install {
            payload: payload.ok_or_else(|| usage("install needs --payload <dir>"))?,
        },
        "uninstall" => Command::Uninstall,
        "repair" => Command::Repair { payload },
        "" => return Ok(None),
        other => return Err(usage(format!("unknown command {other:?}"))),
    };
    if matches!(command, Command::Status | Command::Uninstall) && payload_seen {
        return Err(usage("--payload is only valid for install and repair"));
    }
    if matches!(command, Command::Status) && (dry_run || force) {
        return Err(usage("status takes only --json"));
    }
    Ok(Some(Options {
        command,
        json,
        dry_run,
        force,
        child,
    }))
}

/// Runs one command. `own_temp` is this process's OWN temp directory (the
/// caller passes `std::env::temp_dir()`); it is the only directory the result
/// file may live in. Real write commands from a non-elevated process are
/// re-launched elevated through `elevator`. Never panics.
pub fn run(
    args: &[String],
    ctx: &Context<'_>,
    layout: &Layout,
    elevator: &dyn Elevator,
    own_temp: &Path,
) -> Outcome {
    let options = match parse(args) {
        Ok(Some(options)) => options,
        Ok(None) => {
            return Outcome {
                code: 0,
                stdout: USAGE.to_string(),
                stderr: String::new(),
            }
        }
        Err(err) => {
            let json = args.iter().any(|a| a == "--json");
            let report = Report::new(current_state(ctx, layout)).failed(err);
            return render(&report, json);
        }
    };
    let json = options.json;

    if let Some(child) = options.child.clone() {
        // Elevated child: run locally, then try to hand the report back through
        // the result file. A refused write is not a failure of the command: the
        // exit code is still the command's own.
        let outcome = render(&execute(&options, ctx, layout), json);
        let envelope = Envelope {
            code: outcome.code,
            stdout: outcome.stdout,
            stderr: outcome.stderr,
        };
        let _ = elevate::write_result_file(ctx.files, &child, &envelope, own_temp);
        return Outcome {
            code: envelope.code,
            stdout: String::new(),
            stderr: String::new(),
        };
    }

    if needs_elevation(&options, ctx) {
        return run_elevated_copy(args, &options, ctx, layout, elevator, own_temp);
    }
    render(&execute(&options, ctx, layout), json)
}

/// Real write commands (not `--dry-run`) from a process without administrator rights.
pub fn needs_elevation(options: &Options, ctx: &Context<'_>) -> bool {
    let writes = matches!(
        options.command,
        Command::Install { .. } | Command::Uninstall | Command::Repair { .. }
    );
    writes && !options.dry_run && !ctx.elevated && options.child.is_none()
}

fn run_elevated_copy(
    args: &[String],
    options: &Options,
    ctx: &Context<'_>,
    layout: &Layout,
    elevator: &dyn Elevator,
    own_temp: &Path,
) -> Outcome {
    let json = options.json;
    if !json {
        eprintln!("{CONSENT_NOTE}");
    }
    let unique = format!("{}-{}", std::process::id(), ctx.clock.now_unix());
    let path = match elevate::create_result_file(ctx.files, own_temp, &unique) {
        Ok(path) => path,
        Err(err) => return render(&failed(ctx, layout, err, json), json),
    };
    let mut child_args = args.to_vec();
    child_args.extend([
        ELEVATED_CHILD_FLAG.to_string(),
        RESULT_FILE_FLAG.to_string(),
        path.display().to_string(),
    ]);
    let launched = elevator.run_elevated(&child_args);
    let read = match launched {
        Ok(_) => Some(elevate::read_result_file(ctx.files, &path)),
        Err(_) => None,
    };
    let _ = ctx.files.remove_file(&path);

    match (launched, read) {
        (Err(err), _) => {
            let mut report = Report::new(current_state(ctx, layout));
            if json {
                report.action(CONSENT_NOTE);
            }
            render(&report.failed(err), json)
        }
        (Ok(code), Some(Ok(envelope))) => {
            if json {
                Outcome {
                    code,
                    stdout: add_json_action(&envelope.stdout, CONSENT_NOTE),
                    stderr: envelope.stderr,
                }
            } else {
                Outcome {
                    code,
                    stdout: envelope.stdout,
                    stderr: envelope.stderr,
                }
            }
        }
        // The child ran (its exit code is `code`) but left no readable report:
        // a different administrator account, or a refused write. Say so, with the code.
        (Ok(code), _) => {
            let message = format!("completed with exit code {code}; run `status` for details");
            if json {
                let mut report = Report::new(current_state(ctx, layout));
                report.ok = code == 0;
                report.detail = Some(message);
                report.action(CONSENT_NOTE);
                Outcome {
                    code,
                    stdout: format!("{}\n", report.to_json()),
                    stderr: String::new(),
                }
            } else {
                Outcome {
                    code,
                    stdout: format!("{message}\n"),
                    stderr: String::new(),
                }
            }
        }
    }
}

/// Inserts `text` as the first entry of the `actions` array of a JSON report.
fn add_json_action(stdout: &str, text: &str) -> String {
    match serde_json::from_str::<serde_json::Value>(stdout.trim()) {
        Ok(mut value) => {
            if let Some(actions) = value.get_mut("actions").and_then(|a| a.as_array_mut()) {
                actions.insert(0, serde_json::Value::String(text.to_string()));
            }
            format!("{value}\n")
        }
        Err(_) => stdout.to_string(),
    }
}

fn failed(ctx: &Context<'_>, layout: &Layout, err: Error, json: bool) -> Report {
    let mut report = Report::new(current_state(ctx, layout));
    if json {
        report.action(CONSENT_NOTE);
    }
    report.failed(err)
}

/// Runs the command in this process.
fn execute(options: &Options, ctx: &Context<'_>, layout: &Layout) -> Report {
    match &options.command {
        Command::Status => status(ctx, layout),
        Command::Install { payload } => install(
            ctx,
            layout,
            &InstallRequest {
                payload_dir: payload,
                dry_run: options.dry_run,
                force: options.force,
            },
        ),
        Command::Uninstall => uninstall(
            ctx,
            layout,
            &UninstallRequest {
                dry_run: options.dry_run,
                force: options.force,
            },
        ),
        Command::Repair { payload } => repair(
            ctx,
            layout,
            &RepairRequest {
                payload_dir: payload.as_deref(),
                dry_run: options.dry_run,
                force: options.force,
            },
        ),
    }
}

fn render(report: &Report, json: bool) -> Outcome {
    let code = report.exit_code();
    if json {
        return Outcome {
            code,
            stdout: format!("{}\n", report.to_json()),
            stderr: String::new(),
        };
    }
    let text = report.to_human();
    if report.ok {
        Outcome {
            code,
            stdout: text,
            stderr: String::new(),
        }
    } else {
        Outcome {
            code,
            stdout: String::new(),
            stderr: text,
        }
    }
}

fn current_state(ctx: &Context<'_>, layout: &Layout) -> State {
    inspect(ctx, layout).map(|i| i.state).unwrap_or(State::JournalPending)
}

/// Read-only: the installation state. `ok` reports whether the state could be
/// read; the health of the installation is `state`.
pub fn status(ctx: &Context<'_>, layout: &Layout) -> Report {
    match inspect(ctx, layout) {
        Ok(inspection) => {
            let mut report = Report::new(inspection.state);
            report.detail = Some(inspection.detail);
            report.add_processes(&inspection.processes);
            report
        }
        Err(err) => Report::new(State::JournalPending).failed(err),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fake::FakeEnv;
    use crate::testutil::*;
    use crate::traits::{Files, RegKey, RegView, Registry};
    use std::cell::RefCell;

    /// An elevator that must never be asked to run.
    struct NoElevator;
    impl Elevator for NoElevator {
        fn run_elevated(&self, _args: &[String]) -> crate::error::Result<i32> {
            panic!("this path must not elevate");
        }
    }

    /// The SID of the other administrator account in the "different admin" test.
    const ADMIN_SID: &str = "S-1-5-21-1000-1000-1000-3003";

    enum Mode {
        /// The same user elevates: the child runs in-process with an elevated
        /// context and its own temp directory (UAC would do this).
        Relaunch,
        /// A different administrator account elevates: its temp directory differs
        /// from the parent's, and its token user is another SID.
        OtherAdmin,
        /// The user cancels the UAC prompt.
        Cancel,
    }

    struct TestElevator<'a> {
        env: &'a FakeEnv,
        layout: Layout,
        parent_temp: PathBuf,
        mode: Mode,
        calls: RefCell<Vec<Vec<String>>>,
    }

    impl Elevator for TestElevator<'_> {
        fn run_elevated(&self, args: &[String]) -> crate::error::Result<i32> {
            self.calls.borrow_mut().push(args.to_vec());
            match self.mode {
                Mode::Cancel => Err(Error::new(ErrorCode::ElevationDenied, "the UAC prompt was cancelled")),
                Mode::Relaunch => {
                    let child_ctx = elevated_ctx(self.env);
                    let out = run(args, &child_ctx, &self.layout, &NoElevator, &self.parent_temp);
                    Ok(out.code)
                }
                Mode::OtherAdmin => {
                    let previous = self.env.current_user_sid().unwrap();
                    self.env.set_user_sid(ADMIN_SID);
                    let child_ctx = elevated_ctx(self.env);
                    let out = run(args, &child_ctx, &self.layout, &NoElevator, &admin_temp());
                    self.env.set_user_sid(&previous);
                    Ok(out.code)
                }
            }
        }
    }

    fn elevated_ctx(env: &FakeEnv) -> Context<'_> {
        Context {
            registry: env,
            files: env,
            processes: env,
            clock: env,
            probe: env,
            elevated: true,
            os_build: 22_631,
            current_exe: PathBuf::from(r"C:\payload\vextmidi-setup.exe"),
        }
    }

    fn temp_dir() -> PathBuf {
        PathBuf::from(r"C:\Users\u\AppData\Local\Temp")
    }

    fn admin_temp() -> PathBuf {
        PathBuf::from(r"C:\Users\admin\AppData\Local\Temp")
    }

    /// Fixture for the elevation tests: a non-elevated process and temp folders.
    fn non_elevated_fixture() -> FakeEnv {
        let mut env = fixture();
        env.elevated = false;
        env.add_dir(&temp_dir());
        env.add_dir(&admin_temp());
        env
    }

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    fn payload_arg() -> String {
        payload_dir().to_string_lossy().into_owned()
    }

    fn elevator<'a>(env: &'a FakeEnv, mode: Mode) -> TestElevator<'a> {
        TestElevator {
            env,
            layout: layout(),
            parent_temp: temp_dir(),
            mode,
            calls: RefCell::new(Vec::new()),
        }
    }

    #[test]
    fn parses_every_documented_form() {
        assert_eq!(
            parse(&args(&["status", "--json"])).unwrap().unwrap(),
            Options { command: Command::Status, json: true, dry_run: false, force: false, child: None }
        );
        let install = parse(&args(&["install", "--payload", r"C:\p", "--dry-run"])).unwrap().unwrap();
        assert_eq!(install.command, Command::Install { payload: PathBuf::from(r"C:\p") });
        assert!(install.dry_run);
        let repair = parse(&args(&["repair", "--force"])).unwrap().unwrap();
        assert_eq!(repair.command, Command::Repair { payload: None });
        assert!(repair.force);
        assert!(parse(&args(&[])).unwrap().is_none());
    }

    #[test]
    fn usage_errors_are_exit_code_two() {
        for bad in [
            vec!["install"],
            vec!["status", "--payload", "x"],
            vec!["uninstall", "--payload", "x"],
            vec!["frobnicate"],
            vec!["status", "--bogus"],
            vec!["status", "--dry-run"],
            vec!["uninstall", "--result-file", "x"],
            vec!["uninstall", "--elevated-child"],
            // The child no longer accepts a temp directory from the command line.
            vec!["uninstall", "--elevated-child", "--result-file", "x", "--result-temp", "y"],
        ] {
            let err = parse(&args(&bad)).unwrap_err();
            assert_eq!(err.exit_code(), 2, "{bad:?}");
        }
    }

    #[test]
    fn status_json_reports_not_installed_and_never_elevates() {
        let env = non_elevated_fixture();
        let ctx = env.context();
        let out = run(&args(&["status", "--json"]), &ctx, &layout(), &NoElevator, &temp_dir());
        assert_eq!(out.code, 0);
        let json: serde_json::Value = serde_json::from_str(out.stdout.trim()).unwrap();
        assert_eq!(json["ok"], true);
        assert_eq!(json["state"], "not_installed");
    }

    #[test]
    fn dry_run_install_through_the_cli_changes_nothing_and_never_elevates() {
        let env = non_elevated_fixture();
        let before = env.snapshot();
        let ctx = env.context();
        let el = elevator(&env, Mode::Relaunch);
        let out = run(
            &args(&["install", "--payload", &payload_arg(), "--dry-run", "--json"]),
            &ctx,
            &layout(),
            &el,
            &temp_dir(),
        );
        assert_eq!(out.code, 0, "{}", out.stdout);
        assert!(el.calls.borrow().is_empty(), "dry run must not elevate");
        assert_eq!(env.tick_count(), 0);
        assert_eq!(env.snapshot(), before);
    }

    #[test]
    fn non_elevated_write_relaunches_once_with_identical_args_and_relays_the_report() {
        let env = non_elevated_fixture();
        let ctx = env.context();
        let el = elevator(&env, Mode::Relaunch);
        let call_args = args(&["install", "--payload", &payload_arg(), "--json"]);
        let out = run(&call_args, &ctx, &layout(), &el, &temp_dir());

        let calls = el.calls.borrow();
        assert_eq!(calls.len(), 1, "exactly one elevation");
        assert_eq!(calls[0][..call_args.len()], call_args[..], "identical arguments");
        assert_eq!(calls[0].len(), call_args.len() + 3, "only the internal result flags are added");
        assert_eq!(calls[0][call_args.len()], ELEVATED_CHILD_FLAG);
        assert_eq!(calls[0][call_args.len() + 1], RESULT_FILE_FLAG);
        let result_path = PathBuf::from(&calls[0][call_args.len() + 2]);
        assert!(result_path.starts_with(temp_dir()), "result file lives in the temp dir");

        assert_eq!(out.code, 0, "{}", out.stderr);
        let json: serde_json::Value = serde_json::from_str(out.stdout.trim()).unwrap();
        assert_eq!(json["ok"], true);
        assert_eq!(json["state"], "installed_ok");
        assert!(json["actions"].as_array().unwrap().iter().any(|a| a == CONSENT_NOTE));
        assert!(!env.file_exists(&result_path), "result file deleted by the parent");
        assert!(env.snapshot().files.keys().all(|k| !k.ends_with(".result")));
    }

    #[test]
    fn relayed_text_report_is_printed_as_if_run_locally() {
        let env = non_elevated_fixture();
        let ctx = env.context();
        let el = elevator(&env, Mode::Relaunch);
        let out = run(&args(&["install", "--payload", &payload_arg()]), &ctx, &layout(), &el, &temp_dir());
        assert_eq!(out.code, 0, "{}", out.stderr);
        assert!(out.stdout.contains("OK: state = installed_ok"), "{}", out.stdout);
    }

    #[test]
    fn elevated_process_never_relaunches() {
        let env = fixture();
        env.add_dir(&temp_dir());
        let ctx = env.context();
        let el = elevator(&env, Mode::Relaunch);
        let out = run(&args(&["install", "--payload", &payload_arg(), "--json"]), &ctx, &layout(), &el, &temp_dir());
        assert_eq!(out.code, 0);
        assert!(el.calls.borrow().is_empty());
    }

    #[test]
    fn uac_cancelled_is_exit_three_and_leaves_no_residue() {
        let env = non_elevated_fixture();
        let before = env.snapshot();
        let ctx = env.context();
        let el = elevator(&env, Mode::Cancel);
        let out = run(&args(&["install", "--payload", &payload_arg(), "--json"]), &ctx, &layout(), &el, &temp_dir());
        assert_eq!(out.code, 3);
        let json: serde_json::Value = serde_json::from_str(out.stdout.trim()).unwrap();
        assert_eq!(json["error"]["code"], "elevation_denied");
        assert_eq!(el.calls.borrow().len(), 1);
        assert_eq!(env.snapshot(), before, "nothing changed, result file removed");
    }

    #[test]
    fn different_administrator_gets_no_result_file_and_the_exit_code_is_relayed() {
        let env = non_elevated_fixture();
        let ctx = env.context();
        let el = elevator(&env, Mode::OtherAdmin);
        let out = run(&args(&["install", "--payload", &payload_arg()]), &ctx, &layout(), &el, &temp_dir());
        // The admin account performed the install (its exit code is 0)...
        assert_eq!(out.code, 0, "{}", out.stderr);
        assert_eq!(el.calls.borrow().len(), 1);
        // ...but its report stayed out of the parent's temp directory and the parent
        // says so, without details.
        assert_eq!(out.stdout.trim(), "completed with exit code 0; run `status` for details");
        assert!(env.snapshot().files.keys().all(|k| !k.ends_with(".result")), "no result file left");
        let state = inspect(&env.context(), &layout()).unwrap().state;
        assert_eq!(state, State::InstalledOk, "the command itself still ran");
    }

    #[test]
    fn different_administrator_json_report_states_the_exit_code_in_detail() {
        let env = non_elevated_fixture();
        let ctx = env.context();
        let el = elevator(&env, Mode::OtherAdmin);
        let out = run(&args(&["install", "--payload", &payload_arg(), "--json"]), &ctx, &layout(), &el, &temp_dir());
        let json: serde_json::Value = serde_json::from_str(out.stdout.trim()).unwrap();
        assert_eq!(json["detail"], "completed with exit code 0; run `status` for details");
        assert_eq!(json["ok"], true);
    }

    #[test]
    fn uninstall_string_of_the_registered_helper_elevates_the_same_way() {
        // Install with an elevated process, then uninstall from a non-elevated one
        // through the UninstallString Windows Settings would run.
        let mut env = non_elevated_fixture();
        env.elevated = true;
        let installed = install(
            &env.context(),
            &layout(),
            &InstallRequest { payload_dir: &payload_dir(), dry_run: false, force: false },
        );
        assert!(installed.ok, "{:?}", installed.error);
        env.elevated = false;
        let uninstall_string = env
            .read(RegKey::UninstallEntry, RegView::Native64, "UninstallString")
            .unwrap()
            .expect("install writes UninstallString");
        // "<helper path>" uninstall  ->  ["uninstall"]
        let rest = uninstall_string
            .strip_prefix('"')
            .and_then(|s| s.split_once('"'))
            .map(|(_, rest)| rest.trim())
            .expect("quoted helper path");
        let uninstall_args: Vec<String> = rest.split_whitespace().map(str::to_string).collect();
        assert_eq!(uninstall_args, vec!["uninstall".to_string()]);

        let ctx = env.context();
        let el = elevator(&env, Mode::Relaunch);
        let out = run(&uninstall_args, &ctx, &layout(), &el, &temp_dir());
        assert_eq!(out.code, 0, "{}", out.stderr);
        assert_eq!(el.calls.borrow().len(), 1);
        assert_eq!(el.calls.borrow()[0][0], "uninstall");
        let state = inspect(&env.context(), &layout()).unwrap().state;
        assert_eq!(state, State::NotInstalled);
    }

    #[test]
    fn child_refuses_a_result_file_outside_its_own_temp_even_when_asked_to_write_there() {
        // The attacker-controlled command line names System32 as the result file.
        // The child still performs the command with its own exit code, writes nothing.
        let mut env = non_elevated_fixture();
        env.elevated = true;
        env.add_dir(&PathBuf::from(r"C:\Windows\System32"));
        let victim = PathBuf::from(r"C:\Windows\System32\victim.result");
        env.add_file(&victim, b"keep");
        let before = env.snapshot();
        let child = args(&[
            "status",
            "--json",
            ELEVATED_CHILD_FLAG,
            RESULT_FILE_FLAG,
            &victim.to_string_lossy(),
        ]);
        let out = run(&child, &env.context(), &layout(), &NoElevator, &temp_dir());
        assert_eq!(out.code, 0);
        assert_eq!(env.snapshot(), before, "victim untouched");
    }

    #[test]
    fn child_refuses_a_result_file_owned_by_another_account() {
        let mut env = non_elevated_fixture();
        env.elevated = true;
        let planted = temp_dir().join("planted.result");
        env.add_file(&planted, b"");
        env.set_owner(&planted, "S-1-5-21-1000-1000-1000-4004");
        let before = env.snapshot();
        let child = args(&["status", "--json", ELEVATED_CHILD_FLAG, RESULT_FILE_FLAG, &planted.to_string_lossy()]);
        let out = run(&child, &env.context(), &layout(), &NoElevator, &temp_dir());
        assert_eq!(out.code, 0);
        assert_eq!(env.snapshot(), before, "planted file not written");
    }

    #[test]
    fn child_without_admin_rights_refuses_to_relaunch_and_reports_it() {
        let env = non_elevated_fixture();
        let result = temp_dir().join("child.result");
        env.add_file(&result, b"");
        let ctx = env.context();
        let child = args(&[
            "install",
            "--payload",
            &payload_arg(),
            ELEVATED_CHILD_FLAG,
            RESULT_FILE_FLAG,
            &result.to_string_lossy(),
        ]);
        let out = run(&child, &ctx, &layout(), &NoElevator, &temp_dir());
        assert_eq!(out.code, 3);
        let envelope: Envelope = serde_json::from_slice(&env.read_file(&result).unwrap()).unwrap();
        assert_eq!(envelope.code, 3);
    }

    #[test]
    fn exit_code_three_for_missing_consent_through_the_cli() {
        let env = non_elevated_fixture();
        let ctx = env.context();
        let el = elevator(&env, Mode::Cancel);
        let out = run(&args(&["uninstall"]), &ctx, &layout(), &el, &temp_dir());
        assert_eq!(out.code, 3);
    }

    #[test]
    fn exit_codes_follow_the_documented_table() {
        let env = fixture();
        let ctx = env.context();
        let out = run(&args(&["install", "--payload", &payload_arg()]), &ctx, &layout(), &NoElevator, &temp_dir());
        assert_eq!(out.code, 0, "{}", out.stderr);

        let env = fixture();
        env.add_file(&payload_dir().join("vextmidi64.dll"), b"bad");
        let ctx = env.context();
        let out = run(&args(&["install", "--payload", &payload_arg()]), &ctx, &layout(), &NoElevator, &temp_dir());
        assert_eq!(out.code, 4, "tampered payload");
    }

    #[test]
    fn repair_without_payload_on_a_damaged_install_is_a_usage_error_and_changes_nothing() {
        let env = fixture();
        seed_registered(&env, VERSION, DLL64, DLL32);
        env.delete_value_raw(RegKey::Drivers32, RegView::Native64, "midi2");
        let before = env.snapshot();
        let ctx = env.context();
        let out = run(&args(&["repair", "--json"]), &ctx, &layout(), &NoElevator, &temp_dir());
        assert_eq!(out.code, 2);
        assert_eq!(env.snapshot(), before);
    }
}
