//! Windows side of the host: single-instance mutex, the named section and events (restrictive
//! SDDL), adoption of objects left behind by a previous host or still held by clients, the
//! per-slot rings and their I/O, the janitor that frees slots of dead clients, the heartbeat
//! thread, and start/stop.

use crate::policy::{self, AuthError, Authorizations, Clock, Counters, RateLimiter, SlotStat};
use std::ffi::c_void;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::JoinHandle;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use vextmidi_proto::section::{sequence_generation, tag_sequence, Section, SlotInfo};
use vextmidi_proto::{
    h2d_event_name, init_region, Header, HeaderError, PopError, PushError, Record, Ring, FLAG_INPUT_OPEN,
    FLAG_OUTPUT_OPEN, HEADER_SIZE, KIND_CONTROL, KIND_SHORT, KIND_SYSEX, MAX_SLOTS, MAX_SYSEX_LOGICAL, NAME_D2H,
    NAME_HOST_MUTEX, NAME_SECTION, NAME_SHUTDOWN, SECTION_SIZE,
};
use windows::core::{PCWSTR, PWSTR};
use windows::Win32::Foundation::{
    CloseHandle, LocalFree, SetLastError, ERROR_ALREADY_EXISTS, ERROR_INVALID_PARAMETER, FILETIME, HANDLE,
    HLOCAL, INVALID_HANDLE_VALUE, WAIT_EVENT, WAIT_FAILED, WAIT_OBJECT_0, WAIT_TIMEOUT, WIN32_ERROR,
};
use windows::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW, GetSecurityInfo,
    SDDL_REVISION_1, SE_KERNEL_OBJECT,
};
use windows::Win32::Security::{
    EqualSid, GetTokenInformation, OWNER_SECURITY_INFORMATION, PSECURITY_DESCRIPTOR, PSID, SECURITY_ATTRIBUTES,
    TokenUser, TOKEN_QUERY, TOKEN_USER,
};
use windows::Win32::System::Memory::{
    CreateFileMappingW, MapViewOfFile, UnmapViewOfFile, VirtualQuery, FILE_MAP_ALL_ACCESS,
    MEMORY_BASIC_INFORMATION, MEMORY_MAPPED_VIEW_ADDRESS, PAGE_READWRITE,
};
use windows::Win32::System::Threading::{
    CreateEventW, CreateMutexW, GetCurrentProcess, GetProcessTimes, OpenProcess, OpenProcessToken, ResetEvent,
    SetEvent, WaitForSingleObject, PROCESS_ACCESS_RIGHTS, PROCESS_QUERY_LIMITED_INFORMATION,
};

pub use vextmidi_proto::RING_DATA_CAPACITY;

const HEARTBEAT_PERIOD_MS: u32 = 250;
/// The janitor runs every this many heartbeat periods (4 x 250 ms = about 1 s).
const JANITOR_EVERY_TICKS: u32 = 4;

/// Errors from the host. The C ABI maps these to return codes (see `ffi`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HostError {
    /// Another live host holds the single-instance mutex `Local\VEXTMIDI.v1.host`.
    /// Clients holding the section or events do NOT cause this error.
    AlreadyRunning,
    /// An existing section is smaller than the protocol needs. It is not touched.
    SectionTooSmall { have: usize, need: usize },
    /// An existing section or event that would be adopted is owned by another user. Nothing is
    /// modified. `object` names it ("section" or the event name).
    ForeignOwner { object: &'static str },
    /// A Windows API call failed; `op` names it, `code` is the Win32 error.
    Os { op: &'static str, code: u32 },
    /// The header we built failed its own validation (a bug, reported rather than hidden).
    Layout(HeaderError),
    /// Empty or oversized message, or a message shape the host does not carry.
    InvalidArgument,
    /// Every target ring is full (or the only target was full). Counted per slot.
    Full,
    /// A record in shared memory failed its bounds or CRC checks. The slot is freed.
    Corrupt,
    /// The caller's buffer is too small for the next message (nothing was consumed).
    BufferTooSmall,
    /// Authorization failure for a VEXT request (only returned by `authorize`).
    Auth(AuthError),
}

/// One message received from a client's OUTPUT side, already policy-checked.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Received {
    pub slot: usize,
    pub kind: u16,
    pub len: usize,
}

/// Monotonic milliseconds since the host was created.
struct SystemClock(Instant);

impl Clock for SystemClock {
    fn now_ms(&self) -> u64 {
        self.0.elapsed().as_millis() as u64
    }
}

/// Owned kernel handle, closed exactly once on drop.
struct OwnedHandle(HANDLE);

// SAFETY: kernel object handles may be used and closed from any thread.
unsafe impl Send for OwnedHandle {}
// SAFETY: as above; the wrapper exposes no mutation of the handle value.
unsafe impl Sync for OwnedHandle {}

impl OwnedHandle {
    fn raw(&self) -> HANDLE {
        self.0
    }
}

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            // SAFETY: `self.0` came from a successful Create/Open call and is closed only here.
            let _ = unsafe { CloseHandle(self.0) };
        }
    }
}

/// Mapped view of the section, unmapped on drop.
struct View(*mut c_void);

impl Drop for View {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: `self.0` is the base address returned by MapViewOfFile and unmapped once.
            let _ = unsafe { UnmapViewOfFile(MEMORY_MAPPED_VIEW_ADDRESS { Value: self.0 }) };
        }
    }
}

/// Memory allocated by LocalAlloc (security descriptor, SID string), freed on drop.
struct LocalMem(*mut c_void);

impl Drop for LocalMem {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: allocated by a Win32 call documented to use LocalAlloc; freed exactly once.
            let _ = unsafe { LocalFree(Some(HLOCAL(self.0))) };
        }
    }
}

/// Current user's token information (a TOKEN_USER); keeps the SID it points to alive.
struct UserToken {
    buf: Vec<u64>,
}

impl UserToken {
    fn sid(&self) -> PSID {
        // SAFETY: `buf` holds a TOKEN_USER written by GetTokenInformation; it is 8-aligned and
        // lives as long as `self`, and the SID points into it.
        unsafe { (*(self.buf.as_ptr() as *const TOKEN_USER)).User.Sid }
    }
}

fn current_user() -> Result<UserToken, HostError> {
    let os = |op, code| HostError::Os { op, code };
    let mut token = HANDLE::default();
    // SAFETY: pseudo-handle from GetCurrentProcess; `token` is a valid out pointer.
    unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) }
        .map_err(|e| os("OpenProcessToken", e.code().0 as u32))?;
    let token = OwnedHandle(token);
    let mut needed = 0u32;
    // SAFETY: a null buffer with length 0 is the documented size query; failure is expected.
    let _ = unsafe { GetTokenInformation(token.raw(), TokenUser, None, 0, &mut needed) };
    if needed == 0 {
        return Err(os("GetTokenInformation(size)", 0));
    }
    let mut buf = vec![0u64; (needed as usize).div_ceil(8)];
    // SAFETY: `buf` provides `needed` bytes of writable, 8-aligned memory.
    unsafe {
        GetTokenInformation(token.raw(), TokenUser, Some(buf.as_mut_ptr() as *mut c_void), needed, &mut needed)
    }
    .map_err(|e| os("GetTokenInformation", e.code().0 as u32))?;
    Ok(UserToken { buf })
}

/// String form of a SID, e.g. `S-1-5-21-...`.
fn sid_string(sid: PSID) -> Result<String, HostError> {
    let mut wide = PWSTR::null();
    // SAFETY: `sid` is valid for the call; `wide` receives a LocalAlloc'ed string freed below.
    unsafe { ConvertSidToStringSidW(sid, &mut wide) }
        .map_err(|e| HostError::Os { op: "ConvertSidToStringSidW", code: e.code().0 as u32 })?;
    let mem = LocalMem(wide.0 as *mut c_void);
    // SAFETY: ConvertSidToStringSidW returned a NUL-terminated UTF-16 string kept alive by `mem`.
    let s = unsafe { wide.to_string() }.map_err(|_| HostError::Os { op: "ConvertSidToStringSidW(utf16)", code: 0 });
    drop(mem);
    s
}

/// SDDL granting GENERIC_ALL only to the current user and SYSTEM, protected (no inheritance).
fn restrictive_sddl(user_sid: &str) -> String {
    format!("D:P(A;;GA;;;{user_sid})(A;;GA;;;SY)")
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

/// A fresh non-zero epoch (not cryptographic; unique enough across restarts).
fn new_epoch() -> u64 {
    use std::hash::{BuildHasher, Hasher};
    let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
    let mut h = std::collections::hash_map::RandomState::new().build_hasher();
    h.write_u128(nanos);
    match h.finish() {
        0 => 1,
        e => e,
    }
}

/// The epoch for a (re)initialised section: strictly greater than `prev` when there is one.
fn next_epoch(prev: u64) -> u64 {
    if prev == 0 || prev == u64::MAX {
        new_epoch()
    } else {
        prev + 1
    }
}

/// Calling thread's last Win32 error. `from_thread` yields `HRESULT_FROM_WIN32(code)` (facility 7),
/// so the low 16 bits are the Win32 code for every code this module can see.
fn last_error() -> u32 {
    windows::core::Error::from_thread().code().0 as u32 & 0xFFFF
}

/// Creates (or opens, if it exists) an auto-reset event with the restrictive descriptor. Returns
/// the handle and whether the event already existed (then it may belong to someone else).
fn create_or_open_event(sa: &SECURITY_ATTRIBUTES, name: &[u16]) -> Result<(OwnedHandle, bool), HostError> {
    // SAFETY: GetLastError is reset so ALREADY_EXISTS reflects this call only.
    unsafe { SetLastError(WIN32_ERROR(0)) };
    // SAFETY: `sa` and `name` (NUL-terminated) are valid for the call; auto-reset, unsignaled.
    let h = unsafe { CreateEventW(Some(sa as *const _), false, false, PCWSTR(name.as_ptr())) }
        .map_err(|e| HostError::Os { op: "CreateEventW", code: e.code().0 as u32 })?;
    Ok((OwnedHandle(h), last_error() == ERROR_ALREADY_EXISTS.0))
}

fn reset_event(h: HANDLE) -> Result<(), HostError> {
    // SAFETY: `h` is a live event handle owned by the caller.
    unsafe { ResetEvent(h) }.map_err(|e| HostError::Os { op: "ResetEvent", code: e.code().0 as u32 })
}

fn set_event(h: HANDLE) -> Result<(), HostError> {
    // SAFETY: `h` is a live event handle owned by the Host.
    unsafe { SetEvent(h) }.map_err(|e| HostError::Os { op: "SetEvent", code: e.code().0 as u32 })
}

/// Whether the owner of the kernel object `handle` is the SID `expected`. Nothing is modified.
fn owner_is(handle: HANDLE, expected: PSID) -> Result<bool, HostError> {
    let mut owner = PSID::default();
    let mut sd = PSECURITY_DESCRIPTOR::default();
    // SAFETY: `handle` is a live kernel object handle; the out pointers are valid. The returned
    // security descriptor (which owns `owner`'s memory) is freed through `LocalMem` below.
    let code = unsafe {
        GetSecurityInfo(
            handle,
            SE_KERNEL_OBJECT,
            OWNER_SECURITY_INFORMATION,
            Some(&mut owner as *mut PSID),
            None,
            None,
            None,
            Some(&mut sd as *mut PSECURITY_DESCRIPTOR),
        )
    };
    let _sd = LocalMem(sd.0);
    if code.is_err() {
        return Err(HostError::Os { op: "GetSecurityInfo", code: last_error() });
    }
    if owner.0.is_null() {
        return Err(HostError::Os { op: "GetSecurityInfo(owner)", code: 0 });
    }
    // SAFETY: both SIDs are valid for the call; `owner` points into `_sd`, alive until return.
    Ok(unsafe { EqualSid(owner, expected) }.is_ok())
}

fn require_owner(handle: HANDLE, user: PSID, object: &'static str) -> Result<(), HostError> {
    if owner_is(handle, user)? {
        Ok(())
    } else {
        Err(HostError::ForeignOwner { object })
    }
}

/// Size of the mapped region starting at `base`, as reported by the OS.
fn region_size(base: *const u8) -> Result<usize, HostError> {
    let mut mbi = MEMORY_BASIC_INFORMATION::default();
    // SAFETY: `base` is the base of a live view; `mbi` is a valid out buffer of the given size.
    let n = unsafe {
        VirtualQuery(Some(base as *const c_void), &mut mbi, std::mem::size_of::<MEMORY_BASIC_INFORMATION>())
    };
    if n == 0 {
        return Err(HostError::Os { op: "VirtualQuery", code: last_error() });
    }
    Ok(mbi.RegionSize)
}

/// Epoch of a previous header in an adopted section, or 0 if there is no usable one.
/// Only the verified region is read, and the header must be self-consistent within it; anything
/// else counts as garbage and yields 0 (fresh epoch, full re-init).
fn previous_epoch(base: *const u8, region: usize) -> u64 {
    if region < HEADER_SIZE {
        return 0;
    }
    // SAFETY: `region >= HEADER_SIZE` bytes starting at `base` are mapped and readable.
    let bytes = unsafe { std::slice::from_raw_parts(base, HEADER_SIZE) };
    match Header::decode(bytes) {
        Ok(h) if h.validate_layout(region).is_ok() => h.epoch.max(h.last_epoch),
        _ => 0,
    }
}

/// Liveness of a client process recorded in a slot.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Liveness {
    Alive,
    /// Exited, or the pid now belongs to a different process (creation time differs).
    Gone,
}

fn filetime_u64(ft: FILETIME) -> u64 {
    ((ft.dwHighDateTime as u64) << 32) | ft.dwLowDateTime as u64
}

/// Creation time of process `pid` (the value stored in a slot's `created` field), if readable.
pub fn process_creation_time(pid: u32) -> Option<u64> {
    // SAFETY: OpenProcess with query rights only; the handle is closed by OwnedHandle.
    let h = OwnedHandle(unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) }.ok()?);
    creation_of(h.raw())
}

fn creation_of(h: HANDLE) -> Option<u64> {
    let mut created = FILETIME::default();
    let mut exit = FILETIME::default();
    let mut kernel = FILETIME::default();
    let mut user = FILETIME::default();
    // SAFETY: `h` is a live process handle with query rights; the out buffers are valid.
    unsafe { GetProcessTimes(h, &mut created, &mut exit, &mut kernel, &mut user) }.ok()?;
    Some(filetime_u64(created))
}

/// Liveness of the process recorded as (`pid`, `created`). Access denied counts as alive: the
/// janitor never frees a slot it cannot prove dead.
pub fn liveness(pid: u32, created: u64) -> Liveness {
    // SYNCHRONIZE (0x0010_0000) | PROCESS_QUERY_LIMITED_INFORMATION (0x1000), for WaitForSingleObject.
    const QUERY_AND_SYNC: PROCESS_ACCESS_RIGHTS = PROCESS_ACCESS_RIGHTS(0x0010_1000);
    // SAFETY: OpenProcess with query/sync rights only; the handle is closed by OwnedHandle.
    match unsafe { OpenProcess(QUERY_AND_SYNC, false, pid) } {
        Err(e) => {
            if (e.code().0 as u32) & 0xFFFF == ERROR_INVALID_PARAMETER.0 {
                Liveness::Gone
            } else {
                Liveness::Alive
            }
        }
        Ok(h) => {
            let h = OwnedHandle(h);
            // SAFETY: `h` is a live process handle with SYNCHRONIZE.
            if unsafe { WaitForSingleObject(h.raw(), 0) } == WAIT_OBJECT_0 {
                return Liveness::Gone;
            }
            match creation_of(h.raw()) {
                Some(c) if c != created => Liveness::Gone,
                _ => Liveness::Alive,
            }
        }
    }
}

/// Frees every claimed slot whose owner process is gone.
fn janitor_pass(section: &Section) {
    for index in 0..MAX_SLOTS {
        let Some(info) = section.slot_info(index) else {
            continue;
        };
        if !info.claimed() || info.pid == 0 {
            continue;
        }
        if liveness(info.pid, info.created) == Liveness::Gone {
            // Compare-and-swap on the generation: a concurrent release or re-claim wins.
            section.free_slot(index, info.generation);
        }
    }
}

/// Background thread: bumps the heartbeat every 250 ms and runs the janitor about once a second,
/// until stop is requested or the shutdown event fires.
fn background_loop(section: Section, shutdown: usize, stop: Arc<AtomicBool>) {
    let mut tick: u32 = 0;
    while !stop.load(Ordering::Acquire) {
        section.heartbeat().fetch_add(1, Ordering::Release);
        // SAFETY: `shutdown` is an event handle kept open until after this thread is joined.
        let r: WAIT_EVENT = unsafe { WaitForSingleObject(HANDLE(shutdown as *mut c_void), HEARTBEAT_PERIOD_MS) };
        if r == WAIT_OBJECT_0 {
            break;
        }
        if r == WAIT_FAILED {
            // Stop beating: clients see a stale heartbeat and fail closed.
            break;
        }
        debug_assert!(r == WAIT_TIMEOUT);
        tick = tick.wrapping_add(1);
        if tick % JANITOR_EVERY_TICKS == 0 {
            janitor_pass(&section);
        }
    }
}

#[derive(Default)]
struct Policy {
    limiter: Option<RateLimiter>,
    auth: Authorizations,
    counters: Counters,
}

/// Running host. Owns the section view, events, heartbeat/janitor thread, policy state and the
/// single-instance mutex.
pub struct Host {
    // Field order matters for drop: the background thread is joined in `Drop::drop` before any
    // of these fields are released. The instance mutex is released last.
    section: Section,
    epoch: u64,
    clock: SystemClock,
    /// Serialises all host-side producers (every h2d ring) and numbers messages.
    send_seq: Mutex<u32>,
    /// Serialises the single host-side consumer of all d2h rings; holds the round-robin cursor.
    recv_cursor: Mutex<usize>,
    policy: Mutex<Policy>,
    dropped: [AtomicU64; MAX_SLOTS],
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
    shutdown_ev: OwnedHandle,
    h2d_ev: Vec<OwnedHandle>,
    d2h_ev: OwnedHandle,
    _view: View,
    _section_handle: OwnedHandle,
    _sd: LocalMem,
    _instance: OwnedHandle,
}

// SAFETY: `section` refers to the process-wide mapping, which lives as long as the Host. Shared
// state is behind a Mutex or atomic. Each ring has one host-side end, serialised by `send_seq`
// (producer) or `recv_cursor` (consumer).
unsafe impl Send for Host {}
// SAFETY: see the Send impl; shared references only reach the synchronised state.
unsafe impl Sync for Host {}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    // A poisoned lock only means another thread panicked; the state is still usable and we
    // must not panic across the C ABI, so recover the guard.
    m.lock().unwrap_or_else(|e| e.into_inner())
}

impl Host {
    /// Starts the host.
    ///
    /// 1. Takes the host-only single-instance mutex `Local\VEXTMIDI.v1.host`. If another live
    ///    host holds it, returns `AlreadyRunning`. The mutex dies with its owner process.
    /// 2. Creates the section and events, or adopts them if they already exist (clients may
    ///    still hold handles). Adopted objects must be owned by the current user
    ///    (`ForeignOwner` otherwise, nothing is modified). An adopted section must be at least
    ///    `SECTION_SIZE` bytes (`SectionTooSmall` otherwise, nothing is modified).
    /// 3. Re-initialises the whole section: every slot is free, every ring is empty, and the
    ///    header carries a new epoch, strictly greater than the previous one when that header is
    ///    self-consistent, otherwise a fresh random epoch. Claims from before are stale.
    /// 4. Starts the background thread: heartbeat every 250 ms, janitor about once a second.
    pub fn start() -> Result<Host, HostError> {
        let os = |op: &'static str| move |e: windows::core::Error| HostError::Os { op, code: e.code().0 as u32 };
        let user = current_user()?;
        let user_str = sid_string(user.sid())?;
        let sddl = wide(&restrictive_sddl(&user_str));
        let mut psd = PSECURITY_DESCRIPTOR::default();
        // SAFETY: `sddl` is NUL-terminated; `psd` receives a LocalAlloc'ed descriptor freed by `_sd`.
        unsafe { ConvertStringSecurityDescriptorToSecurityDescriptorW(PCWSTR(sddl.as_ptr()), SDDL_REVISION_1, &mut psd, None) }
            .map_err(os("ConvertStringSecurityDescriptorToSecurityDescriptorW"))?;
        let sd = LocalMem(psd.0);
        let sa = SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.0,
            bInheritHandle: false.into(),
        };

        // 1. Single instance.
        let mutex_name = wide(NAME_HOST_MUTEX);
        // SAFETY: GetLastError is reset so ALREADY_EXISTS reflects this call only.
        unsafe { SetLastError(WIN32_ERROR(0)) };
        // SAFETY: `sa` and the NUL-terminated name are valid for the call; not initially owned.
        let instance = OwnedHandle(
            unsafe { CreateMutexW(Some(&sa as *const SECURITY_ATTRIBUTES), false, PCWSTR(mutex_name.as_ptr())) }
                .map_err(os("CreateMutexW"))?,
        );
        if last_error() == ERROR_ALREADY_EXISTS.0 {
            return Err(HostError::AlreadyRunning);
        }

        // 2a. Section: create, or open the existing one.
        let section_name = wide(NAME_SECTION);
        // SAFETY: GetLastError is reset so ALREADY_EXISTS reflects this call only.
        unsafe { SetLastError(WIN32_ERROR(0)) };
        // SAFETY: invalid handle => anonymous-backed mapping; `sa` and the name are valid for the call.
        let section_handle = OwnedHandle(
            unsafe {
                CreateFileMappingW(
                    INVALID_HANDLE_VALUE,
                    Some(&sa as *const SECURITY_ATTRIBUTES),
                    PAGE_READWRITE,
                    0,
                    SECTION_SIZE as u32,
                    PCWSTR(section_name.as_ptr()),
                )
            }
            .map_err(os("CreateFileMappingW"))?,
        );
        let adopted = last_error() == ERROR_ALREADY_EXISTS.0;
        if adopted {
            require_owner(section_handle.raw(), user.sid(), "section")?;
        }

        // 2b. Events: create or adopt. Ownership of adopted ones is checked before anything is reset.
        let mut events_adopted = Vec::new();
        let (shutdown_ev, existed) = create_or_open_event(&sa, &wide(NAME_SHUTDOWN))?;
        events_adopted.push((shutdown_ev, existed, "shutdown"));
        let (d2h_ev, existed) = create_or_open_event(&sa, &wide(NAME_D2H))?;
        events_adopted.push((d2h_ev, existed, "d2h"));
        let mut h2d_ev = Vec::with_capacity(MAX_SLOTS);
        for slot in 0..MAX_SLOTS {
            let name = h2d_event_name(slot).ok_or(HostError::InvalidArgument)?;
            let (h, existed) = create_or_open_event(&sa, &wide(name))?;
            events_adopted.push((h, existed, name));
        }
        for (h, existed, name) in &events_adopted {
            if *existed {
                require_owner(h.raw(), user.sid(), *name)?;
            }
        }
        // Move the handles out in their fixed roles.
        let mut it = events_adopted.into_iter().map(|(h, _, _)| h);
        let shutdown_ev = it.next().ok_or(HostError::InvalidArgument)?;
        let d2h_ev = it.next().ok_or(HostError::InvalidArgument)?;
        h2d_ev.extend(it);
        for h in [&shutdown_ev, &d2h_ev].into_iter().chain(h2d_ev.iter()) {
            reset_event(h.raw())?;
        }

        // 2c. View of the whole section, its real size verified (never assumed).
        // SAFETY: `section_handle` is a live mapping handle; FILE_MAP_ALL_ACCESS is granted by our DACL.
        let view_addr = unsafe { MapViewOfFile(section_handle.raw(), FILE_MAP_ALL_ACCESS, 0, 0, 0) }.Value;
        if view_addr.is_null() {
            return Err(HostError::Os { op: "MapViewOfFile", code: last_error() });
        }
        let view = View(view_addr);
        let base = view_addr as *mut u8;
        let region = region_size(base)?;
        if region < SECTION_SIZE {
            return Err(HostError::SectionTooSmall { have: region, need: SECTION_SIZE });
        }

        // 3. Epoch and full re-initialisation (frees every slot, empties every ring).
        let prev = if adopted { previous_epoch(base, region) } else { 0 };
        let header = Header::new(next_epoch(prev), prev);
        // SAFETY: `base` is valid for `SECTION_SIZE` bytes (checked above) and 8-aligned; this
        // host is the only writer during initialisation, and clients re-validate after the epoch changes.
        unsafe { init_region(base, SECTION_SIZE, &header) }.map_err(HostError::Layout)?;
        // SAFETY: the same range is valid, initialised, and stays mapped while `view` lives.
        let section = unsafe { Section::from_raw(base, SECTION_SIZE) }.map_err(HostError::Layout)?;

        // 4. Background thread.
        let stop = Arc::new(AtomicBool::new(false));
        let stop_t = stop.clone();
        let shutdown_addr = shutdown_ev.raw().0 as usize;
        let thread = std::thread::Builder::new()
            .name("vextmidi-background".into())
            .spawn(move || background_loop(section, shutdown_addr, stop_t))
            .map_err(|_| HostError::Os { op: "spawn background", code: 0 })?;

        let clock = SystemClock(Instant::now());
        let now = clock.now_ms();
        Ok(Host {
            section,
            epoch: header.epoch,
            clock,
            send_seq: Mutex::new(0),
            recv_cursor: Mutex::new(0),
            policy: Mutex::new(Policy {
                limiter: Some(RateLimiter::new(now)),
                auth: Authorizations::new(),
                counters: Counters::default(),
            }),
            dropped: Default::default(),
            stop,
            thread: Some(thread),
            shutdown_ev,
            h2d_ev,
            d2h_ev,
            _view: view,
            _section_handle: section_handle,
            _sd: sd,
            _instance: instance,
        })
    }

    /// Stops the background thread, retires the epoch (re-validating clients fail closed) and
    /// releases the single-instance mutex. Handles held by clients keep the section alive; the
    /// next `start` adopts it.
    pub fn stop(self) {
        drop(self);
    }

    pub fn epoch(&self) -> u64 {
        self.epoch
    }

    /// Current heartbeat counter (for diagnostics and tests).
    pub fn heartbeat(&self) -> u64 {
        self.section.heartbeat().load(Ordering::Acquire)
    }

    /// Snapshot of the counters.
    pub fn counters(&self) -> Counters {
        lock(&self.policy).counters
    }

    /// Snapshot of one slot entry (as the host sees it now).
    pub fn slot_info(&self, slot: usize) -> Option<SlotInfo> {
        self.section.slot_info(slot)
    }

    /// Messages dropped for `slot` because its host->client ring was full.
    pub fn slot_dropped(&self, slot: usize) -> u64 {
        self.dropped.get(slot).map(|d| d.load(Ordering::Relaxed)).unwrap_or(0)
    }

    pub fn authorize(&self, id: &[u8]) -> Result<(), HostError> {
        let now = self.clock.now_ms();
        lock(&self.policy).auth.authorize(now, id).map_err(HostError::Auth)
    }

    pub fn revoke(&self, id: &[u8]) -> bool {
        lock(&self.policy).auth.revoke(id)
    }

    /// Broadcasts one message to every claimed slot whose INPUT_OPEN flag is set (host -> client).
    ///
    /// Kind is inferred: data starting with `F0` is a SysEx (at most `MAX_SYSEX_LOGICAL` bytes,
    /// must end with `F7`); otherwise it is a short message of 1 to 3 bytes. A full ring drops the
    /// message for that slot only (counted per slot) and never affects the other readers.
    /// Returns the number of slots that received it (0 when no input reader is open). Returns
    /// `Full` only if there were readers and every one of them was full.
    pub fn send_to_inputs(&self, data: &[u8]) -> Result<usize, HostError> {
        let kind = match data.first() {
            Some(0xF0) => {
                if data.len() < 2 || data.len() > MAX_SYSEX_LOGICAL || data[data.len() - 1] != 0xF7 {
                    return Err(HostError::InvalidArgument);
                }
                KIND_SYSEX
            }
            Some(_) if (1..=3).contains(&data.len()) => KIND_SHORT,
            _ => return Err(HostError::InvalidArgument),
        };
        let mut seq = lock(&self.send_seq);
        let mut targets = 0usize;
        let mut delivered = 0usize;
        let mut event_error = None;
        for slot in 0..MAX_SLOTS {
            let Some(info) = self.section.slot_info(slot) else {
                continue;
            };
            if !info.claimed() || info.flags & FLAG_INPUT_OPEN == 0 {
                continue;
            }
            targets += 1;
            let ring: Ring = self.section.ring_h2d(slot).ok_or(HostError::Layout(HeaderError::BadLayout))?;
            match ring.push(kind, 0, tag_sequence(info.generation, *seq), data) {
                Ok(()) => {
                    delivered += 1;
                    if let Err(e) = set_event(self.h2d_ev[slot].raw()) {
                        event_error.get_or_insert(e);
                    }
                }
                Err(PushError::Full) => {
                    self.dropped[slot].fetch_add(1, Ordering::Relaxed);
                }
                Err(PushError::TooBig) => return Err(HostError::InvalidArgument),
                Err(PushError::Corrupt) => {
                    Counters::bump(&mut lock(&self.policy).counters.corrupt);
                    self.section.free_slot(slot, info.generation);
                }
            }
        }
        *seq = seq.wrapping_add(1);
        drop(seq);
        {
            let mut p = lock(&self.policy);
            p.counters.sent = p.counters.sent.saturating_add(delivered as u64);
            if targets > 0 && delivered == 0 {
                Counters::bump(&mut p.counters.queue_full);
            }
        }
        if let Some(e) = event_error {
            return Err(e);
        }
        if targets > 0 && delivered == 0 {
            return Err(HostError::Full);
        }
        Ok(delivered)
    }

    /// Waits up to `timeout_ms` for the next message from any client's OUTPUT side
    /// (client -> host). Clients are polled round-robin, so a busy client cannot starve the
    /// others. The payload is copied into `buf`. Messages that fail the policy (oversize, rate
    /// limit, missing authorization for a VEXT request) are dropped and counted. Records left
    /// over from an earlier claim of a slot are discarded. A corrupt record frees its slot.
    /// Returns `Ok(None)` on timeout.
    pub fn recv_from_outputs(&self, buf: &mut [u8], timeout_ms: u32) -> Result<Option<Received>, HostError> {
        let deadline = Instant::now() + Duration::from_millis(timeout_ms as u64);
        loop {
            let popped = {
                let mut cursor = lock(&self.recv_cursor);
                self.pop_next(&mut cursor, buf)?
            };
            if let Some((slot, rec)) = popped {
                if let Some(out) = self.admit(slot, rec.kind, rec.len, buf)? {
                    return Ok(Some(out));
                }
                // Dropped record (control, unknown, empty, rate-limited, ...). Keep the deadline
                // bounded even if records keep arriving.
                if Instant::now() >= deadline {
                    return Ok(None);
                }
                continue;
            }
            let now = Instant::now();
            if now >= deadline {
                return Ok(None);
            }
            let remaining = (deadline - now).as_millis().min(u32::MAX as u128) as u32;
            // SAFETY: the event handle is owned by self and outlives this call.
            let r = unsafe { WaitForSingleObject(self.d2h_ev.raw(), remaining) };
            if r == WAIT_FAILED {
                return Err(HostError::Os { op: "WaitForSingleObject", code: last_error() });
            }
            // WAIT_OBJECT_0 or WAIT_TIMEOUT: loop and poll again; the deadline check above ends it.
        }
    }

    /// Takes the next record from the claimed, output-open slots, starting after `cursor`.
    fn pop_next(&self, cursor: &mut usize, buf: &mut [u8]) -> Result<Option<(usize, Record)>, HostError> {
        for k in 0..MAX_SLOTS {
            let slot = (*cursor + k) % MAX_SLOTS;
            let Some(info) = self.section.slot_info(slot) else {
                continue;
            };
            if !info.claimed() || info.flags & FLAG_OUTPUT_OPEN == 0 {
                continue;
            }
            let ring = self.section.ring_d2h(slot).ok_or(HostError::Layout(HeaderError::BadLayout))?;
            loop {
                match ring.pop(buf) {
                    Ok(None) => break,
                    Ok(Some(rec)) => {
                        // Generation read after the pop: a record exists only after its claim.
                        let current = self.section.slot_info(slot).map(|s| s.generation);
                        if current != Some(sequence_generation(rec.sequence)) {
                            continue; // left over from an earlier claim
                        }
                        *cursor = (slot + 1) % MAX_SLOTS;
                        return Ok(Some((slot, rec)));
                    }
                    Err(PopError::BufferTooSmall) => return Err(HostError::BufferTooSmall),
                    Err(PopError::Corrupt) => {
                        Counters::bump(&mut lock(&self.policy).counters.corrupt);
                        self.section.free_slot(slot, info.generation);
                        break;
                    }
                }
            }
        }
        Ok(None)
    }

    /// Applies the policy to a record just popped into `buf[..len]`.
    fn admit(&self, slot: usize, kind: u16, len: usize, buf: &[u8]) -> Result<Option<Received>, HostError> {
        let now = self.clock.now_ms();
        let mut p = lock(&self.policy);
        // Only MIDI kinds reach the caller. Driver control records (WinMM reset, etc.) are signals
        // to the host, not MIDI: they are counted and never charged to the rate limiter.
        match kind {
            KIND_SHORT | KIND_SYSEX => {}
            KIND_CONTROL => {
                Counters::bump(&mut p.counters.control);
                return Ok(None);
            }
            _ => {
                Counters::bump(&mut p.counters.unknown_kind);
                return Ok(None);
            }
        }
        // A zero-length MIDI record would reach clients as an invalid message size; drop it.
        if len == 0 {
            Counters::bump(&mut p.counters.empty);
            return Ok(None);
        }
        if kind == KIND_SYSEX && !policy::sysex_len_ok(len) {
            Counters::bump(&mut p.counters.oversize);
            return Ok(None);
        }
        let limiter = p.limiter.get_or_insert_with(|| RateLimiter::new(now));
        if limiter.charge(now, len).is_err() {
            Counters::bump(&mut p.counters.rate_limited);
            return Ok(None);
        }
        if let Some(id) = vext_request_id(&buf[..len]) {
            if p.auth.consume(now, id).is_err() {
                Counters::bump(&mut p.counters.unauthorized);
                return Ok(None);
            }
        }
        Counters::bump(&mut p.counters.received);
        Ok(Some(Received { slot, kind, len }))
    }

    /// Writes the stats JSON: the counters plus a `slots` array with one entry per slot.
    pub fn stats_json(&self, buf: &mut [u8]) -> Option<usize> {
        let counters = lock(&self.policy).counters;
        let mut slots = [SlotStat::default(); MAX_SLOTS];
        for (slot, out) in slots.iter_mut().enumerate() {
            if let Some(info) = self.section.slot_info(slot) {
                *out = SlotStat {
                    slot,
                    state: info.state,
                    pid: info.pid,
                    flags: info.flags,
                    dropped: self.dropped[slot].load(Ordering::Relaxed),
                    generation: info.generation,
                };
            }
        }
        counters.write_json_with_slots(&slots, buf)
    }
}

/// For a VEXT request `F0 7D 'V' 'E' 'X' 'T' 01 <32 lowercase hex> ... F7`, returns the 32-byte id.
fn vext_request_id(msg: &[u8]) -> Option<&[u8]> {
    const PREFIX: &[u8] = &[0xF0, 0x7D, b'V', b'E', b'X', b'T', 0x01];
    if msg.len() < PREFIX.len() + 32 || !msg.starts_with(PREFIX) {
        return None;
    }
    Some(&msg[PREFIX.len()..PREFIX.len() + 32])
}

impl Drop for Host {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        let _ = set_event(self.shutdown_ev.raw());
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
        // Thread stopped: keep the epoch in last_epoch and zero it (re-validating clients fail).
        // The view is still mapped here; its guard is dropped after this body runs.
        self.section.retire_epoch();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::Security::Authorization::ConvertStringSidToSidW;

    /// Owner check against our own object: the current user owns it, SYSTEM does not.
    #[test]
    fn owner_check_distinguishes_users() {
        let user = current_user().unwrap();
        let name = wide(r"Local\VEXTMIDI.v1.unit-owner-test");
        let (h, existed) = create_or_open_event(
            &SECURITY_ATTRIBUTES { nLength: 0, lpSecurityDescriptor: std::ptr::null_mut(), bInheritHandle: false.into() },
            &name,
        )
        .unwrap();
        assert!(!existed);
        assert!(owner_is(h.raw(), user.sid()).unwrap(), "creator owns its object");

        let mut system = PSID::default();
        let sys = wide("S-1-5-18");
        // SAFETY: NUL-terminated SID string; `system` receives a LocalAlloc'ed SID freed below.
        unsafe { ConvertStringSidToSidW(PCWSTR(sys.as_ptr()), &mut system) }.unwrap();
        let _mem = LocalMem(system.0);
        assert!(!owner_is(h.raw(), system).unwrap(), "SYSTEM is not the owner of a user-created object");
    }

    #[test]
    fn liveness_of_this_process_is_alive_and_of_a_bogus_pid_is_gone() {
        let me = std::process::id();
        let created = process_creation_time(me).expect("own creation time");
        assert_eq!(liveness(me, created), Liveness::Alive);
        assert_eq!(liveness(me, created.wrapping_add(1)), Liveness::Gone, "pid reuse detected");
        // A pid that cannot exist (above the 32-bit pid space in practice).
        assert_eq!(liveness(0xFFFF_FFF0, 1), Liveness::Gone);
    }
}
