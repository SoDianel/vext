//! In-memory implementations of every trait, with deterministic fault
//! injection. Tests never touch the real filesystem or registry.
//!
//! Fault injection: every mutating operation calls [`FakeEnv::tick`]. When
//! `fault_at == Some(n)` and the n-th mutation is reached, that operation fails
//! once (subsequent rollback calls succeed). This lets the rollback test fail
//! at every physical install step and compare a full snapshot of the fake
//! world against the initial state.

use std::cell::{Cell, RefCell};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

use crate::error::{Error, ErrorCode, Result};
use crate::layout::{ADMINISTRATORS_SID, SYSTEM_SID};
use crate::traits::{
    Clock, Context, Files, PortProbe, Ports, ProcessInfo, ProcessList, RegKey, RegView, Registry,
};

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct FakeState {
    pub dirs: BTreeSet<String>,
    pub files: BTreeMap<String, Vec<u8>>,
    /// Directories that carry the installer's explicit ACL.
    pub acl: BTreeSet<String>,
    pub scheduled_deletes: BTreeSet<String>,
    /// (key, view) -> value name -> value. Key presence is meaningful.
    pub registry: BTreeMap<(RegKey, RegView), BTreeMap<String, String>>,
    /// pid -> (app name, loaded paths).
    pub processes: BTreeMap<u32, (String, BTreeSet<String>)>,
    /// Paths that are reparse points themselves (symlinks, junctions).
    pub reparse: BTreeSet<String>,
    /// Link path -> target path (a junction or symlink to a directory or file).
    pub links: BTreeMap<String, String>,
    /// Owner SID per resolved path key; paths without an entry are owned by the current user.
    pub owners: BTreeMap<String, String>,
    /// Paths whose DACL holds an inherited or non-admin write-capable ACE
    /// (seeded by tests; `verify_acl` then refuses them).
    pub unsafe_acl: BTreeSet<String>,
}

/// The SID of the fake current user (the non-elevated parent by default).
pub const FAKE_USER_SID: &str = "S-1-5-21-1000-1000-1000-1001";

pub struct FakeEnv {
    state: RefCell<FakeState>,
    tick_count: Cell<u32>,
    fault_at: Cell<Option<u32>>,
    fault_fired: Cell<bool>,
    fault_sticky: Cell<bool>,
    pub elevated: bool,
    pub os_build: u32,
    pub current_exe: PathBuf,
    pub now: u64,
    pub ports: Ports,
    pub probe_error: Option<(ErrorCode, String)>,
    op_log: RefCell<Vec<String>>,
    user_sid: RefCell<String>,
}

impl Default for FakeEnv {
    fn default() -> Self {
        Self::new()
    }
}

impl FakeEnv {
    pub fn new() -> Self {
        FakeEnv {
            state: RefCell::new(FakeState::default()),
            tick_count: Cell::new(0),
            fault_at: Cell::new(None),
            fault_fired: Cell::new(false),
            fault_sticky: Cell::new(false),
            elevated: true,
            os_build: 22_631,
            current_exe: PathBuf::from(r"C:\payload\vextmidi-setup.exe"),
            now: 1_700_000_000,
            ports: Ports {
                outputs: vec!["VEXT".into()],
                inputs: vec!["VEXT".into()],
            },
            probe_error: None,
            op_log: RefCell::new(Vec::new()),
            user_sid: RefCell::new(FAKE_USER_SID.to_string()),
        }
    }

    pub fn context(&self) -> Context<'_> {
        Context {
            registry: self,
            files: self,
            processes: self,
            clock: self,
            probe: self,
            elevated: self.elevated,
            os_build: self.os_build,
            current_exe: self.current_exe.clone(),
        }
    }

    pub fn snapshot(&self) -> FakeState {
        self.state.borrow().clone()
    }

    pub fn tick_count(&self) -> u32 {
        self.tick_count.get()
    }

    pub fn ops(&self) -> Vec<String> {
        self.op_log.borrow().clone()
    }

    /// Fails the `step`-th mutation once (rollback then runs normally).
    pub fn set_fault(&self, step: Option<u32>) {
        self.fault_at.set(step);
        self.fault_sticky.set(false);
        self.tick_count.set(0);
        self.fault_fired.set(false);
    }

    /// Simulates a crash: every mutation from the `step`-th on fails, so the
    /// rollback cannot complete and the journal is left for `repair`.
    pub fn set_fault_sticky(&self, step: u32) {
        self.set_fault(Some(step));
        self.fault_sticky.set(true);
    }

    fn tick(&self, op: &str) -> Result<()> {
        let count = self.tick_count.get() + 1;
        self.tick_count.set(count);
        self.op_log.borrow_mut().push(format!("{count}: {op}"));
        if let Some(at) = self.fault_at.get() {
            if count >= at && (self.fault_sticky.get() || !self.fault_fired.get()) {
                self.fault_fired.set(true);
                return Err(Error::fault(count));
            }
        }
        Ok(())
    }

    // ---- seeding helpers (never faulted, never logged) ----

    /// Seeds an existing (possibly empty) registry key. Windows always has the
    /// `Drivers32` keys; an empty key must be modelled as present, not absent.
    pub fn add_key(&self, key: RegKey, view: RegView) {
        self.state
            .borrow_mut()
            .registry
            .entry((key, view))
            .or_default();
    }

    pub fn add_dir(&self, path: &Path) {
        let mut state = self.state.borrow_mut();
        ensure_dir(&mut state, path);
    }

    pub fn add_file(&self, path: &Path, bytes: &[u8]) {
        let mut state = self.state.borrow_mut();
        if let Some(parent) = path.parent() {
            ensure_dir(&mut state, parent);
        }
        state.files.insert(path_key(path), bytes.to_vec());
    }

    pub fn set_value(&self, key: RegKey, view: RegView, name: &str, value: &str) {
        self.state
            .borrow_mut()
            .registry
            .entry((key, view))
            .or_default()
            .insert(name.to_string(), value.to_string());
    }

    pub fn delete_value_raw(&self, key: RegKey, view: RegView, name: &str) {
        self.state
            .borrow_mut()
            .registry
            .entry((key, view))
            .or_default()
            .remove(name);
    }

    pub fn add_process(&self, pid: u32, name: &str, paths: &[PathBuf]) {
        let mut state = self.state.borrow_mut();
        state.processes.insert(
            pid,
            (
                name.to_string(),
                paths.iter().map(|p| path_key(p)).collect(),
            ),
        );
    }

    pub fn remove_process(&self, pid: u32) {
        self.state.borrow_mut().processes.remove(&pid);
    }

    /// Seeds a junction (`target` is `Some`) or a symlink-like file link.
    pub fn add_link(&self, link: &Path, target: &Path) {
        let mut state = self.state.borrow_mut();
        state.links.insert(path_key(link), path_key(target));
        state.reparse.insert(path_key(link));
    }

    /// Seeds a reparse point that is a plain file name (no target).
    pub fn add_reparse_file(&self, path: &Path, bytes: &[u8]) {
        self.add_file(path, bytes);
        self.state.borrow_mut().reparse.insert(path_key(path));
    }

    /// Switches the SID of the current user (used to model another administrator).
    pub fn set_user_sid(&self, sid: &str) {
        *self.user_sid.borrow_mut() = sid.to_string();
    }

    /// Seeds the owner of an existing path.
    pub fn set_owner(&self, path: &Path, sid: &str) {
        let mut state = self.state.borrow_mut();
        let resolved = resolve_key(&state, &path_key(path));
        state.owners.insert(resolved, sid.to_string());
    }

    pub fn set_acl_raw(&self, path: &Path) {
        self.state.borrow_mut().acl.insert(path_key(path));
    }

    /// Marks `path` as carrying an inherited or non-admin write ACE, so the
    /// next `verify_acl` on it reports a violation.
    pub fn add_unsafe_ace(&self, path: &Path) {
        self.state.borrow_mut().unsafe_acl.insert(path_key(path));
    }
}

fn path_key(path: &Path) -> String {
    normalize(&path.to_string_lossy())
}

/// Follows the longest link prefix of `key` (lowercase normalized).
fn resolve_key(state: &FakeState, key: &str) -> String {
    let mut best: Option<(&String, &String)> = None;
    for (link, target) in &state.links {
        let matches = key == link || key.starts_with(&format!("{link}\\"));
        if matches && best.is_none_or(|(b, _)| link.len() > b.len()) {
            best = Some((link, target));
        }
    }
    match best {
        Some((link, target)) => format!("{target}{}", &key[link.len()..]),
        None => key.to_string(),
    }
}

fn normalize(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    let mut last_sep = false;
    for ch in value.trim().chars() {
        let ch = if ch == '/' { '\\' } else { ch };
        if ch == '\\' {
            if last_sep || out.is_empty() {
                continue;
            }
            last_sep = true;
        } else {
            last_sep = false;
        }
        out.push(ch.to_ascii_lowercase());
    }
    while out.ends_with('\\') {
        out.pop();
    }
    out
}

fn ensure_dir(state: &mut FakeState, path: &Path) {
    for ancestor in path.ancestors() {
        if ancestor.as_os_str().is_empty() {
            continue;
        }
        state.dirs.insert(path_key(ancestor));
    }
}

fn parent_key(path: &Path) -> Option<String> {
    path.parent()
        .filter(|p| !p.as_os_str().is_empty())
        .map(path_key)
}

fn child_names(state: &FakeState, dir: &Path) -> Vec<String> {
    let dir = path_key(dir);
    let prefix = format!("{dir}\\");
    let mut names = BTreeSet::new();
    for file in state.files.keys() {
        if let Some(rest) = file.strip_prefix(&prefix) {
            if !rest.contains('\\') {
                names.insert(rest.to_string());
            }
        }
    }
    for sub in state.dirs.iter() {
        if let Some(rest) = sub.strip_prefix(&prefix) {
            if !rest.is_empty() && !rest.contains('\\') {
                names.insert(rest.to_string());
            }
        }
    }
    names.into_iter().collect()
}

impl Registry for FakeEnv {
    fn read(&self, key: RegKey, view: RegView, name: &str) -> Result<Option<String>> {
        Ok(self
            .state
            .borrow()
            .registry
            .get(&(key, view))
            .and_then(|values| values.get(name).cloned()))
    }

    fn write(&self, key: RegKey, view: RegView, name: &str, value: &str) -> Result<()> {
        self.tick(&format!("registry.write {key:?}/{view:?}/{name}"))?;
        self.state
            .borrow_mut()
            .registry
            .entry((key, view))
            .or_default()
            .insert(name.to_string(), value.to_string());
        Ok(())
    }

    fn delete(&self, key: RegKey, view: RegView, name: &str) -> Result<()> {
        self.tick(&format!("registry.delete {key:?}/{view:?}/{name}"))?;
        self.state
            .borrow_mut()
            .registry
            .entry((key, view))
            .or_default()
            .remove(name);
        Ok(())
    }

    fn key_exists(&self, key: RegKey, view: RegView) -> Result<bool> {
        Ok(self.state.borrow().registry.contains_key(&(key, view)))
    }

    fn list_values(&self, key: RegKey, view: RegView) -> Result<BTreeMap<String, String>> {
        Ok(self
            .state
            .borrow()
            .registry
            .get(&(key, view))
            .cloned()
            .unwrap_or_default())
    }

    fn delete_tree(&self, key: RegKey, view: RegView) -> Result<()> {
        self.tick(&format!("registry.delete_tree {key:?}/{view:?}"))?;
        self.state.borrow_mut().registry.remove(&(key, view));
        Ok(())
    }
}

impl Files for FakeEnv {
    fn file_exists(&self, path: &Path) -> bool {
        self.state.borrow().files.contains_key(&path_key(path))
    }

    fn dir_exists(&self, path: &Path) -> bool {
        self.state.borrow().dirs.contains(&path_key(path))
    }

    fn read_file(&self, path: &Path) -> Result<Vec<u8>> {
        self.state
            .borrow()
            .files
            .get(&path_key(path))
            .cloned()
            .ok_or_else(|| {
                Error::new(
                    ErrorCode::Io,
                    format!("fake file not found: {}", path.display()),
                )
            })
    }

    fn write_file(&self, path: &Path, bytes: &[u8]) -> Result<()> {
        self.tick(&format!("files.write {}", path.display()))?;
        let mut state = self.state.borrow_mut();
        let Some(parent) = parent_key(path) else {
            return Err(Error::new(ErrorCode::Io, "file has no parent directory"));
        };
        if !state.dirs.contains(&parent) {
            return Err(Error::new(
                ErrorCode::Io,
                format!("parent directory does not exist: {}", path.display()),
            ));
        }
        state.files.insert(path_key(path), bytes.to_vec());
        Ok(())
    }

    fn create_dir_all(&self, path: &Path) -> Result<()> {
        self.tick(&format!("files.create_dir_all {}", path.display()))?;
        let mut state = self.state.borrow_mut();
        let key = path_key(path);
        if !state.dirs.contains(&key) {
            ensure_dir(&mut state, path);
            // A folder made by the elevated installer is owned by Administrators.
            state.owners.insert(key, ADMINISTRATORS_SID.to_string());
        }
        Ok(())
    }

    fn remove_file(&self, path: &Path) -> Result<()> {
        self.tick(&format!("files.remove_file {}", path.display()))?;
        let key = path_key(path);
        let mut state = self.state.borrow_mut();
        state.files.remove(&key);
        state.acl.remove(&key);
        state.owners.remove(&key);
        Ok(())
    }

    fn remove_dir(&self, path: &Path) -> Result<()> {
        self.tick(&format!("files.remove_dir {}", path.display()))?;
        let key = path_key(path);
        let mut state = self.state.borrow_mut();
        if !state.dirs.contains(&key) {
            return Ok(());
        }
        if !child_names(&state, path).is_empty() {
            return Err(Error::new(
                ErrorCode::Io,
                format!("directory is not empty: {}", path.display()),
            ));
        }
        state.dirs.remove(&key);
        state.acl.remove(&key);
        state.owners.remove(&key);
        Ok(())
    }

    fn list_dir(&self, path: &Path) -> Result<Vec<String>> {
        let state = self.state.borrow();
        if !state.dirs.contains(&path_key(path)) {
            return Err(Error::new(
                ErrorCode::Io,
                format!("directory not found: {}", path.display()),
            ));
        }
        Ok(child_names(&state, path))
    }

    fn move_file(&self, from: &Path, to: &Path) -> Result<()> {
        self.tick(&format!(
            "files.move {} -> {}",
            from.display(),
            to.display()
        ))?;
        let from_key = path_key(from);
        let to_key = path_key(to);
        let mut state = self.state.borrow_mut();
        let bytes = state.files.remove(&from_key).ok_or_else(|| {
            Error::new(
                ErrorCode::Io,
                format!("source file not found: {}", from.display()),
            )
        })?;
        if state.files.contains_key(&to_key) || state.dirs.contains(&to_key) {
            state.files.insert(from_key, bytes);
            return Err(Error::new(
                ErrorCode::Io,
                format!("destination already exists: {}", to.display()),
            ));
        }
        if let Some(parent) = parent_key(to) {
            if !state.dirs.contains(&parent) {
                state.files.insert(from_key, bytes);
                return Err(Error::new(
                    ErrorCode::Io,
                    format!("destination directory does not exist: {}", to.display()),
                ));
            }
        }
        state.files.insert(to_key, bytes);
        Ok(())
    }

    fn set_acl(&self, path: &Path) -> Result<()> {
        self.tick(&format!("files.set_acl {}", path.display()))?;
        let mut state = self.state.borrow_mut();
        let key = path_key(path);
        // As the real primitive: the owner becomes Administrators.
        state.owners.insert(key.clone(), ADMINISTRATORS_SID.to_string());
        state.acl.insert(key);
        Ok(())
    }

    fn verify_acl(&self, path: &Path) -> Result<bool> {
        let state = self.state.borrow();
        let key = path_key(path);
        let resolved = resolve_key(&state, &key);
        let owner_ok = state
            .owners
            .get(&resolved)
            .is_some_and(|sid| sid == ADMINISTRATORS_SID || sid == SYSTEM_SID);
        Ok(state.acl.contains(&key) && owner_ok && !state.unsafe_acl.contains(&key))
    }

    fn schedule_delete_on_reboot(&self, path: &Path) -> Result<()> {
        self.tick(&format!(
            "files.schedule_delete_on_reboot {}",
            path.display()
        ))?;
        self.state
            .borrow_mut()
            .scheduled_deletes
            .insert(path_key(path));
        Ok(())
    }

    fn create_exclusive(&self, path: &Path) -> Result<()> {
        self.tick(&format!("files.create_exclusive {}", path.display()))?;
        let mut state = self.state.borrow_mut();
        let key = path_key(path);
        if state.files.contains_key(&key) || state.dirs.contains(&key) || state.links.contains_key(&key) {
            return Err(Error::new(ErrorCode::Io, format!("already exists: {}", path.display())));
        }
        if let Some(parent) = parent_key(path) {
            if !state.dirs.contains(&parent) {
                return Err(Error::new(ErrorCode::Io, format!("parent folder missing: {}", path.display())));
            }
        }
        // The creator owns the new file, as on Windows.
        state.owners.insert(key.clone(), self.user_sid.borrow().clone());
        state.files.insert(key, Vec::new());
        Ok(())
    }

    fn is_plain_file(&self, path: &Path) -> bool {
        let state = self.state.borrow();
        let key = path_key(path);
        if state.reparse.contains(&key) || state.dirs.contains(&key) {
            return false;
        }
        let resolved = resolve_key(&state, &key);
        state.files.contains_key(&resolved) && !state.reparse.contains(&resolved) && !state.dirs.contains(&resolved)
    }

    fn resolve(&self, path: &Path) -> Result<PathBuf> {
        let state = self.state.borrow();
        Ok(PathBuf::from(resolve_key(&state, &path_key(path))))
    }

    fn write_existing_plain(&self, path: &Path, bytes: &[u8]) -> Result<()> {
        self.tick(&format!("files.write_existing {}", path.display()))?;
        if !self.is_plain_file(path) {
            return Err(Error::new(ErrorCode::Io, format!("not a plain existing file: {}", path.display())));
        }
        let mut state = self.state.borrow_mut();
        let resolved = resolve_key(&state, &path_key(path));
        state.files.insert(resolved, bytes.to_vec());
        Ok(())
    }

    fn current_user_sid(&self) -> Result<String> {
        Ok(self.user_sid.borrow().clone())
    }

    fn owner_sid(&self, path: &Path) -> Result<String> {
        let state = self.state.borrow();
        let resolved = resolve_key(&state, &path_key(path));
        Ok(state
            .owners
            .get(&resolved)
            .cloned()
            .unwrap_or_else(|| self.user_sid.borrow().clone()))
    }

    fn restrict_to_owner(&self, path: &Path, sid: &str) -> Result<()> {
        self.tick(&format!("files.restrict_to_owner {}", path.display()))?;
        let mut state = self.state.borrow_mut();
        let resolved = resolve_key(&state, &path_key(path));
        state.owners.insert(resolved, sid.to_string());
        Ok(())
    }
}

impl ProcessList for FakeEnv {
    fn processes_using(&self, paths: &[PathBuf]) -> Result<Vec<ProcessInfo>> {
        let wanted: BTreeSet<String> = paths.iter().map(|p| path_key(p)).collect();
        let state = self.state.borrow();
        let mut out = Vec::new();
        for (pid, (name, loaded)) in &state.processes {
            if loaded.iter().any(|path| wanted.contains(path)) {
                out.push(ProcessInfo {
                    pid: *pid,
                    name: name.clone(),
                });
            }
        }
        out.sort_by_key(|p| p.pid);
        Ok(out)
    }
}

impl Clock for FakeEnv {
    fn now_unix(&self) -> u64 {
        self.now
    }
}

impl PortProbe for FakeEnv {
    fn probe(&self) -> Result<Ports> {
        if let Some((code, message)) = &self.probe_error {
            return Err(Error::new(*code, message.clone()));
        }
        Ok(self.ports.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fake_files_behave_like_a_small_filesystem() {
        let env = FakeEnv::new();
        let dir = Path::new(r"C:\a\b");
        let file = Path::new(r"C:\a\b\c.txt");
        assert!(!env.dir_exists(dir));
        env.create_dir_all(dir).unwrap();
        assert!(env.dir_exists(Path::new(r"C:\a")));
        env.write_file(file, b"hello").unwrap();
        assert_eq!(env.read_file(file).unwrap(), b"hello");
        assert_eq!(env.list_dir(dir).unwrap(), vec!["c.txt"]);
        assert!(env.remove_dir(dir).is_err());
        env.move_file(file, Path::new(r"C:\a\b\d.txt")).unwrap();
        assert!(!env.file_exists(file));
        env.remove_file(Path::new(r"C:\a\b\d.txt")).unwrap();
        env.remove_dir(dir).unwrap();
    }

    #[test]
    fn fault_injection_fires_once_at_the_named_step() {
        let env = FakeEnv::new();
        env.add_dir(Path::new(r"C:\a"));
        env.set_fault(Some(2));
        assert!(env.write_file(Path::new(r"C:\a\x"), b"1").is_ok());
        assert_eq!(
            env.write_file(Path::new(r"C:\a\x"), b"2")
                .unwrap_err()
                .code,
            ErrorCode::FaultInjected
        );
        assert_eq!(env.tick_count(), 2);
        // The fault does not fire twice; rollback-style calls succeed.
        env.write_file(Path::new(r"C:\a\x"), b"3").unwrap();
        assert_eq!(env.read_file(Path::new(r"C:\a\x")).unwrap(), b"3");
    }

    #[test]
    fn registry_snapshot_is_exact() {
        let env = FakeEnv::new();
        let before = env.snapshot();
        env.set_value(RegKey::AppState, RegView::Native64, "Version", "1");
        env.delete_value_raw(RegKey::AppState, RegView::Native64, "Version");
        // The key remains present, so this is not equal to an absent key.
        assert_ne!(before, env.snapshot());
        env.delete_tree(RegKey::AppState, RegView::Native64).unwrap();
        assert_eq!(before, env.snapshot());
    }
}
