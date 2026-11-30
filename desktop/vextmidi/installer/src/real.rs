//! Real Windows implementations of the traits (`cfg(windows)` only).
//!
//! * Registry: every access passes `KEY_WOW64_64KEY` or `KEY_WOW64_32KEY`
//!   explicitly. The root (HKLM in production) and a path prefix are
//!   parameters, so tests can use the scratch hive `HKCU\Software\VEXT\MidiInstallerTest`.
//! * Files: `std::fs` for ordinary operations; `MoveFileExW` with
//!   `MOVEFILE_DELAY_UNTIL_REBOOT` for deletions that a running process blocks.
//! * ACL: owner `BA` and the SDDL `D:PAI(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;0x1200a9;;;BU)`
//!   (protected, so nothing is inherited from ProgramData). Verification is exact:
//!   the owner must be Administrators or SYSTEM and the DACL must hold exactly
//!   those three ACEs.
//! * Processes: Restart Manager (`RmStartSession`, `RmRegisterResources`,
//!   `RmGetList`, `RmEndSession`).
//! * Port probe: a short-lived child process (`__probe-midi`) enumerates the
//!   WinMM devices with `midiOutGetDevCapsW` / `midiInGetDevCapsW`. Read-only.

use std::collections::BTreeMap;
use std::ffi::c_void;
use std::iter::once;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use windows::core::{PCWSTR, PWSTR};
use windows::core::BOOL;
use windows::Win32::Foundation::{
    CloseHandle, GetLastError, ERROR_CANCELLED, ERROR_FILE_NOT_FOUND, ERROR_MORE_DATA, ERROR_NO_MORE_ITEMS, ERROR_SUCCESS, HANDLE,
    HLOCAL, LocalFree,
};
use windows::Win32::Media::Audio::{
    midiInGetDevCapsW, midiInGetNumDevs, midiOutGetDevCapsW, midiOutGetNumDevs, MIDIINCAPSW,
    MIDIOUTCAPSW,
};
use windows::Win32::Security::Authorization::{
    ConvertSecurityDescriptorToStringSecurityDescriptorW, ConvertSidToStringSidW,
    ConvertStringSecurityDescriptorToSecurityDescriptorW, GetNamedSecurityInfoW,
    SetNamedSecurityInfoW, SDDL_REVISION_1, SE_FILE_OBJECT,
};
use windows::Win32::Security::{
    GetSecurityDescriptorDacl, GetSecurityDescriptorOwner, GetTokenInformation, TokenElevation, TokenUser, ACL,
    DACL_SECURITY_INFORMATION, OBJECT_SECURITY_INFORMATION, OWNER_SECURITY_INFORMATION, PSID, TOKEN_USER,
    PROTECTED_DACL_SECURITY_INFORMATION, PSECURITY_DESCRIPTOR, TOKEN_ELEVATION, TOKEN_QUERY,
};
use windows::Win32::Storage::FileSystem::{GetDriveTypeW, MoveFileExW, MOVEFILE_DELAY_UNTIL_REBOOT};
use windows::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegDeleteKeyExW, RegDeleteValueW, RegEnumKeyExW, RegEnumValueW,
    RegOpenKeyExW, RegQueryValueExW, RegSetValueExW, HKEY, HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE,
    KEY_ALL_ACCESS, KEY_READ, KEY_WOW64_32KEY, KEY_WOW64_64KEY, KEY_WRITE, REG_OPTION_NON_VOLATILE,
    REG_SAM_FLAGS, REG_SZ, REG_VALUE_TYPE,
};
use windows::Win32::System::RestartManager::{
    RmEndSession, RmGetList, RmRegisterResources, RmStartSession, CCH_RM_SESSION_KEY,
    RM_PROCESS_INFO,
};
use windows::Win32::System::Threading::{
    GetCurrentProcess, GetExitCodeProcess, OpenProcessToken, WaitForSingleObject, INFINITE,
};
use windows::Win32::UI::Shell::{ShellExecuteExW, SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW};

use crate::elevate::{quote_arg, Elevator};
use crate::error::{Error, ErrorCode, Result};
use crate::layout::Layout;
use crate::traits::{
    Clock, Context, Files, PortProbe, Ports, ProcessInfo, ProcessList, RegKey, RegView, Registry,
};

/// The hidden argument the installer passes to its own child to enumerate
/// WinMM devices. Not documented for users.
pub const PROBE_ARG: &str = "__probe-midi";

/// Subkey (relative to the root) of each logical key.
fn relative_path(key: RegKey) -> &'static str {
    match key {
        RegKey::Drivers32 => r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Drivers32",
        RegKey::AppState => r"SOFTWARE\VEXT\MIDI",
        RegKey::UninstallEntry => r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\VEXT MIDI",
    }
}

fn view_flag(view: RegView) -> REG_SAM_FLAGS {
    match view {
        RegView::Native64 => KEY_WOW64_64KEY,
        RegView::Wow32 => KEY_WOW64_32KEY,
    }
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(once(0)).collect()
}

fn win_error(action: &str, path: &str, code: u32) -> Error {
    Error::new(ErrorCode::Registry, format!("{action} failed for {path}"))
        .with_detail(format!("Win32 error {code}"))
}

/// An owned, open registry key. Closed exactly once on drop.
struct Key(HKEY);

impl Drop for Key {
    fn drop(&mut self) {
        // SAFETY: `self.0` was returned by RegOpenKeyExW/RegCreateKeyExW and is
        // closed only here. Predefined root handles are never wrapped in `Key`.
        unsafe {
            let _ = RegCloseKey(self.0);
        }
    }
}

/// Registry access under a parameterised root.
pub struct RealRegistry {
    root: HKEY,
    /// Path prefix below the root (empty in production).
    prefix: String,
}

impl RealRegistry {
    /// Production: `HKLM`, no prefix.
    pub fn machine() -> Self {
        RealRegistry {
            root: HKEY_LOCAL_MACHINE,
            prefix: String::new(),
        }
    }

    /// Scratch hive for `#[ignore]` tests: `HKCU\<prefix>`.
    pub fn scratch(prefix: &str) -> Self {
        RealRegistry {
            root: HKEY_CURRENT_USER,
            prefix: prefix.trim_matches('\\').to_string(),
        }
    }

    fn path(&self, key: RegKey) -> String {
        join(&self.prefix, relative_path(key))
    }

    fn open_rel(&self, parent: HKEY, path: &str, access: REG_SAM_FLAGS) -> Result<Option<Key>> {
        let text = wide(path);
        let mut handle = HKEY::default();
        // SAFETY: `text` is NUL-terminated and alive for the call; `handle` is a
        // valid out-pointer; `parent` is a predefined root or an open `Key`.
        let err = unsafe {
            RegOpenKeyExW(parent, PCWSTR(text.as_ptr()), None, access, &mut handle)
        };
        if err == ERROR_FILE_NOT_FOUND {
            return Ok(None);
        }
        if err != ERROR_SUCCESS {
            return Err(win_error("open registry key", path, err.0));
        }
        Ok(Some(Key(handle)))
    }

    fn open(&self, key: RegKey, view: RegView, write: bool) -> Result<Option<Key>> {
        let base = if write { KEY_WRITE } else { KEY_READ };
        let access = base | view_flag(view);
        self.open_rel(self.root, &self.path(key), access)
    }

    fn create(&self, key: RegKey, view: RegView) -> Result<Key> {
        let path = self.path(key);
        let text = wide(&path);
        let mut handle = HKEY::default();
        // SAFETY: `text` is NUL-terminated and alive for the call; the class
        // name is the null PCWSTR (allowed); the out-pointer is valid.
        let err = unsafe {
            RegCreateKeyExW(
                self.root,
                PCWSTR(text.as_ptr()),
                None,
                PCWSTR::null(),
                REG_OPTION_NON_VOLATILE,
                KEY_WRITE | view_flag(view),
                None,
                &mut handle,
                None,
            )
        };
        if err != ERROR_SUCCESS {
            return Err(win_error("create registry key", &path, err.0));
        }
        Ok(Key(handle))
    }

    /// Deletes the whole scratch root (`HKCU\<prefix>`). Test cleanup only.
    pub fn delete_scratch_root(&self) -> Result<()> {
        let Some((parent, leaf)) = self.prefix.rsplit_once('\\') else {
            return Err(Error::new(ErrorCode::Internal, "refusing to delete a hive root"));
        };
        let Some(parent_key) = self.open_rel(self.root, parent, KEY_ALL_ACCESS)? else {
            return Ok(());
        };
        delete_subkey_tree(parent_key.0, leaf, RegView::Native64)
    }

    /// Reads a REG_SZ value below an arbitrary path (used for the OS build).
    pub fn read_raw(&self, path: &str, name: &str, view: RegView) -> Result<Option<String>> {
        let access = KEY_READ | view_flag(view);
        match self.open_rel(self.root, &join(&self.prefix, path), access)? {
            Some(key) => read_string(key.0, name),
            None => Ok(None),
        }
    }
}

fn join(prefix: &str, relative: &str) -> String {
    if prefix.is_empty() {
        relative.to_string()
    } else {
        format!("{prefix}\\{relative}")
    }
}

fn read_string(key: HKEY, name: &str) -> Result<Option<String>> {
    let text = wide(name);
    let mut ty = REG_VALUE_TYPE(0);
    let mut size = 0u32;
    // SAFETY: `text` is NUL-terminated; the type and size out-pointers are valid
    // for the call; no data buffer is requested in this first call.
    let err = unsafe {
        RegQueryValueExW(
            key,
            PCWSTR(text.as_ptr()),
            None,
            Some(&mut ty as *mut REG_VALUE_TYPE),
            None,
            Some(&mut size as *mut u32),
        )
    };
    if err == ERROR_FILE_NOT_FOUND {
        return Ok(None);
    }
    if err != ERROR_SUCCESS {
        return Err(win_error("read registry value", name, err.0));
    }
    let mut buffer = vec![0u8; size as usize];
    let mut len = size;
    // SAFETY: `buffer` has `size` bytes, and `len` tells the API that size.
    let err = unsafe {
        RegQueryValueExW(
            key,
            PCWSTR(text.as_ptr()),
            None,
            Some(&mut ty as *mut REG_VALUE_TYPE),
            Some(buffer.as_mut_ptr()),
            Some(&mut len as *mut u32),
        )
    };
    if err != ERROR_SUCCESS {
        return Err(win_error("read registry value", name, err.0));
    }
    if ty != REG_SZ {
        return Err(Error::new(
            ErrorCode::Registry,
            format!("registry value {name} is not a string"),
        ));
    }
    buffer.truncate(len as usize);
    decode_utf16(&buffer).map(Some)
}

fn decode_utf16(bytes: &[u8]) -> Result<String> {
    let units: Vec<u16> = bytes
        .chunks_exact(2)
        .map(|c| u16::from_le_bytes([c[0], c[1]]))
        .collect();
    let end = units.iter().position(|&u| u == 0).unwrap_or(units.len());
    String::from_utf16(&units[..end]).map_err(|e| {
        Error::new(ErrorCode::Registry, "registry string is not valid UTF-16").with_detail(e.to_string())
    })
}

fn write_string(key: HKEY, name: &str, value: &str) -> Result<()> {
    let text = wide(name);
    let bytes: Vec<u8> = wide(value).iter().flat_map(|u| u.to_le_bytes()).collect();
    // SAFETY: `text` is NUL-terminated; `bytes` is a valid slice for the call.
    let err = unsafe {
        RegSetValueExW(key, PCWSTR(text.as_ptr()), None, REG_SZ, Some(bytes.as_slice()))
    };
    if err != ERROR_SUCCESS {
        return Err(win_error("write registry value", name, err.0));
    }
    Ok(())
}

fn subkey_names(key: HKEY) -> Result<Vec<String>> {
    let mut names = Vec::new();
    let mut index = 0u32;
    loop {
        let mut buffer = vec![0u16; 256];
        let mut len = buffer.len() as u32;
        // SAFETY: `buffer` has `len` UTF-16 units; the other optional out-params
        // are None.
        let err = unsafe {
            RegEnumKeyExW(key, index, Some(PWSTR(buffer.as_mut_ptr())), &mut len, None, None, None, None)
        };
        if err == ERROR_NO_MORE_ITEMS {
            break;
        }
        if err != ERROR_SUCCESS {
            return Err(win_error("enumerate registry subkeys", "", err.0));
        }
        names.push(String::from_utf16_lossy(&buffer[..len as usize]));
        index += 1;
    }
    Ok(names)
}

fn delete_subkey_tree(parent: HKEY, leaf: &str, view: RegView) -> Result<()> {
    let Some(child) = open_child(parent, leaf, KEY_ALL_ACCESS | view_flag(view))? else {
        return Ok(());
    };
    for name in subkey_names(child.0)? {
        delete_subkey_tree(child.0, &name, view)?;
    }
    drop(child);
    let text = wide(leaf);
    // SAFETY: `text` is NUL-terminated; `parent` is a predefined root or an open
    // key that outlives the call; the view flag selects the registry view.
    let err = unsafe { RegDeleteKeyExW(parent, PCWSTR(text.as_ptr()), view_flag(view).0, None) };
    if err != ERROR_SUCCESS && err != ERROR_FILE_NOT_FOUND {
        return Err(win_error("delete registry key", leaf, err.0));
    }
    Ok(())
}

fn open_child(parent: HKEY, name: &str, access: REG_SAM_FLAGS) -> Result<Option<Key>> {
    let text = wide(name);
    let mut handle = HKEY::default();
    // SAFETY: as in `open_rel`.
    let err = unsafe { RegOpenKeyExW(parent, PCWSTR(text.as_ptr()), None, access, &mut handle) };
    if err == ERROR_FILE_NOT_FOUND {
        return Ok(None);
    }
    if err != ERROR_SUCCESS {
        return Err(win_error("open registry key", name, err.0));
    }
    Ok(Some(Key(handle)))
}

impl Registry for RealRegistry {
    fn read(&self, key: RegKey, view: RegView, name: &str) -> Result<Option<String>> {
        match self.open(key, view, false)? {
            Some(handle) => read_string(handle.0, name),
            None => Ok(None),
        }
    }

    fn write(&self, key: RegKey, view: RegView, name: &str, value: &str) -> Result<()> {
        let handle = self.create(key, view)?;
        write_string(handle.0, name, value)
    }

    fn delete(&self, key: RegKey, view: RegView, name: &str) -> Result<()> {
        let Some(handle) = self.open(key, view, true)? else {
            return Ok(());
        };
        let text = wide(name);
        // SAFETY: `text` is NUL-terminated; `handle` is an open key.
        let err = unsafe { RegDeleteValueW(handle.0, PCWSTR(text.as_ptr())) };
        if err != ERROR_SUCCESS && err != ERROR_FILE_NOT_FOUND {
            return Err(win_error("delete registry value", name, err.0));
        }
        Ok(())
    }

    fn key_exists(&self, key: RegKey, view: RegView) -> Result<bool> {
        Ok(self.open(key, view, false)?.is_some())
    }

    fn list_values(&self, key: RegKey, view: RegView) -> Result<BTreeMap<String, String>> {
        let mut out = BTreeMap::new();
        let Some(handle) = self.open(key, view, false)? else {
            return Ok(out);
        };
        let mut index = 0u32;
        loop {
            let mut name = vec![0u16; 16_384];
            let mut name_len = name.len() as u32;
            let mut ty = 0u32;
            let mut data = vec![0u8; 65_536];
            let mut data_len = data.len() as u32;
            // SAFETY: each buffer is passed with its length; the out-pointers
            // are valid for the call.
            let err = unsafe {
                RegEnumValueW(
                    handle.0,
                    index,
                    Some(PWSTR(name.as_mut_ptr())),
                    &mut name_len,
                    None,
                    Some(&mut ty as *mut u32),
                    Some(data.as_mut_ptr()),
                    Some(&mut data_len as *mut u32),
                )
            };
            if err == ERROR_NO_MORE_ITEMS {
                break;
            }
            if err == ERROR_MORE_DATA || err != ERROR_SUCCESS {
                return Err(win_error("enumerate registry values", "", err.0));
            }
            let value_name = String::from_utf16_lossy(&name[..name_len as usize]);
            if ty == REG_SZ.0 {
                data.truncate(data_len as usize);
                out.insert(value_name, decode_utf16(&data)?);
            }
            index += 1;
        }
        Ok(out)
    }

    fn delete_tree(&self, key: RegKey, view: RegView) -> Result<()> {
        let path = self.path(key);
        let Some((parent_path, leaf)) = path.rsplit_once('\\') else {
            return Err(Error::new(ErrorCode::Internal, format!("cannot delete root key {path}")));
        };
        let Some(parent) = self.open_rel(self.root, parent_path, KEY_ALL_ACCESS | view_flag(view))? else {
            return Ok(());
        };
        delete_subkey_tree(parent.0, leaf, view)
    }
}

/// Filesystem operations. Deletion of a file a process still has open is
/// handled by `schedule_delete_on_reboot`, never by forcing it.
pub struct RealFiles;

fn io_error(action: &str, path: &Path, err: &std::io::Error) -> Error {
    Error::io(action, path, err)
}

/// `D:PAI` protected DACL: Administrators and SYSTEM full control, Users read
/// and execute (F3). Protected, so nothing is inherited from the parent.
const INSTALL_SDDL: &str = "O:BAD:PAI(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;0x1200a9;;;BU)";

impl Files for RealFiles {
    fn file_exists(&self, path: &Path) -> bool {
        path.is_file()
    }

    fn dir_exists(&self, path: &Path) -> bool {
        path.is_dir()
    }

    fn read_file(&self, path: &Path) -> Result<Vec<u8>> {
        std::fs::read(path).map_err(|e| io_error("read", path, &e))
    }

    fn write_file(&self, path: &Path, bytes: &[u8]) -> Result<()> {
        // Write beside the target, then rename over it (MoveFileEx with
        // REPLACE_EXISTING), so a reader never sees a half-written file.
        let mut temp = path.as_os_str().to_owned();
        temp.push(format!(".vexttmp-{}", std::process::id()));
        let temp = PathBuf::from(temp);
        std::fs::write(&temp, bytes).map_err(|e| io_error("write", &temp, &e))?;
        std::fs::rename(&temp, path).map_err(|e| {
            let _ = std::fs::remove_file(&temp);
            io_error("replace", path, &e)
        })
    }

    fn create_dir_all(&self, path: &Path) -> Result<()> {
        std::fs::create_dir_all(path).map_err(|e| io_error("create folder", path, &e))
    }

    fn remove_file(&self, path: &Path) -> Result<()> {
        match std::fs::remove_file(path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(io_error("delete", path, &e)),
        }
    }

    fn remove_dir(&self, path: &Path) -> Result<()> {
        match std::fs::remove_dir(path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(io_error("remove folder", path, &e)),
        }
    }

    fn list_dir(&self, path: &Path) -> Result<Vec<String>> {
        let mut names = Vec::new();
        for entry in std::fs::read_dir(path).map_err(|e| io_error("list", path, &e))? {
            let entry = entry.map_err(|e| io_error("list", path, &e))?;
            names.push(entry.file_name().to_string_lossy().into_owned());
        }
        names.sort();
        Ok(names)
    }

    fn move_file(&self, from: &Path, to: &Path) -> Result<()> {
        std::fs::rename(from, to).map_err(|e| io_error("move", from, &e))
    }

    fn set_acl(&self, path: &Path) -> Result<()> {
        apply_sddl(path, INSTALL_SDDL, true)
    }

    fn verify_acl(&self, path: &Path) -> Result<bool> {
        verify_sddl(path)
    }

    fn schedule_delete_on_reboot(&self, path: &Path) -> Result<()> {
        let target = wide(&path.to_string_lossy());
        // SAFETY: `target` is NUL-terminated and alive for the call; a null
        // destination with MOVEFILE_DELAY_UNTIL_REBOOT means "delete at boot".
        unsafe { MoveFileExW(PCWSTR(target.as_ptr()), PCWSTR::null(), MOVEFILE_DELAY_UNTIL_REBOOT) }
            .map_err(|e| {
                Error::new(ErrorCode::Io, format!("could not schedule {} for deletion", path.display()))
                    .with_detail(e.to_string())
            })
    }

    fn create_exclusive(&self, path: &Path) -> Result<()> {
        // `create_new` maps to CREATE_NEW: fails if anything exists, links included.
        std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
            .map(|_| ())
            .map_err(|e| io_error("create", path, &e))
    }

    fn is_plain_file(&self, path: &Path) -> bool {
        // symlink_metadata does not follow the final component.
        match std::fs::symlink_metadata(path) {
            Ok(meta) => {
                use std::os::windows::fs::MetadataExt;
                let attrs = meta.file_attributes();
                meta.is_file() && attrs & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY) == 0
            }
            Err(_) => false,
        }
    }

    fn resolve(&self, path: &Path) -> Result<PathBuf> {
        let full = std::fs::canonicalize(path).map_err(|e| io_error("resolve", path, &e))?;
        let text = full.to_string_lossy();
        Ok(PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(&text)))
    }

    fn write_existing_plain(&self, path: &Path, bytes: &[u8]) -> Result<()> {
        use std::io::{Seek, Write};
        use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
        // Open the final component as a reparse point (never follows a link), no
        // create flag, check what was opened, and only then truncate and write.
        let mut file = std::fs::OpenOptions::new()
            .write(true)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
            .open(path)
            .map_err(|e| io_error("open", path, &e))?;
        let meta = file.metadata().map_err(|e| io_error("inspect", path, &e))?;
        let attrs = meta.file_attributes();
        if !meta.is_file() || attrs & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY) != 0 {
            return Err(Error::new(
                ErrorCode::ResultFileRefused,
                format!("refusing to write: {} is not a plain file", path.display()),
            ));
        }
        file.set_len(0).map_err(|e| io_error("truncate", path, &e))?;
        file.seek(std::io::SeekFrom::Start(0)).map_err(|e| io_error("seek", path, &e))?;
        file.write_all(bytes).map_err(|e| io_error("write", path, &e))
    }

    fn current_user_sid(&self) -> Result<String> {
        let mut token = HANDLE::default();
        // SAFETY: the pseudo-handle needs no closing; `token` is a valid out-pointer and
        // is closed below once it was opened.
        unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) }
            .map_err(|e| Error::new(ErrorCode::Io, "cannot open the process token").with_detail(e.to_string()))?;
        let result = token_user_sid(token);
        // SAFETY: `token` was opened above and is closed exactly once.
        unsafe {
            let _ = CloseHandle(token);
        }
        result
    }

    fn owner_sid(&self, path: &Path) -> Result<String> {
        let target = wide(&path.to_string_lossy());
        let mut descriptor = PSECURITY_DESCRIPTOR::default();
        let mut owner = PSID::default();
        // SAFETY: `target` is NUL-terminated and alive; the owner and descriptor
        // out-pointers are valid; the DACL and group are not requested.
        let err = unsafe {
            GetNamedSecurityInfoW(
                PCWSTR(target.as_ptr()),
                SE_FILE_OBJECT,
                OWNER_SECURITY_INFORMATION,
                Some(&mut owner as *mut PSID),
                None,
                None,
                None,
                &mut descriptor,
            )
        };
        if err != ERROR_SUCCESS {
            return Err(win_error("read the owner", &path.to_string_lossy(), err.0));
        }
        let text = sid_to_string(owner);
        // SAFETY: `descriptor` was allocated by GetNamedSecurityInfoW and is freed once;
        // `owner` points into it and is not used after this point.
        unsafe {
            LocalFree(Some(HLOCAL(descriptor.0)));
        }
        text
    }

    fn restrict_to_owner(&self, path: &Path, sid: &str) -> Result<()> {
        // Owner = `sid`, protected DACL granting only `sid` full control.
        let sddl = wide(&format!("O:{sid}D:P(A;;FA;;;{sid})"));
        let mut descriptor = PSECURITY_DESCRIPTOR::default();
        // SAFETY: `sddl` is NUL-terminated and alive; `descriptor` receives a buffer
        // that is freed below.
        unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                PCWSTR(sddl.as_ptr()),
                SDDL_REVISION_1,
                &mut descriptor,
                None,
            )
        }
        .map_err(|e| Error::new(ErrorCode::Io, "could not build the owner ACL").with_detail(e.to_string()))?;
        let result = (|| -> Result<()> {
            let mut owner = PSID::default();
            let mut defaulted = BOOL(0);
            // SAFETY: `descriptor` is valid until freed below; out-pointers are valid.
            unsafe { GetSecurityDescriptorOwner(descriptor, &mut owner, &mut defaulted) }
                .map_err(|e| Error::new(ErrorCode::Io, "ACL has no owner").with_detail(e.to_string()))?;
            let mut present = BOOL(0);
            let mut dacl: *mut ACL = std::ptr::null_mut();
            let mut dacl_defaulted = BOOL(0);
            // SAFETY: as above.
            unsafe { GetSecurityDescriptorDacl(descriptor, &mut present, &mut dacl, &mut dacl_defaulted) }
                .map_err(|e| Error::new(ErrorCode::Io, "ACL has no DACL").with_detail(e.to_string()))?;
            let target = wide(&path.to_string_lossy());
            // SAFETY: `target` is NUL-terminated; `owner` and `dacl` point into `descriptor`,
            // which outlives the call; the group and SACL are untouched.
            let err = unsafe {
                SetNamedSecurityInfoW(
                    PCWSTR(target.as_ptr()),
                    SE_FILE_OBJECT,
                    OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                    Some(owner),
                    None,
                    Some(dacl as *const ACL),
                    None,
                )
            };
            if err != ERROR_SUCCESS {
                return Err(win_error("set the owner and ACL", &path.to_string_lossy(), err.0));
            }
            Ok(())
        })();
        // SAFETY: `descriptor` was allocated by the conversion and is freed once.
        unsafe {
            LocalFree(Some(HLOCAL(descriptor.0)));
        }
        result
    }
}

/// The user SID of an open token.
fn token_user_sid(token: HANDLE) -> Result<String> {
    let mut needed = 0u32;
    // SAFETY: a null buffer with length 0 is the documented size query; it fails
    // with ERROR_INSUFFICIENT_BUFFER and reports the length in `needed`.
    let _ = unsafe { GetTokenInformation(token, TokenUser, None, 0, &mut needed) };
    if needed == 0 {
        return Err(Error::new(ErrorCode::Io, "cannot size the token user"));
    }
    // A usize buffer keeps the TOKEN_USER (which holds pointers) aligned.
    let words = (needed as usize).div_ceil(std::mem::size_of::<usize>());
    let mut buffer = vec![0usize; words];
    // SAFETY: `buffer` has at least `needed` bytes and is pointer-aligned.
    unsafe {
        GetTokenInformation(
            token,
            TokenUser,
            Some(buffer.as_mut_ptr() as *mut c_void),
            needed,
            &mut needed,
        )
    }
    .map_err(|e| Error::new(ErrorCode::Io, "cannot read the token user").with_detail(e.to_string()))?;
    // SAFETY: the API filled `buffer` with a TOKEN_USER; the buffer is aligned and
    // outlives this reference.
    let user = unsafe { &*(buffer.as_ptr() as *const TOKEN_USER) };
    sid_to_string(user.User.Sid)
}

/// Converts a SID to its string form (S-1-...).
fn sid_to_string(sid: PSID) -> Result<String> {
    let mut text = PWSTR::null();
    // SAFETY: `sid` points to a valid SID owned by a buffer that is alive for the call;
    // `text` receives a buffer freed below.
    unsafe { ConvertSidToStringSidW(sid, &mut text) }
        .map_err(|e| Error::new(ErrorCode::Io, "cannot convert a SID").with_detail(e.to_string()))?;
    // SAFETY: `text` is a NUL-terminated buffer allocated by the API.
    let out = unsafe { text.to_string() }
        .map_err(|e| Error::new(ErrorCode::Io, "SID text is not UTF-16").with_detail(e.to_string()));
    // SAFETY: `text` was allocated by the conversion and is freed once.
    unsafe {
        LocalFree(Some(HLOCAL(text.0 as *mut c_void)));
    }
    out
}

const FILE_ATTRIBUTE_DIRECTORY: u32 = 0x10;
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;

/// Applies a DACL given in SDDL form. `protected` stops inheritance from the
/// parent, so only the listed ACEs remain.
fn apply_sddl(path: &Path, sddl_text: &str, protected: bool) -> Result<()> {
    let sddl = wide(sddl_text);
    let mut descriptor = PSECURITY_DESCRIPTOR::default();
    // SAFETY: `sddl` is NUL-terminated and alive for the call; `descriptor`
    // receives a buffer that is released with LocalFree below.
    unsafe {
        ConvertStringSecurityDescriptorToSecurityDescriptorW(
            PCWSTR(sddl.as_ptr()),
            SDDL_REVISION_1,
            &mut descriptor,
            None,
        )
    }
    .map_err(|e| Error::new(ErrorCode::Io, "could not build the ACL").with_detail(e.to_string()))?;
    let result = set_dacl_from(path, descriptor, protected);
    // SAFETY: `descriptor` was allocated by the conversion call and is freed once.
    unsafe {
        LocalFree(Some(HLOCAL(descriptor.0)));
    }
    result
}

fn set_dacl_from(path: &Path, descriptor: PSECURITY_DESCRIPTOR, protected: bool) -> Result<()> {
    let mut present = BOOL(0);
    let mut dacl: *mut ACL = std::ptr::null_mut();
    let mut defaulted = BOOL(0);
    // SAFETY: `descriptor` is valid until the caller frees it; the out-pointers
    // are valid for the call.
    unsafe { GetSecurityDescriptorDacl(descriptor, &mut present, &mut dacl, &mut defaulted) }
        .map_err(|e| Error::new(ErrorCode::Io, "the ACL has no DACL").with_detail(e.to_string()))?;
    let mut owner = PSID::default();
    let mut owner_defaulted = BOOL(0);
    // SAFETY: `descriptor` is valid until the caller frees it; `owner` points
    // into the descriptor and is used only for the call below.
    unsafe { GetSecurityDescriptorOwner(descriptor, &mut owner, &mut owner_defaulted) }
        .map_err(|e| Error::new(ErrorCode::Io, "the ACL owner cannot be read").with_detail(e.to_string()))?;
    let mut flags: OBJECT_SECURITY_INFORMATION = DACL_SECURITY_INFORMATION;
    if protected {
        flags = flags | PROTECTED_DACL_SECURITY_INFORMATION;
    }
    // The owner is set only when the descriptor names one (the INSTALL_SDDL
    // names Administrators; the cleanup descriptor names none).
    let owner_arg = if owner.0.is_null() {
        None
    } else {
        flags = flags | OWNER_SECURITY_INFORMATION;
        Some(owner)
    };
    let target = wide(&path.to_string_lossy());
    // SAFETY: `target` is NUL-terminated and alive; `dacl` and `owner` point into
    // the descriptor, which outlives the call; group and SACL are untouched.
    let err = unsafe {
        SetNamedSecurityInfoW(
            PCWSTR(target.as_ptr()),
            SE_FILE_OBJECT,
            flags,
            owner_arg,
            None,
            Some(dacl as *const ACL),
            None,
        )
    };
    if err != ERROR_SUCCESS {
        return Err(win_error("set ACL", &path.to_string_lossy(), err.0));
    }
    Ok(())
}

/// Exact check of an installer ACL. The owner must be Administrators or
/// SYSTEM, the DACL must be protected (nothing inherited from ProgramData), and
/// it must hold exactly the three allow ACEs of [`INSTALL_SDDL`]: no inherited
/// ACE, no deny ACE and no other write-capable ACE. A directory carries the
/// inheritance flags (OICI) its children inherit; files do not store them, so
/// the flagless form is the expected one for files.
fn verify_sddl(path: &Path) -> Result<bool> {
    let target = wide(&path.to_string_lossy());
    let mut descriptor = PSECURITY_DESCRIPTOR::default();
    let wanted = OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION;
    // SAFETY: `target` is NUL-terminated and alive; the descriptor out-pointer is
    // valid; the group and SACL out-pointers are not requested.
    let err = unsafe {
        GetNamedSecurityInfoW(
            PCWSTR(target.as_ptr()),
            SE_FILE_OBJECT,
            wanted,
            None,
            None,
            None,
            None,
            &mut descriptor,
        )
    };
    if err != ERROR_SUCCESS {
        return Err(win_error("read ACL", &path.to_string_lossy(), err.0));
    }
    let text = descriptor_sddl(descriptor, wanted);
    // SAFETY: `descriptor` was allocated by GetNamedSecurityInfoW and is freed once.
    unsafe {
        LocalFree(Some(HLOCAL(descriptor.0)));
    }
    let sddl = text?;
    Ok(acl_text_is_exact(&sddl, path.is_dir()))
}

/// The pure part of [`verify_sddl`], on SDDL text that holds the owner and the
/// DACL (`O:..D:..`). Each ACE must match an expected string exactly, and every
/// expected ACE must appear once.
fn acl_text_is_exact(sddl: &str, is_dir: bool) -> bool {
    let Some(rest) = sddl.strip_prefix("O:") else {
        return false;
    };
    let Some((owner, dacl)) = rest.split_once("D:") else {
        return false;
    };
    if owner != "BA" && owner != "SY" {
        return false;
    }
    let flags_end = dacl.find('(').unwrap_or(dacl.len());
    if !dacl[..flags_end].starts_with('P') {
        return false; // not protected: inheritance is still on
    }
    let expected: [&str; 3] = if is_dir {
        ["A;OICI;FA;;;BA", "A;OICI;FA;;;SY", "A;OICI;0x1200a9;;;BU"]
    } else {
        ["A;;FA;;;BA", "A;;FA;;;SY", "A;;0x1200a9;;;BU"]
    };
    let mut found: Vec<&str> = Vec::new();
    let mut tail = &dacl[flags_end..];
    while !tail.is_empty() {
        let Some(inner) = tail.strip_prefix('(') else {
            return false;
        };
        let Some(end) = inner.find(')') else {
            return false;
        };
        found.push(&inner[..end]);
        tail = &inner[end + 1..];
    }
    found.len() == expected.len() && expected.iter().all(|ace| found.contains(ace))
}

fn descriptor_sddl(descriptor: PSECURITY_DESCRIPTOR, info: OBJECT_SECURITY_INFORMATION) -> Result<String> {
    let mut text = PWSTR::null();
    // SAFETY: `descriptor` is valid for the call; `text` receives a buffer that
    // is freed below.
    unsafe {
        ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            SDDL_REVISION_1,
            info,
            &mut text,
            None,
        )
    }
    .map_err(|e| Error::new(ErrorCode::Io, "could not read the ACL").with_detail(e.to_string()))?;
    // SAFETY: `text` is a NUL-terminated buffer allocated by the API.
    let out = unsafe { text.to_string() }
        .map_err(|e| Error::new(ErrorCode::Io, "ACL text is not UTF-16").with_detail(e.to_string()));
    // SAFETY: `text` was allocated by the conversion and is freed once.
    unsafe {
        LocalFree(Some(HLOCAL(text.0 as *mut c_void)));
    }
    out
}

/// Restart Manager: which processes have these files open or loaded.
pub struct RealProcesses;

impl ProcessList for RealProcesses {
    fn processes_using(&self, paths: &[PathBuf]) -> Result<Vec<ProcessInfo>> {
        if paths.is_empty() {
            return Ok(Vec::new());
        }
        let mut session = 0u32;
        let mut key = vec![0u16; CCH_RM_SESSION_KEY as usize + 1];
        // SAFETY: `session` is a valid out-pointer; `key` has room for the
        // session key (CCH_RM_SESSION_KEY characters plus NUL).
        let err = unsafe { RmStartSession(&mut session, Some(0), PWSTR(key.as_mut_ptr())) };
        if err != ERROR_SUCCESS {
            return Err(Error::new(ErrorCode::ProcessList, "Restart Manager session failed")
                .with_detail(format!("Win32 error {}", err.0)));
        }
        let result = list_processes(session, paths);
        // SAFETY: `session` was returned by RmStartSession and is ended once.
        unsafe {
            let _ = RmEndSession(session);
        }
        result
    }
}

fn list_processes(session: u32, paths: &[PathBuf]) -> Result<Vec<ProcessInfo>> {
    let wides: Vec<Vec<u16>> = paths.iter().map(|p| wide(&p.to_string_lossy())).collect();
    let pointers: Vec<PCWSTR> = wides.iter().map(|w| PCWSTR(w.as_ptr())).collect();
    // SAFETY: every pointer refers to a NUL-terminated buffer that outlives the call.
    let err = unsafe { RmRegisterResources(session, Some(pointers.as_slice()), None, None) };
    if err != ERROR_SUCCESS {
        return Err(Error::new(ErrorCode::ProcessList, "Restart Manager could not register the files")
            .with_detail(format!("Win32 error {}", err.0)));
    }
    let mut needed = 0u32;
    let mut count = 0u32;
    let mut reasons = 0u32;
    // SAFETY: out-pointers are valid; no process buffer is passed in this query.
    let err = unsafe { RmGetList(session, &mut needed, &mut count, None, &mut reasons) };
    if err == ERROR_SUCCESS && needed == 0 {
        return Ok(Vec::new());
    }
    if err != ERROR_SUCCESS && err != ERROR_MORE_DATA {
        return Err(Error::new(ErrorCode::ProcessList, "Restart Manager query failed")
            .with_detail(format!("Win32 error {}", err.0)));
    }
    // SAFETY: RM_PROCESS_INFO is repr(C) plain data (integers, FILETIME, arrays),
    // for which the all-zero bit pattern is a valid value.
    let mut infos: Vec<RM_PROCESS_INFO> = (0..needed).map(|_| unsafe { std::mem::zeroed() }).collect();
    count = needed;
    // SAFETY: `infos` holds `count` elements, as passed in `count`.
    let err = unsafe { RmGetList(session, &mut needed, &mut count, Some(infos.as_mut_ptr()), &mut reasons) };
    if err != ERROR_SUCCESS {
        return Err(Error::new(ErrorCode::ProcessList, "Restart Manager query failed")
            .with_detail(format!("Win32 error {}", err.0)));
    }
    let mut out = Vec::new();
    for info in infos.iter().take(count as usize) {
        let name_units = &info.strAppName;
        let end = name_units.iter().position(|&u| u == 0).unwrap_or(name_units.len());
        out.push(ProcessInfo {
            pid: info.Process.dwProcessId,
            name: String::from_utf16_lossy(&name_units[..end]),
        });
    }
    out.sort_by_key(|p| p.pid);
    Ok(out)
}

pub struct RealClock;

impl Clock for RealClock {
    fn now_unix(&self) -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0)
    }
}

/// Runs the installer's own binary with `PROBE_ARG` in a short-lived child.
pub struct RealProbe {
    pub exe: PathBuf,
}

impl PortProbe for RealProbe {
    fn probe(&self) -> Result<Ports> {
        let output = std::process::Command::new(&self.exe)
            .arg(PROBE_ARG)
            .stdin(std::process::Stdio::null())
            .output()
            .map_err(|e| Error::new(ErrorCode::ProbeFailed, "could not start the port probe").with_detail(e.to_string()))?;
        if !output.status.success() {
            return Err(Error::new(ErrorCode::ProbeFailed, "the port probe failed"));
        }
        serde_json::from_slice(&output.stdout)
            .map_err(|e| Error::new(ErrorCode::ProbeFailed, "the port probe returned invalid output").with_detail(e.to_string()))
    }
}

/// The child's side of `RealProbe`: enumerates WinMM devices and prints JSON.
pub fn probe_child_main() -> i32 {
    let ports = enumerate_midi();
    match serde_json::to_string(&ports) {
        Ok(text) => {
            println!("{text}");
            0
        }
        Err(_) => 1,
    }
}

fn enumerate_midi() -> Ports {
    let mut ports = Ports::default();
    // SAFETY: midiOutGetNumDevs/midiInGetNumDevs take no arguments and only read state.
    let outs = unsafe { midiOutGetNumDevs() };
    for id in 0..outs {
        // SAFETY: MIDIOUTCAPSW is repr(C) plain data; all-zero is a valid value and
        // the API fills it; the size passed matches the struct.
        let mut caps: MIDIOUTCAPSW = unsafe { std::mem::zeroed() };
        let size = std::mem::size_of::<MIDIOUTCAPSW>() as u32;
        // SAFETY: `caps` is valid for `size` bytes.
        if unsafe { midiOutGetDevCapsW(id as usize, &mut caps, size) } == 0 {
            let units: [u16; 32] = caps.szPname;
            ports.outputs.push(wide_name(&units));
        }
    }
    // SAFETY: as for midiOutGetNumDevs.
    let ins = unsafe { midiInGetNumDevs() };
    for id in 0..ins {
        // SAFETY: as for MIDIOUTCAPSW above.
        let mut caps: MIDIINCAPSW = unsafe { std::mem::zeroed() };
        let size = std::mem::size_of::<MIDIINCAPSW>() as u32;
        // SAFETY: `caps` is valid for `size` bytes.
        if unsafe { midiInGetDevCapsW(id as usize, &mut caps, size) } == 0 {
            let units: [u16; 32] = caps.szPname;
            ports.inputs.push(wide_name(&units));
        }
    }
    ports
}

fn wide_name(units: &[u16]) -> String {
    let end = units.iter().position(|&u| u == 0).unwrap_or(units.len());
    String::from_utf16_lossy(&units[..end])
}

/// True when the current process token is elevated.
pub fn is_elevated() -> bool {
    let mut token = HANDLE::default();
    // SAFETY: the pseudo-handle from GetCurrentProcess needs no closing; `token`
    // is a valid out-pointer and is closed below when it was obtained.
    if unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) }.is_err() {
        return false;
    }
    // SAFETY: TOKEN_ELEVATION is a single u32; all-zero is a valid value.
    let mut elevation: TOKEN_ELEVATION = unsafe { std::mem::zeroed() };
    let mut returned = 0u32;
    // SAFETY: the buffer is TOKEN_ELEVATION-sized and the length says so.
    let ok = unsafe {
        GetTokenInformation(
            token,
            TokenElevation,
            Some(&mut elevation as *mut TOKEN_ELEVATION as *mut c_void),
            std::mem::size_of::<TOKEN_ELEVATION>() as u32,
            &mut returned,
        )
    }
    .is_ok();
    // SAFETY: `token` was opened above and is closed once.
    unsafe {
        let _ = CloseHandle(token);
    }
    ok && elevation.TokenIsElevated != 0
}

/// The Windows build number (`CurrentBuildNumber`), or 0 when unreadable.
pub fn os_build(registry: &RealRegistry) -> u32 {
    registry
        .read_raw(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "CurrentBuildNumber", RegView::Native64)
        .ok()
        .flatten()
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(0)
}

/// Elevation through `ShellExecuteExW` with verb `runas`. The Windows UAC prompt
/// is the consent; cancelling it is reported as `elevation_denied`.
pub struct RealElevator {
    pub exe: PathBuf,
}

/// HRESULT_FROM_WIN32(ERROR_CANCELLED).
const HRESULT_CANCELLED: i32 = 0x800704C7u32 as i32;

impl Elevator for RealElevator {
    fn run_elevated(&self, args: &[String]) -> Result<i32> {
        let parameters = args.iter().map(|a| quote_arg(a)).collect::<Vec<_>>().join(" ");
        let verb = wide("runas");
        let file = wide(&self.exe.to_string_lossy());
        let params = wide(&parameters);
        // SAFETY: SHELLEXECUTEINFOW is plain C data; the all-zero value is valid and
        // every field the API reads is set below.
        let mut info: SHELLEXECUTEINFOW = unsafe { std::mem::zeroed() };
        info.cbSize = std::mem::size_of::<SHELLEXECUTEINFOW>() as u32;
        info.fMask = SEE_MASK_NOCLOSEPROCESS;
        info.lpVerb = PCWSTR(verb.as_ptr());
        info.lpFile = PCWSTR(file.as_ptr());
        info.lpParameters = PCWSTR(params.as_ptr());
        info.nShow = 1; // SW_SHOWNORMAL
        // SAFETY: `info` and the NUL-terminated buffers it points to outlive the call.
        if let Err(err) = unsafe { ShellExecuteExW(&mut info) } {
            // SAFETY: reads the calling thread's last error; takes no arguments.
            let last = unsafe { GetLastError() };
            if last == ERROR_CANCELLED || err.code().0 == HRESULT_CANCELLED {
                return Err(Error::new(
                    ErrorCode::ElevationDenied,
                    "administrator consent was not given (the UAC prompt was cancelled)",
                ));
            }
            return Err(Error::new(ErrorCode::Io, "could not start the elevated copy")
                .with_detail(err.to_string()));
        }
        let process = info.hProcess;
        if process.0.is_null() {
            return Err(Error::new(ErrorCode::Io, "the elevated copy did not start"));
        }
        // SAFETY: `process` is the handle ShellExecuteEx returned (SEE_MASK_NOCLOSEPROCESS);
        // it stays valid until CloseHandle below.
        unsafe {
            WaitForSingleObject(process, INFINITE);
        }
        let mut code = 0u32;
        // SAFETY: `process` is valid; `code` is a valid out-pointer.
        let got = unsafe { GetExitCodeProcess(process, &mut code) };
        // SAFETY: `process` was opened by ShellExecuteEx and is closed exactly once.
        unsafe {
            let _ = CloseHandle(process);
        }
        got.map_err(|e| Error::new(ErrorCode::Io, "could not read the elevated copy's exit code").with_detail(e.to_string()))?;
        Ok(code as i32)
    }
}

/// Everything the production CLI needs.
pub struct RealEnv {
    registry: RealRegistry,
    files: RealFiles,
    processes: RealProcesses,
    clock: RealClock,
    probe: RealProbe,
    elevated: bool,
    os_build: u32,
    current_exe: PathBuf,
}

impl RealEnv {
    pub fn production() -> Result<Self> {
        let exe = std::env::current_exe()
            .map_err(|e| Error::new(ErrorCode::Internal, "cannot find the running executable").with_detail(e.to_string()))?;
        let registry = RealRegistry::machine();
        let build = os_build(&registry);
        Ok(RealEnv {
            registry,
            files: RealFiles,
            processes: RealProcesses,
            clock: RealClock,
            probe: RealProbe { exe: exe.clone() },
            elevated: is_elevated(),
            os_build: build,
            current_exe: exe,
        })
    }

    /// The elevator that re-launches this same executable.
    pub fn elevator(&self) -> RealElevator {
        RealElevator {
            exe: self.current_exe.clone(),
        }
    }

    pub fn context(&self) -> Context<'_> {
        Context {
            registry: &self.registry,
            files: &self.files,
            processes: &self.processes,
            clock: &self.clock,
            probe: &self.probe,
            elevated: self.elevated,
            os_build: self.os_build,
            current_exe: self.current_exe.clone(),
        }
    }
}

/// Layout of the production install folder, for the CLI. The install root must
/// be on a local fixed drive: a network or removable volume is refused before
/// any command runs.
pub fn production_layout() -> Result<Layout> {
    let layout = Layout::production()?;
    ensure_local_fixed_drive(layout.install_dir())?;
    Ok(layout)
}

/// `DRIVE_FIXED` (winbase.h). Checked on the root of the path, so a UNC path
/// (`\\server\share\...`) and a network drive are refused.
const DRIVE_FIXED: u32 = 3;

fn ensure_local_fixed_drive(path: &Path) -> Result<()> {
    let root = path.ancestors().last().unwrap_or(path);
    let text = wide(&root.to_string_lossy());
    // SAFETY: `text` is NUL-terminated and alive for the call.
    let kind = unsafe { GetDriveTypeW(PCWSTR(text.as_ptr())) };
    if kind != DRIVE_FIXED {
        return Err(Error::new(
            ErrorCode::UnsafeInstallPath,
            format!("the install folder must be on a local fixed drive: {}", path.display()),
        )
        .with_detail(format!("drive type {kind} at {}", root.display())));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    //! Tests that touch the real OS. All are `#[ignore]`: run them with
    //! `cargo test -p vextmidi-setup -- --ignored`. They use only the scratch
    //! hive `HKCU\Software\VEXT\MidiInstallerTest` and a temp directory.
    use super::*;
    use crate::fake::FakeEnv;
    use crate::install::{install, InstallRequest};
    use crate::uninstall::{uninstall, UninstallRequest};

    const SCRATCH: &str = r"Software\VEXT\MidiInstallerTest";

    /// Files with the production ACL primitive replaced by a no-op. A
    /// non-elevated test process is (correctly) locked out of files that carry
    /// the protected Administrators-only DACL, so the transaction is exercised
    /// with real files and the ACL primitive is tested on its own.
    struct NoAclFiles(RealFiles);

    impl Files for NoAclFiles {
        fn file_exists(&self, path: &Path) -> bool {
            self.0.file_exists(path)
        }
        fn dir_exists(&self, path: &Path) -> bool {
            self.0.dir_exists(path)
        }
        fn read_file(&self, path: &Path) -> Result<Vec<u8>> {
            self.0.read_file(path)
        }
        fn write_file(&self, path: &Path, bytes: &[u8]) -> Result<()> {
            self.0.write_file(path, bytes)
        }
        fn create_dir_all(&self, path: &Path) -> Result<()> {
            self.0.create_dir_all(path)
        }
        fn remove_file(&self, path: &Path) -> Result<()> {
            self.0.remove_file(path)
        }
        fn remove_dir(&self, path: &Path) -> Result<()> {
            self.0.remove_dir(path)
        }
        fn list_dir(&self, path: &Path) -> Result<Vec<String>> {
            self.0.list_dir(path)
        }
        fn move_file(&self, from: &Path, to: &Path) -> Result<()> {
            self.0.move_file(from, to)
        }
        fn set_acl(&self, _path: &Path) -> Result<()> {
            Ok(())
        }
        fn verify_acl(&self, _path: &Path) -> Result<bool> {
            Ok(true)
        }
        fn schedule_delete_on_reboot(&self, path: &Path) -> Result<()> {
            self.0.schedule_delete_on_reboot(path)
        }
        fn create_exclusive(&self, path: &Path) -> Result<()> {
            self.0.create_exclusive(path)
        }
        fn is_plain_file(&self, path: &Path) -> bool {
            self.0.is_plain_file(path)
        }
        fn resolve(&self, path: &Path) -> Result<PathBuf> {
            self.0.resolve(path)
        }
        fn write_existing_plain(&self, path: &Path, bytes: &[u8]) -> Result<()> {
            self.0.write_existing_plain(path, bytes)
        }
        fn current_user_sid(&self) -> Result<String> {
            self.0.current_user_sid()
        }
        fn owner_sid(&self, _path: &Path) -> Result<String> {
            // The test process is not elevated, so folders it creates are owned by
            // the test user. The elevated installer makes Administrators the owner,
            // and that is what this wrapper reports to the transaction's checks.
            Ok(crate::layout::ADMINISTRATORS_SID.to_string())
        }
        fn restrict_to_owner(&self, path: &Path, sid: &str) -> Result<()> {
            self.0.restrict_to_owner(path, sid)
        }
    }

    /// Restores a permissive DACL so the test folder can be removed. The owner
    /// may always change the DACL of its own object.
    fn reset_acl_for_cleanup(path: &Path) {
        let _ = apply_sddl(path, "D:(A;OICI;FA;;;WD)", false);
    }

    fn temp_root(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("vext-a2-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// The 32-bit view's scratch subtree (kept apart from the 64-bit one).
    fn wow32_scratch() -> String {
        format!(r"{SCRATCH}\Wow32Sim")
    }

    /// Routes the two views to two separate scratch subtrees, because HKCU is not
    /// WOW64-redirected and the views would otherwise share one store.
    struct SplitViews {
        view64: RealRegistry,
        view32: RealRegistry,
    }

    impl SplitViews {
        fn scratch() -> Self {
            SplitViews {
                view64: RealRegistry::scratch(SCRATCH),
                view32: RealRegistry::scratch(&wow32_scratch()),
            }
        }

        fn pick(&self, view: RegView) -> &RealRegistry {
            match view {
                RegView::Native64 => &self.view64,
                RegView::Wow32 => &self.view32,
            }
        }
    }

    impl Registry for SplitViews {
        fn read(&self, key: RegKey, view: RegView, name: &str) -> Result<Option<String>> {
            self.pick(view).read(key, view, name)
        }
        fn write(&self, key: RegKey, view: RegView, name: &str, value: &str) -> Result<()> {
            self.pick(view).write(key, view, name, value)
        }
        fn delete(&self, key: RegKey, view: RegView, name: &str) -> Result<()> {
            self.pick(view).delete(key, view, name)
        }
        fn key_exists(&self, key: RegKey, view: RegView) -> Result<bool> {
            self.pick(view).key_exists(key, view)
        }
        fn list_values(&self, key: RegKey, view: RegView) -> Result<BTreeMap<String, String>> {
            self.pick(view).list_values(key, view)
        }
        fn delete_tree(&self, key: RegKey, view: RegView) -> Result<()> {
            self.pick(view).delete_tree(key, view)
        }
    }

    struct ScratchCleanup;
    impl Drop for ScratchCleanup {
        fn drop(&mut self) {
            let _ = RealRegistry::scratch(&wow32_scratch()).delete_scratch_root();
            let _ = RealRegistry::scratch(SCRATCH).delete_scratch_root();
        }
    }

    #[test]
    #[ignore = "touches the scratch hive HKCU\\Software\\VEXT\\MidiInstallerTest"]
    fn registry_round_trip_with_explicit_view_flags_in_the_scratch_hive() {
        // ASSUMPTION: HKCU\Software is not WOW64-redirected, so in the scratch hive
        // both views address the same key. This test proves the explicit flags are
        // accepted and that writes, reads, enumeration and deletes work; the view
        // separation itself (WOW6432Node) exists only under HKLM and is verified by
        // the human step on a disposable profile.
        let _cleanup = ScratchCleanup;
        let reg = RealRegistry::scratch(SCRATCH);
        reg.write(RegKey::Drivers32, RegView::Native64, "midi", r"C:\x\a.dll").unwrap();
        assert_eq!(reg.read(RegKey::Drivers32, RegView::Native64, "midi").unwrap().as_deref(), Some(r"C:\x\a.dll"));
        reg.write(RegKey::Drivers32, RegView::Wow32, "midi1", r"C:\x\b.dll").unwrap();
        assert_eq!(reg.read(RegKey::Drivers32, RegView::Wow32, "midi1").unwrap().as_deref(), Some(r"C:\x\b.dll"));
        let values = reg.list_values(RegKey::Drivers32, RegView::Native64).unwrap();
        assert_eq!(values.get("midi").map(String::as_str), Some(r"C:\x\a.dll"));
        reg.delete(RegKey::Drivers32, RegView::Native64, "midi").unwrap();
        assert_eq!(reg.read(RegKey::Drivers32, RegView::Native64, "midi").unwrap(), None);
        reg.delete_tree(RegKey::Drivers32, RegView::Wow32).unwrap();
        assert!(!reg.key_exists(RegKey::Drivers32, RegView::Wow32).unwrap());
        reg.delete_tree(RegKey::Drivers32, RegView::Wow32).unwrap(); // idempotent
    }

    #[test]
    fn install_root_must_be_on_a_local_fixed_drive() {
        // The system drive is local and fixed; a UNC share never is.
        assert!(ensure_local_fixed_drive(Path::new(r"C:\ProgramData\VEXTMIDI")).is_ok());
        let err = ensure_local_fixed_drive(Path::new(r"\\vext-test-server\share\VEXTMIDI")).unwrap_err();
        assert_eq!(err.code, ErrorCode::UnsafeInstallPath);
    }

    #[test]
    fn acl_text_check_accepts_only_the_exact_installer_dacl() {
        let dir_ok = "O:BAD:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;0x1200a9;;;BU)";
        let file_ok = "O:SYD:P(A;;FA;;;BA)(A;;FA;;;SY)(A;;0x1200a9;;;BU)";
        assert!(acl_text_is_exact(dir_ok, true));
        assert!(acl_text_is_exact(file_ok, false));
        // A directory's ACEs are not accepted for a file, and the reverse.
        assert!(!acl_text_is_exact(dir_ok, false));
        assert!(!acl_text_is_exact(file_ok, true));
        // Unprotected DACL: inheritance from ProgramData would be on.
        assert!(!acl_text_is_exact("O:BAD:AI(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;0x1200a9;;;BU)", true));
        // An inherited ACE (ID flag) is never accepted.
        assert!(!acl_text_is_exact(
            "O:BAD:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;0x1200a9;;;BU)(A;OICIID;0x1200a9;;;BU)",
            true
        ));
        // A write-capable ACE for Users or Authenticated Users is an extra ACE.
        assert!(!acl_text_is_exact(
            "O:BAD:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;0x1200a9;;;BU)(A;OICI;FW;;;AU)",
            true
        ));
        // Missing one of the three required ACEs.
        assert!(!acl_text_is_exact("O:BAD:P(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)", true));
        // Owner must be Administrators or SYSTEM, not the user.
        assert!(!acl_text_is_exact(
            "O:S-1-5-21-1-2-3-1001D:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;0x1200a9;;;BU)",
            true
        ));
        // A null or empty DACL is refused.
        assert!(!acl_text_is_exact("O:BAD:NO_ACCESS_CONTROL", true));
        assert!(!acl_text_is_exact("O:BAD:P", true));
    }

    #[test]
    #[ignore = "writes a temp directory only; needs an elevated prompt (owner = Administrators)"]
    fn acl_is_applied_and_verified_on_a_temp_folder() {
        // The installer's ACL makes Administrators the owner. A standard token
        // has that group deny-only and SetNamedSecurityInfoW fails with
        // ERROR_INVALID_OWNER (1307), so this test must run elevated.
        assert!(is_elevated(), "run this ignored test from an elevated prompt");
        let root = temp_root("acl");
        let file = root.join("x.dll");
        std::fs::write(&file, b"x").unwrap();
        let files = RealFiles;
        files.set_acl(&root).unwrap();
        files.set_acl(&file).unwrap();
        assert!(files.verify_acl(&root).unwrap());
        assert!(files.verify_acl(&file).unwrap());
        // A plain (non-elevated) test process is locked out now; the owner can
        // restore a permissive DACL so the temp folder can be removed.
        reset_acl_for_cleanup(&file);
        reset_acl_for_cleanup(&root);
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    #[ignore = "creates a junction (no admin) and a symlink (if allowed) in a temp folder"]
    fn real_reparse_points_are_refused_and_never_written_through() {
        use crate::elevate::{create_result_file, read_result_file, write_result_file, ChildResult, Envelope};
        let pid = std::process::id();
        let root = std::env::temp_dir().join(format!("vext-a2-reparse-{pid}"));
        let victim_dir = std::env::temp_dir().join(format!("vext-a2-victim-{pid}"));
        for dir in [&root, &victim_dir] {
            let _ = std::fs::remove_dir_all(dir);
            std::fs::create_dir_all(dir).unwrap();
        }
        let victim = victim_dir.join("victim.result");
        std::fs::write(&victim, b"KEEP").unwrap();
        let files = RealFiles;
        let envelope = Envelope { code: 0, stdout: "X".into(), stderr: String::new() };

        // Junction root\j -> victim_dir (mklink /J needs no privilege).
        let junction = root.join("j");
        let made = std::process::Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .arg(&junction)
            .arg(&victim_dir)
            .output()
            .unwrap();
        assert!(made.status.success(), "mklink /J failed: {}", String::from_utf8_lossy(&made.stderr));

        // Symlink root\s.result -> victim (needs SeCreateSymbolicLinkPrivilege or developer mode).
        let symlink = root.join("s.result");
        let symlink_made = std::process::Command::new("cmd")
            .args(["/C", "mklink"])
            .arg(&symlink)
            .arg(&victim)
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false);
        if !symlink_made {
            println!("symlink not permitted on this account: symlink part skipped");
        }

        // Through the junction: the file looks plain, but it resolves outside root.
        let via_junction = junction.join("victim.result");
        assert!(files.resolve(&via_junction).unwrap().starts_with(&victim_dir));
        let refused = write_result_file(&files, &ChildResult { path: via_junction }, &envelope, &root);
        assert_eq!(refused.unwrap_err().code, ErrorCode::ResultFileRefused);
        assert_eq!(std::fs::read(&victim).unwrap(), b"KEEP", "junction target untouched");

        if symlink_made {
            assert!(!files.is_plain_file(&symlink), "a symlink is never a plain file");
            let refused = write_result_file(&files, &ChildResult { path: symlink.clone() }, &envelope, &root);
            assert_eq!(refused.unwrap_err().code, ErrorCode::ResultFileRefused);
            // Writing in place must not follow the link either.
            assert!(files.write_existing_plain(&symlink, b"X").is_err());
            assert_eq!(std::fs::read(&victim).unwrap(), b"KEEP", "symlink target untouched");
        }

        // Positive control: a real file created by the parent under root is written
        // and read back, owned by the current user.
        let ok_path = create_result_file(&files, &root, "control").unwrap();
        assert_eq!(files.owner_sid(&ok_path).unwrap(), files.current_user_sid().unwrap());
        write_result_file(&files, &ChildResult { path: ok_path.clone() }, &envelope, &root).unwrap();
        assert_eq!(read_result_file(&files, &ok_path).unwrap().stdout, "X");

        // Cleanup: remove the junction itself (rmdir without /S never enters the target).
        let _ = std::process::Command::new("cmd").args(["/C", "rmdir"]).arg(&junction).output();
        let _ = std::fs::remove_file(&symlink);
        let _ = std::fs::remove_dir_all(&root);
        assert!(victim.exists(), "the victim folder survived the cleanup");
        let _ = std::fs::remove_dir_all(&victim_dir);
    }

    #[test]
    #[ignore = "read-only: reads the real HKLM and ProgramData, never writes"]
    fn production_status_is_read_only_and_reports_not_installed() {
        let env = RealEnv::production().unwrap();
        let layout = Layout::production().unwrap();
        let ctx = env.context();
        let out = crate::cli::run(&["status".to_string(), "--json".to_string()], &ctx, &layout, &NoElevatorForTests, &std::env::temp_dir());
        println!("{}", out.stdout);
        assert_eq!(out.code, 0);
        let json: serde_json::Value = serde_json::from_str(out.stdout.trim()).unwrap();
        assert_eq!(json["state"], "not_installed");
    }

    #[test]
    #[ignore = "reads Restart Manager for a temp file only"]
    fn restart_manager_reports_nothing_for_an_unused_file() {
        let root = temp_root("rm");
        let file = root.join("unused.dll");
        std::fs::write(&file, b"x").unwrap();
        let processes = RealProcesses.processes_using(std::slice::from_ref(&file)).unwrap();
        assert!(processes.is_empty(), "{processes:?}");
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    #[ignore = "installs and uninstalls into a temp folder and the scratch hive only"]
    fn full_install_and_uninstall_against_real_files_and_scratch_registry() {
        let _cleanup = ScratchCleanup;
        let root = temp_root("full");
        let payload = root.join("payload");
        let program_data = root.join("ProgramData");
        std::fs::create_dir_all(&payload).unwrap();
        std::fs::create_dir_all(&program_data).unwrap();
        let dll64 = b"A2-TEST-64";
        let dll32 = b"A2-TEST-32";
        std::fs::write(payload.join("vextmidi64.dll"), dll64).unwrap();
        std::fs::write(payload.join("vextmidi32.dll"), dll32).unwrap();
        let manifest = crate::manifest::Manifest::new(
            "9.9.9",
            crate::manifest::sha256_hex(dll64),
            crate::manifest::sha256_hex(dll32),
        );
        std::fs::write(payload.join("manifest.json"), manifest.to_json()).unwrap();
        let helper = root.join("helper.exe");
        std::fs::write(&helper, b"helper").unwrap();

        let registry = SplitViews::scratch();
        // The probe is a fake here: it must not run this test binary as a child.
        let probe = FakeEnv::new();
        let clock = RealClock;
        let files = NoAclFiles(RealFiles);
        let processes = RealProcesses;
        let ctx = Context {
            registry: &registry,
            files: &files,
            processes: &processes,
            clock: &clock,
            probe: &probe,
            elevated: true,
            os_build: 22_631,
            current_exe: helper.clone(),
        };
        let layout = Layout::new(program_data.join("VEXTMIDI"));

        let report = install(&ctx, &layout, &InstallRequest { payload_dir: &payload, dry_run: false, force: false });
        assert!(report.ok, "{:?}", report.error);
        assert_eq!(report.state, crate::status::State::InstalledOk);
        let again = install(&ctx, &layout, &InstallRequest { payload_dir: &payload, dry_run: false, force: false });
        assert!(again.ok && again.actions.iter().any(|a| a.contains("nothing to do")));

        let removed = uninstall(&ctx, &layout, &UninstallRequest { dry_run: false, force: false });
        assert!(removed.ok, "{:?}", removed.error);
        assert_eq!(removed.state, crate::status::State::NotInstalled);
        assert!(!layout.install_dir().exists());
        std::fs::remove_dir_all(&root).unwrap();
    }
}

#[cfg(test)]
struct NoElevatorForTests;

#[cfg(test)]
impl Elevator for NoElevatorForTests {
    fn run_elevated(&self, _args: &[String]) -> Result<i32> {
        panic!("read-only test must not elevate");
    }
}
