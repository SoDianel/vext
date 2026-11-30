//! Elevation by the program itself (F2).
//!
//! The executable is `asInvoker`. Only write commands that really change the
//! machine (`install`, `uninstall`, `repair` without `--dry-run`) need
//! administrator rights. When such a command runs without them, the process
//! re-launches itself with `ShellExecuteExW` verb `runas` (the UAC consent),
//! with the same arguments plus `--elevated-child --result-file <path>`, waits
//! for the child, and relays what the child reported. An elevated child never
//! re-launches.
//!
//! An elevated child cannot pipe its output to a non-elevated parent, so it
//! writes an [`Envelope`] (exit code, stdout, stderr) into a result file. Trust
//! rules (the writer is elevated, so the file is a privilege boundary):
//!
//! * The child trusts **no** directory from its command line. It computes the
//!   allowed root from its **own** environment (`GetTempPathW` of the elevated
//!   process, passed in by `main`), resolves it, and requires the result file to
//!   lie under it, both lexically and after resolving every link.
//! * The result file must be an existing plain file (not a directory, not a
//!   reparse point) whose **owner SID equals the SID of the elevated token's user**.
//!   The parent creates the file owned by its own user with a DACL that grants
//!   only that user (protected), so a standard user cannot plant a file the
//!   elevated child would accept (a file owned by another account is refused).
//! * The child writes in place: never creates, renames, or follows a link.
//! * If the child refuses (for example, it is a different administrator account
//!   whose temp directory is not the parent's), it writes nothing, still returns
//!   its exit code, and the parent prints `completed with exit code N` without
//!   details. Nothing the child would do is ever written outside its own temp.

use std::path::{Component, Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::error::{Error, ErrorCode, Result};
use crate::traits::Files;

/// Internal flag. The parent appends it; users never type it.
pub const ELEVATED_CHILD_FLAG: &str = "--elevated-child";
/// Internal flag: the result file the parent created. The only path the child is
/// asked to use; its location is validated against the child's own temp directory.
pub const RESULT_FILE_FLAG: &str = "--result-file";

/// Starts this program again elevated. Implemented by `real::RealElevator`
/// (ShellExecuteExW) and by test doubles.
pub trait Elevator {
    /// Runs the program with `args` elevated, waits, returns its exit code.
    /// `Err` with `ElevationDenied` when the user cancels the UAC prompt.
    fn run_elevated(&self, args: &[String]) -> Result<i32>;
}

/// The child's side of the result-file protocol.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ChildResult {
    pub path: PathBuf,
}

/// What the child reports back.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Envelope {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// Parent: creates the result file in `temp` (exclusively), owned by the invoking
/// user, readable and writable only by that user.
pub fn create_result_file(files: &dyn Files, temp: &Path, unique: &str) -> Result<PathBuf> {
    let path = temp.join(format!("vextmidi-setup-{unique}.result"));
    files.create_exclusive(&path).map_err(|e| {
        Error::new(ErrorCode::ResultFileRefused, "could not create the result file").with_detail(e.to_string())
    })?;
    let restricted = files
        .current_user_sid()
        .and_then(|sid| files.restrict_to_owner(&path, &sid));
    if let Err(err) = restricted {
        let _ = files.remove_file(&path);
        return Err(Error::new(ErrorCode::ResultFileRefused, "could not restrict the result file")
            .with_detail(err.to_string()));
    }
    Ok(path)
}

/// Parent: reads the child's envelope. Refuses anything that is not a plain file
/// owned by the invoking user.
pub fn read_result_file(files: &dyn Files, path: &Path) -> Result<Envelope> {
    if !files.is_plain_file(path) {
        return Err(Error::new(
            ErrorCode::ResultFileRefused,
            "the result file is missing or is not a plain file",
        ));
    }
    let owner = files.owner_sid(path)?;
    if owner != files.current_user_sid()? {
        return Err(Error::new(
            ErrorCode::ResultFileRefused,
            "the result file is not owned by the invoking user",
        ));
    }
    let bytes = files.read_file(path)?;
    serde_json::from_slice(&bytes).map_err(|e| {
        Error::new(ErrorCode::ResultFileRefused, "the result file is not a valid report").with_detail(e.to_string())
    })
}

/// Child (elevated): writes the envelope into the existing result file, or refuses.
/// `own_temp` is the elevated process's OWN temp directory, never a command-line value.
pub fn write_result_file(
    files: &dyn Files,
    child: &ChildResult,
    envelope: &Envelope,
    own_temp: &Path,
) -> Result<()> {
    let refused = |why: &str| {
        Error::new(
            ErrorCode::ResultFileRefused,
            format!("refusing to write the result file: {why}"),
        )
        .with_detail(child.path.display().to_string())
    };
    if !is_under(own_temp, &child.path) {
        return Err(refused("the path is not under this process's temp directory"));
    }
    if !files.is_plain_file(&child.path) {
        return Err(refused("the path is missing, a directory, or a link"));
    }
    let resolved_temp = files
        .resolve(own_temp)
        .map_err(|_| refused("the temp directory cannot be resolved"))?;
    let resolved = files
        .resolve(&child.path)
        .map_err(|_| refused("the path cannot be resolved"))?;
    if !is_under(&resolved_temp, &resolved) {
        return Err(refused("the file resolves outside the temp directory"));
    }
    let owner = files
        .owner_sid(&resolved)
        .map_err(|_| refused("the owner cannot be read"))?;
    if owner != files.current_user_sid()? {
        return Err(refused("the file is not owned by the elevated user"));
    }
    let bytes = serde_json::to_vec(envelope).expect("envelope serialization cannot fail");
    files.write_existing_plain(&resolved, &bytes)
}

/// Lexical containment: `path` is strictly below `root`, both compared
/// case-insensitively component by component, and `path` contains no `..`.
pub fn is_under(root: &Path, path: &Path) -> bool {
    let parts = |p: &Path| -> Option<Vec<String>> {
        let mut out = Vec::new();
        for component in p.components() {
            match component {
                Component::ParentDir => return None,
                Component::CurDir => {}
                other => out.push(other.as_os_str().to_string_lossy().to_lowercase()),
            }
        }
        Some(out)
    };
    let (Some(root_parts), Some(path_parts)) = (parts(root), parts(path)) else {
        return false;
    };
    path_parts.len() > root_parts.len() && path_parts[..root_parts.len()] == root_parts[..]
}

/// Quotes one argument for a Windows command line (CommandLineToArgvW rules).
pub fn quote_arg(arg: &str) -> String {
    if !arg.is_empty() && !arg.contains([' ', '\t', '"']) {
        return arg.to_string();
    }
    let mut out = String::from("\"");
    let mut backslashes = 0usize;
    for ch in arg.chars() {
        match ch {
            '\\' => backslashes += 1,
            '"' => {
                out.push_str(&"\\".repeat(backslashes * 2 + 1));
                out.push('"');
                backslashes = 0;
            }
            other => {
                out.push_str(&"\\".repeat(backslashes));
                out.push(other);
                backslashes = 0;
            }
        }
    }
    out.push_str(&"\\".repeat(backslashes * 2));
    out.push('"');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn containment_is_lexical_strict_and_refuses_traversal() {
        let temp = Path::new(r"C:\Users\u\AppData\Local\Temp");
        assert!(is_under(temp, Path::new(r"C:\Users\u\AppData\Local\Temp\a.result")));
        assert!(is_under(temp, Path::new(r"c:\USERS\u\appdata\local\temp\A.RESULT")));
        assert!(!is_under(temp, temp), "the temp dir itself is not a result file");
        assert!(!is_under(temp, Path::new(r"C:\Windows\System32\a.result")));
        assert!(!is_under(temp, Path::new(r"C:\Users\u\AppData\Local\Temp2\a.result")));
        assert!(!is_under(temp, Path::new(r"C:\Users\u\AppData\Local\Temp\..\..\x.result")));
    }

    #[test]
    fn quoting_follows_command_line_rules() {
        assert_eq!(quote_arg("install"), "install");
        assert_eq!(quote_arg(r"C:\a b\c"), r#""C:\a b\c""#);
        assert_eq!(quote_arg(r#"say "hi""#), r#""say \"hi\"""#);
        assert_eq!(quote_arg(r"ends\with\"), r"ends\with\"); // no spaces: unchanged
        assert_eq!(quote_arg(r#"x y\"#), r#""x y\\""#);
        assert_eq!(quote_arg(""), r#""""#);
    }

    mod result_file {
        use super::*;
        use crate::fake::{FakeEnv, FAKE_USER_SID};

        const OTHER_SID: &str = "S-1-5-21-1000-1000-1000-2002";

        fn temp() -> PathBuf {
            PathBuf::from(r"C:\Users\u\AppData\Local\Temp")
        }

        fn envelope() -> Envelope {
            Envelope { code: 0, stdout: "OK".into(), stderr: String::new() }
        }

        fn env_with_temp() -> FakeEnv {
            let env = FakeEnv::new();
            env.add_dir(&temp());
            env
        }

        fn child(path: PathBuf) -> ChildResult {
            ChildResult { path }
        }

        #[test]
        fn parent_creates_exclusively_owned_by_itself() {
            let env = env_with_temp();
            let path = create_result_file(&env, &temp(), "1-2").unwrap();
            assert!(env.file_exists(&path));
            assert_eq!(env.owner_sid(&path).unwrap(), FAKE_USER_SID);
            assert!(create_result_file(&env, &temp(), "1-2").is_err(), "second create refused");
        }

        #[test]
        fn child_writes_into_an_existing_plain_file_under_its_own_temp() {
            let env = env_with_temp();
            let path = create_result_file(&env, &temp(), "ok").unwrap();
            write_result_file(&env, &child(path.clone()), &envelope(), &temp()).unwrap();
            assert_eq!(read_result_file(&env, &path).unwrap(), envelope());
        }

        #[test]
        fn child_refuses_a_result_file_outside_its_own_temp_even_if_it_is_named_like_one() {
            // The child's own temp is `temp()`. A file in System32 is refused no
            // matter what the command line says, and nothing is written.
            let env = env_with_temp();
            env.add_dir(&PathBuf::from(r"C:\Windows\System32"));
            env.add_file(&PathBuf::from(r"C:\Windows\System32\victim.result"), b"keep");
            let before = env.snapshot();
            let err = write_result_file(
                &env,
                &child(PathBuf::from(r"C:\Windows\System32\victim.result")),
                &envelope(),
                &temp(),
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::ResultFileRefused);
            assert_eq!(env.snapshot(), before);
        }

        #[test]
        fn child_refuses_a_file_owned_by_another_account() {
            let env = env_with_temp();
            let path = temp().join("planted.result");
            env.add_file(&path, b"");
            env.set_owner(&path, OTHER_SID);
            let before = env.snapshot();
            assert_eq!(
                write_result_file(&env, &child(path), &envelope(), &temp()).unwrap_err().code,
                ErrorCode::ResultFileRefused
            );
            assert_eq!(env.snapshot(), before);
        }

        #[test]
        fn parent_refuses_a_report_owned_by_another_account() {
            let env = env_with_temp();
            let path = create_result_file(&env, &temp(), "own").unwrap();
            env.set_owner(&path, OTHER_SID);
            assert_eq!(read_result_file(&env, &path).unwrap_err().code, ErrorCode::ResultFileRefused);
        }

        #[test]
        fn child_refuses_traversal_out_of_temp() {
            let env = env_with_temp();
            let path = temp().join(r"..\..\Windows\victim.result");
            env.add_file(&PathBuf::from(r"C:\Users\u\AppData\Local\Windows\victim.result"), b"keep");
            let before = env.snapshot();
            assert_eq!(
                write_result_file(&env, &child(path), &envelope(), &temp()).unwrap_err().code,
                ErrorCode::ResultFileRefused
            );
            assert_eq!(env.snapshot(), before);
        }

        #[test]
        fn child_refuses_a_missing_result_file_and_never_creates_it() {
            let env = env_with_temp();
            let path = temp().join("missing.result");
            let before = env.snapshot();
            assert_eq!(
                write_result_file(&env, &child(path.clone()), &envelope(), &temp()).unwrap_err().code,
                ErrorCode::ResultFileRefused
            );
            assert!(!env.file_exists(&path));
            assert_eq!(env.snapshot(), before);
        }

        #[test]
        fn child_refuses_a_directory_named_like_the_result_file() {
            let env = env_with_temp();
            let path = temp().join("dir.result");
            env.add_dir(&path);
            let before = env.snapshot();
            assert_eq!(
                write_result_file(&env, &child(path), &envelope(), &temp()).unwrap_err().code,
                ErrorCode::ResultFileRefused
            );
            assert_eq!(env.snapshot(), before);
        }

        #[test]
        fn child_refuses_a_reparse_point_file_under_temp() {
            let env = env_with_temp();
            let path = temp().join("link.result");
            env.add_reparse_file(&path, b"");
            let before = env.snapshot();
            assert_eq!(
                write_result_file(&env, &child(path), &envelope(), &temp()).unwrap_err().code,
                ErrorCode::ResultFileRefused
            );
            assert_eq!(env.snapshot(), before);
        }

        #[test]
        fn child_refuses_a_junction_in_temp_that_leads_outside_it() {
            let env = env_with_temp();
            env.add_dir(&PathBuf::from(r"C:\Windows\System32"));
            env.add_file(&PathBuf::from(r"C:\Windows\System32\victim.result"), b"keep");
            env.add_link(&temp().join("j"), &PathBuf::from(r"C:\Windows\System32"));
            let path = temp().join(r"j\victim.result");
            let before = env.snapshot();
            let err = write_result_file(&env, &child(path), &envelope(), &temp()).unwrap_err();
            assert_eq!(err.code, ErrorCode::ResultFileRefused);
            assert_eq!(env.snapshot(), before, "the victim file is untouched");
        }

        #[test]
        fn child_refuses_a_link_as_the_result_file_itself() {
            let env = env_with_temp();
            env.add_file(&PathBuf::from(r"C:\Windows\System32\victim.result"), b"keep");
            let path = temp().join("ln.result");
            env.add_link(&path, &PathBuf::from(r"C:\Windows\System32\victim.result"));
            let before = env.snapshot();
            assert_eq!(
                write_result_file(&env, &child(path), &envelope(), &temp()).unwrap_err().code,
                ErrorCode::ResultFileRefused
            );
            assert_eq!(env.snapshot(), before);
        }

        #[test]
        fn parent_refuses_to_read_a_reparse_point_as_its_report() {
            let env = env_with_temp();
            let path = temp().join("p.result");
            env.add_reparse_file(&path, br#"{"code":0,"stdout":"x","stderr":""}"#);
            assert_eq!(read_result_file(&env, &path).unwrap_err().code, ErrorCode::ResultFileRefused);
        }

        #[test]
        fn parent_refuses_a_missing_or_malformed_report() {
            let env = env_with_temp();
            let path = temp().join("m.result");
            assert_eq!(read_result_file(&env, &path).unwrap_err().code, ErrorCode::ResultFileRefused);
            env.add_file(&path, b"not json");
            assert_eq!(read_result_file(&env, &path).unwrap_err().code, ErrorCode::ResultFileRefused);
        }
    }
}
