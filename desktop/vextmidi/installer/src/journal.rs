//! Write-ahead journal for install/uninstall transactions (F5).
//!
//! Every mutation is described (with its undo information) and persisted to
//! `install.journal` *before* the mutation runs. Rollback replays the steps in
//! reverse. A crash therefore leaves either the old state or a journal that
//! `repair` can roll back; a completed transaction is marked `committed` and
//! the journal is deleted after verification.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::error::{Error, ErrorCode, Result};
use crate::manifest::sha256_hex;
use crate::traits::{Context, RegKey, RegView};

pub const JOURNAL_SCHEMA: u32 = 1;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Operation {
    Install,
    Uninstall,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Phase {
    InProgress,
    Committed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JournalTarget {
    pub install_dir: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub slot64: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub slot32: Option<String>,
}

/// One reversible mutation. `WroteFile` always means "this file did not exist
/// before"; an overwritten file is first moved aside with `BackedUpFile` so the
/// journal never contains multi-megabyte DLL bytes.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Step {
    CreatedDir {
        path: String,
    },
    WroteFile {
        path: String,
        sha256: String,
    },
    BackedUpFile {
        path: String,
        backup: String,
    },
    WroteValue {
        key: RegKey,
        view: RegView,
        name: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        previous: Option<String>,
        #[serde(default)]
        created_key: bool,
    },
    DeletedValue {
        key: RegKey,
        view: RegView,
        name: String,
        previous: String,
    },
    DeletedKey {
        key: RegKey,
        view: RegView,
        existed: bool,
        #[serde(default)]
        values: BTreeMap<String, String>,
    },
    ScheduledDelete {
        path: String,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Journal {
    pub schema: u32,
    pub operation: Operation,
    pub phase: Phase,
    pub started_unix: u64,
    pub target: JournalTarget,
    #[serde(default)]
    pub steps: Vec<Step>,
}

impl Journal {
    pub fn new(operation: Operation, target: JournalTarget, now: u64) -> Self {
        Journal {
            schema: JOURNAL_SCHEMA,
            operation,
            phase: Phase::InProgress,
            started_unix: now,
            target,
            steps: Vec::new(),
        }
    }

    pub fn load(files: &dyn crate::traits::Files, path: &Path) -> Result<Option<Self>> {
        if !files.file_exists(path) {
            return Ok(None);
        }
        let bytes = files.read_file(path)?;
        let journal: Journal = serde_json::from_slice(&bytes).map_err(|e| {
            Error::new(
                ErrorCode::JournalInvalid,
                format!("journal is not valid JSON: {}", path.display()),
            )
            .with_detail(e.to_string())
        })?;
        if journal.schema != JOURNAL_SCHEMA {
            return Err(Error::new(
                ErrorCode::JournalInvalid,
                format!("unsupported journal schema {}", journal.schema),
            ));
        }
        Ok(Some(journal))
    }

    pub fn save(&self, files: &dyn crate::traits::Files, path: &Path) -> Result<()> {
        let mut bytes = serde_json::to_vec_pretty(self).expect("journal serialization cannot fail");
        bytes.push(b'\n');
        files.write_file(path, &bytes)
    }

    pub fn append(&mut self, files: &dyn crate::traits::Files, path: &Path, step: Step) -> Result<()> {
        self.steps.push(step);
        self.save(files, path)
    }

    pub fn commit(&mut self, files: &dyn crate::traits::Files, path: &Path) -> Result<()> {
        self.phase = Phase::Committed;
        self.save(files, path)
    }

    pub fn remove(files: &dyn crate::traits::Files, path: &Path) -> Result<()> {
        files.remove_file(path)
    }
}

pub struct JournalWriter<'a> {
    pub ctx: &'a Context<'a>,
    pub path: PathBuf,
    pub journal: Journal,
    ensured_keys: BTreeSet<(RegKey, RegView)>,
}

impl<'a> JournalWriter<'a> {
    pub fn new(ctx: &'a Context<'a>, path: PathBuf, journal: Journal) -> Self {
        JournalWriter {
            ctx,
            path,
            journal,
            ensured_keys: BTreeSet::new(),
        }
    }

    pub fn save(&self) -> Result<()> {
        self.journal.save(self.ctx.files, &self.path)
    }

    pub fn append(&mut self, step: Step) -> Result<()> {
        self.journal.append(self.ctx.files, &self.path, step)
    }

    /// Creates a directory, journaling it first. `create_dir_all` may create
    /// ancestors; only the requested path is rolled back explicitly.
    pub fn create_dir_all(&mut self, path: &Path, create: bool) -> Result<()> {
        if create {
            self.append(Step::CreatedDir {
                path: path.to_string_lossy().into_owned(),
            })?;
        }
        self.ctx.files.create_dir_all(path)
    }

    /// Moves an existing file aside, journaling the move first.
    pub fn backup_existing(&mut self, path: &Path) -> Result<Option<PathBuf>> {
        if !self.ctx.files.file_exists(path) {
            return Ok(None);
        }
        let mut backup = PathBuf::from(format!(
            "{}.vextbak-{}",
            path.to_string_lossy(),
            self.ctx.clock.now_unix()
        ));
        let mut counter = 0u32;
        while self.ctx.files.file_exists(&backup) {
            counter += 1;
            backup = PathBuf::from(format!(
                "{}.vextbak-{}-{counter}",
                path.to_string_lossy(),
                self.ctx.clock.now_unix()
            ));
        }
        self.append(Step::BackedUpFile {
            path: path.to_string_lossy().into_owned(),
            backup: backup.to_string_lossy().into_owned(),
        })?;
        self.ctx.files.move_file(path, &backup)?;
        Ok(Some(backup))
    }

    /// Writes a new file (after backing up any previous one), journaling first.
    pub fn write_new_file(&mut self, path: &Path, bytes: &[u8]) -> Result<()> {
        let sha256 = sha256_hex(bytes);
        self.append(Step::WroteFile {
            path: path.to_string_lossy().into_owned(),
            sha256,
        })?;
        self.ctx.files.write_file(path, bytes)
    }

    /// Writes a file, moving an existing copy aside first.
    pub fn write_file_replacing(&mut self, path: &Path, bytes: &[u8]) -> Result<()> {
        self.backup_existing(path)?;
        self.write_new_file(path, bytes)
    }

    /// Writes a registry value, journaling the previous value and whether the
    /// key itself had to be created (so rollback can restore absence).
    pub fn write_value(
        &mut self,
        key: RegKey,
        view: RegView,
        name: &str,
        value: &str,
    ) -> Result<()> {
        let previous = self.ctx.registry.read(key, view, name)?;
        let created_key = if self.ensured_keys.insert((key, view)) {
            !self.ctx.registry.key_exists(key, view)?
        } else {
            false
        };
        self.append(Step::WroteValue {
            key,
            view,
            name: name.to_string(),
            previous,
            created_key,
        })?;
        self.ctx.registry.write(key, view, name, value)
    }

    /// Deletes a value, keeping its previous content for rollback.
    pub fn delete_value(&mut self, key: RegKey, view: RegView, name: &str) -> Result<bool> {
        let Some(previous) = self.ctx.registry.read(key, view, name)? else {
            return Ok(false);
        };
        self.append(Step::DeletedValue {
            key,
            view,
            name: name.to_string(),
            previous,
        })?;
        self.ctx.registry.delete(key, view, name)?;
        Ok(true)
    }

    /// Deletes a whole key tree, keeping all values for rollback.
    pub fn delete_key(&mut self, key: RegKey, view: RegView) -> Result<bool> {
        let existed = self.ctx.registry.key_exists(key, view)?;
        let values = self.ctx.registry.list_values(key, view)?;
        self.append(Step::DeletedKey {
            key,
            view,
            existed,
            values,
        })?;
        if existed {
            self.ctx.registry.delete_tree(key, view)?;
        }
        Ok(existed)
    }

    pub fn schedule_delete_on_reboot(&mut self, path: &Path) -> Result<()> {
        self.append(Step::ScheduledDelete {
            path: path.to_string_lossy().into_owned(),
        })?;
        self.ctx.files.schedule_delete_on_reboot(path)
    }
}

/// Replays a journal backwards, best effort, returning an aggregated error if
/// any undo operation failed. Steps whose action never ran are harmless.
pub fn rollback(ctx: &Context<'_>, journal: &Journal) -> Result<()> {
    let mut errors: Vec<String> = Vec::new();
    for step in journal.steps.iter().rev() {
        if let Err(err) = undo_step(ctx, step) {
            errors.push(format!("{step:?}: {err}"));
        }
    }
    if errors.is_empty() {
        Ok(())
    } else {
        Err(Error::new(
            ErrorCode::RollbackFailed,
            "rollback did not complete",
        )
        .with_detail(errors.join("; ")))
    }
}

fn undo_step(ctx: &Context<'_>, step: &Step) -> Result<()> {
    match step {
        Step::CreatedDir { path } => {
            let path = PathBuf::from(path);
            if ctx.files.dir_exists(&path) {
                // The journal itself lives in the install directory and is the
                // last artifact of the transaction; it is removed here so the
                // directory can be removed. Every other step has already been
                // undone (this is the first step, so it is undone last).
                let children = ctx.files.list_dir(&path)?;
                if children.len() == 1 && children[0] == crate::layout::JOURNAL_NAME {
                    ctx.files.remove_file(&path.join(crate::layout::JOURNAL_NAME))?;
                }
                ctx.files.remove_dir(&path)?;
            }
            Ok(())
        }
        Step::WroteFile { path, .. } => {
            let path = PathBuf::from(path);
            if ctx.files.file_exists(&path) {
                ctx.files.remove_file(&path)?;
            }
            Ok(())
        }
        Step::BackedUpFile { path, backup } => {
            let path = PathBuf::from(path);
            let backup = PathBuf::from(backup);
            if ctx.files.file_exists(&backup) {
                if ctx.files.file_exists(&path) {
                    ctx.files.remove_file(&path)?;
                }
                ctx.files.move_file(&backup, &path)?;
            }
            Ok(())
        }
        Step::WroteValue {
            key,
            view,
            name,
            previous,
            created_key,
        } => {
            if let Some(previous) = previous {
                ctx.registry.write(*key, *view, name, previous)?;
            } else {
                ctx.registry.delete(*key, *view, name)?;
                if *created_key {
                    ctx.registry.delete_tree(*key, *view)?;
                }
            }
            Ok(())
        }
        Step::DeletedValue {
            key,
            view,
            name,
            previous,
        } => ctx.registry.write(*key, *view, name, previous),
        Step::DeletedKey {
            key,
            view,
            existed,
            values,
        } => {
            if *existed {
                for (name, value) in values {
                    ctx.registry.write(*key, *view, name, value)?;
                }
            }
            Ok(())
        }
        // Registered OS deletions cannot be cancelled; the journal is removed
        // after a successful operation and this step is only informational.
        Step::ScheduledDelete { .. } => Ok(()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fake::FakeEnv;
    use crate::traits::{Files, Registry};

    #[test]
    fn journal_round_trips() {
        let env = FakeEnv::new();
        env.add_dir(Path::new(r"C:\x"));
        let path = Path::new(r"C:\x\install.journal");
        let mut journal = Journal::new(
            Operation::Install,
            JournalTarget {
                install_dir: r"C:\x".into(),
                version: Some("1.0.0".into()),
                slot64: Some("midi".into()),
                slot32: Some("midi1".into()),
            },
            123,
        );
        journal
            .append(
                &env,
                path,
                Step::WroteValue {
                    key: RegKey::AppState,
                    view: RegView::Native64,
                    name: "Version".into(),
                    previous: None,
                    created_key: true,
                },
            )
            .unwrap();
        let loaded = Journal::load(&env, path).unwrap().unwrap();
        assert_eq!(loaded, journal);
        assert_eq!(loaded.steps.len(), 1);
    }

    #[test]
    fn rollback_restores_a_simulated_partial_install() {
        let env = FakeEnv::new();
        env.add_dir(Path::new(r"C:\x"));
        env.add_file(Path::new(r"C:\x\keep.txt"), b"old");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi", "old.dll");
        let initial = env.snapshot();

        let journal_path = Path::new(r"C:\x\install.journal");
        let target = JournalTarget {
            install_dir: r"C:\x".into(),
            version: Some("1.0.0".into()),
            slot64: Some("midi".into()),
            slot32: None,
        };
        let mut journal = Journal::new(Operation::Install, target, 1);
        journal.save(&env, journal_path).unwrap();

        // Simulate a partially executed transaction.
        journal
            .append(
                &env,
                journal_path,
                Step::BackedUpFile {
                    path: r"C:\x\keep.txt".into(),
                    backup: r"C:\x\keep.txt.vextbak-1".into(),
                },
            )
            .unwrap();
        env.move_file(Path::new(r"C:\x\keep.txt"), Path::new(r"C:\x\keep.txt.vextbak-1"))
            .unwrap();
        journal
            .append(
                &env,
                journal_path,
                Step::CreatedDir {
                    path: r"C:\x\1.0.0".into(),
                },
            )
            .unwrap();
        env.create_dir_all(Path::new(r"C:\x\1.0.0")).unwrap();
        journal
            .append(
                &env,
                journal_path,
                Step::WroteFile {
                    path: r"C:\x\1.0.0\vextmidi64.dll".into(),
                    sha256: "a".repeat(64),
                },
            )
            .unwrap();
        env.write_file(Path::new(r"C:\x\1.0.0\vextmidi64.dll"), b"new")
            .unwrap();
        journal
            .append(
                &env,
                journal_path,
                Step::WroteValue {
                    key: RegKey::Drivers32,
                    view: RegView::Native64,
                    name: "midi".into(),
                    previous: Some("old.dll".into()),
                    created_key: false,
                },
            )
            .unwrap();
        env.write(RegKey::Drivers32, RegView::Native64, "midi", "new.dll")
            .unwrap();

        rollback(&env.context(), &journal).unwrap();
        Journal::remove(&env, journal_path).unwrap();
        assert_eq!(env.snapshot(), initial);
    }

    #[test]
    fn rollback_removes_a_key_it_created() {
        let env = FakeEnv::new();
        let initial = env.snapshot();
        let journal = Journal {
            schema: JOURNAL_SCHEMA,
            operation: Operation::Install,
            phase: Phase::InProgress,
            started_unix: 0,
            target: JournalTarget {
                install_dir: r"C:\x".into(),
                version: None,
                slot64: None,
                slot32: None,
            },
            steps: vec![Step::WroteValue {
                key: RegKey::AppState,
                view: RegView::Native64,
                name: "Version".into(),
                previous: None,
                created_key: true,
            }],
        };
        env.write(RegKey::AppState, RegView::Native64, "Version", "1")
            .unwrap();
        rollback(&env.context(), &journal).unwrap();
        assert_eq!(env.snapshot(), initial);
    }
}
