//! Win32 side of the shared section: hand-declared kernel32 calls, the mapping of the host's
//! section, and a claim on one slot of it. Everything here is driven under the driver lock.
//!
//! Protocol and layout come from `vextmidi_proto`; this module only does the OS calls.
#![allow(non_snake_case)]

use core::ffi::c_void;
use core::ptr;

use vextmidi_proto::{
    h2d_event_name, ClientError, Record, Section, SlotId, MAX_MESSAGE, NAME_D2H, NAME_HOST_MUTEX, NAME_SECTION,
    SECTION_SIZE,
};

/// A Win32 HANDLE (or a null pointer on failure, which is what the Open* calls return).
pub type Handle = *mut c_void;

const FILE_MAP_ALL_ACCESS: u32 = 0x000F_001F;
const SYNCHRONIZE: u32 = 0x0010_0000;
const EVENT_MODIFY_STATE: u32 = 0x0002;
/// Bounded wait used by every blocking call in the driver.
pub const WAIT_MS: u32 = 100;
/// A host whose heartbeat has not moved for this long is treated as gone.
pub const HEARTBEAT_STALE_MS: u64 = 1_500;

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct FileTime {
    pub low: u32,
    pub high: u32,
}

/// MEMORY_BASIC_INFORMATION (winnt.h). The x64 SDK layout has a WORD PartitionId after
/// AllocationProtect; the x86 layout does not (matches windows-rs 0.62 metadata). Only
/// `region_size` is read.
#[cfg(target_pointer_width = "64")]
#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct MemoryBasicInformation {
    pub base_address: usize,
    pub allocation_base: usize,
    pub allocation_protect: u32,
    pub partition_id: u16,
    pub region_size: usize,
    pub state: u32,
    pub protect: u32,
    pub ty: u32,
}

#[cfg(target_pointer_width = "32")]
#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct MemoryBasicInformation {
    pub base_address: usize,
    pub allocation_base: usize,
    pub allocation_protect: u32,
    pub region_size: usize,
    pub state: u32,
    pub protect: u32,
    pub ty: u32,
}

#[link(name = "kernel32")]
extern "system" {
    fn OpenFileMappingW(access: u32, inherit: i32, name: *const u16) -> Handle;
    fn MapViewOfFile(h: Handle, access: u32, off_hi: u32, off_lo: u32, bytes: usize) -> *mut c_void;
    fn UnmapViewOfFile(base: *const c_void) -> i32;
    fn VirtualQuery(addr: *const c_void, info: *mut MemoryBasicInformation, len: usize) -> usize;
    fn OpenMutexW(access: u32, inherit: i32, name: *const u16) -> Handle;
    fn OpenEventW(access: u32, inherit: i32, name: *const u16) -> Handle;
    fn SetEvent(h: Handle) -> i32;
    fn WaitForSingleObject(h: Handle, ms: u32) -> u32;
    fn CloseHandle(h: Handle) -> i32;
    fn GetCurrentProcessId() -> u32;
    fn GetCurrentProcess() -> Handle;
    fn GetProcessTimes(h: Handle, created: *mut FileTime, exit: *mut FileTime, kernel: *mut FileTime, user: *mut FileTime) -> i32;
    fn GetTickCount64() -> u64;
    fn Sleep(ms: u32);
}

/// WaitForSingleObject result: the object was signalled.
pub const WAIT_OBJECT_0: u32 = 0;
/// WaitForSingleObject result: the timeout elapsed.
pub const WAIT_TIMEOUT: u32 = 0x0000_0102;
/// WaitForSingleObject result: the handle is invalid (a bug if it ever happens).
pub const WAIT_FAILED: u32 = 0xFFFF_FFFF;

/// Sleeps for at most `ms` milliseconds.
pub fn sleep_ms(ms: u32) {
    // SAFETY: plain integer argument, no pointers.
    unsafe { Sleep(ms) }
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(core::iter::once(0)).collect()
}

/// Milliseconds since boot, monotonic. Used only for heartbeat staleness.
pub fn now_ms() -> u64 {
    // SAFETY: no arguments; returns a plain integer.
    unsafe { GetTickCount64() }
}

/// Waits on an event for at most `ms`. Returns WAIT_OBJECT_0, WAIT_TIMEOUT or WAIT_FAILED.
pub fn wait_event(h: Handle, ms: u32) -> u32 {
    // SAFETY: `h` is an event handle the caller owns and has not closed.
    unsafe { WaitForSingleObject(h, ms) }
}

/// True when the host's mutex exists. A dead host's mutex disappears with its process.
pub fn host_mutex_present() -> bool {
    let name = wide(NAME_HOST_MUTEX);
    // SAFETY: NUL-terminated name, valid for the call.
    let h = unsafe { OpenMutexW(SYNCHRONIZE, 0, name.as_ptr()) };
    if h.is_null() {
        return false;
    }
    // SAFETY: `h` was returned by OpenMutexW and is closed exactly once here.
    unsafe { CloseHandle(h) };
    true
}

/// Creation time of this process as stored in a slot (FILETIME as u64), or None.
pub fn own_creation_time() -> Option<u64> {
    let mut created = FileTime::default();
    let mut exit = FileTime::default();
    let mut kernel = FileTime::default();
    let mut user = FileTime::default();
    // SAFETY: the pseudo-handle from GetCurrentProcess needs no closing; out buffers are valid.
    let ok = unsafe { GetProcessTimes(GetCurrentProcess(), &mut created, &mut exit, &mut kernel, &mut user) };
    if ok == 0 {
        return None;
    }
    Some(((created.high as u64) << 32) | created.low as u64)
}

/// This process id (what the janitor checks for liveness with the creation time).
pub fn own_pid() -> u32 {
    // SAFETY: no arguments.
    unsafe { GetCurrentProcessId() }
}

/// Why a section could not be opened.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Absent {
    /// The host mutex is gone (host not running).
    NoHost,
    /// The section object does not exist or cannot be mapped.
    NoSection,
    /// The section is smaller than the protocol requires.
    TooSmall,
    /// The header failed validation, or the epoch is zero (host stopped).
    BadHeader,
}

/// A mapped view of the host's section. Unmaps and closes its handle on drop.
pub struct Mapped {
    handle: Handle,
    view: *mut u8,
    pub section: Section,
    pub epoch: u64,
}

// SAFETY: the view and handle are process-wide resources with no thread affinity; all shared
// access goes through `Section`, which is itself Send + Sync by protocol design.
unsafe impl Send for Mapped {}

impl Mapped {
    /// Opens, maps and validates the section. Fails fast when the host is absent.
    pub fn open() -> Result<Mapped, Absent> {
        if !host_mutex_present() {
            return Err(Absent::NoHost);
        }
        let name = wide(NAME_SECTION);
        // SAFETY: NUL-terminated name valid for the call.
        let handle = unsafe { OpenFileMappingW(FILE_MAP_ALL_ACCESS, 0, name.as_ptr()) };
        if handle.is_null() {
            return Err(Absent::NoSection);
        }
        // SAFETY: live mapping handle; a zero length maps the whole section.
        let view = unsafe { MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, 0) } as *mut u8;
        if view.is_null() {
            // SAFETY: `handle` came from OpenFileMappingW and is closed once here.
            unsafe { CloseHandle(handle) };
            return Err(Absent::NoSection);
        }
        let fail = |e: Absent| -> Result<Mapped, Absent> {
            // SAFETY: `view` and `handle` are ours and released exactly once on this path.
            unsafe {
                UnmapViewOfFile(view as *const c_void);
                CloseHandle(handle);
            }
            Err(e)
        };
        let mut info = MemoryBasicInformation::default();
        // SAFETY: `view` is live; `info` is a valid out buffer of exactly its size.
        let got = unsafe {
            VirtualQuery(view as *const c_void, &mut info, core::mem::size_of::<MemoryBasicInformation>())
        };
        if got == 0 {
            return fail(Absent::NoSection);
        }
        // Never trust the header for the size: the mapping's real length decides.
        if info.region_size < SECTION_SIZE {
            return fail(Absent::TooSmall);
        }
        // SAFETY: the view is 8-aligned (page aligned) and valid for region_size bytes, which the
        // OS just reported, and it stays mapped for as long as this `Mapped` lives.
        let section = match unsafe { Section::from_raw(view, info.region_size) } {
            Ok(s) => s,
            Err(_) => return fail(Absent::BadHeader),
        };
        let header = match section.header() {
            Ok(h) => h,
            Err(_) => return fail(Absent::BadHeader),
        };
        if header.validate(info.region_size, None).is_err() {
            return fail(Absent::BadHeader);
        }
        Ok(Mapped { handle, view, section, epoch: header.epoch })
    }
}

impl Drop for Mapped {
    fn drop(&mut self) {
        // SAFETY: view and handle were obtained in `open` and are released exactly once.
        unsafe {
            UnmapViewOfFile(self.view as *const c_void);
            CloseHandle(self.handle);
        }
    }
}

/// Why a claim failed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClaimError {
    /// Every slot is taken.
    Full,
    /// The section refused the claim (no live epoch, own pid unreadable, event missing).
    Refused,
}

/// A claimed slot of an attached section: the mapping, the claim, and the shared d2h event.
pub struct Attachment {
    mapped: Mapped,
    pub id: SlotId,
    d2h: Handle,
    seq: u32,
    last_heartbeat: u64,
    last_change_ms: u64,
}

// SAFETY: see `Mapped`. The event handle is only used under the driver lock.
unsafe impl Send for Attachment {}

impl Attachment {
    /// Claims a slot for this process on `mapped` and opens the shared d2h event.
    pub fn claim(mapped: Mapped) -> Result<Attachment, ClaimError> {
        let created = own_creation_time().ok_or(ClaimError::Refused)?;
        let id = mapped.section.claim(own_pid(), created).ok_or(ClaimError::Full)?;
        let name = wide(NAME_D2H);
        // SAFETY: NUL-terminated name valid for the call.
        let d2h = unsafe { OpenEventW(EVENT_MODIFY_STATE, 0, name.as_ptr()) };
        if d2h.is_null() {
            mapped.section.release(&id);
            return Err(ClaimError::Refused);
        }
        let now = now_ms();
        let heartbeat = mapped.section.heartbeat().load(core::sync::atomic::Ordering::Acquire);
        Ok(Attachment { mapped, id, d2h, seq: 0, last_heartbeat: heartbeat, last_change_ms: now })
    }

    /// Sets the INPUT_OPEN / OUTPUT_OPEN flags of this claim. False if the claim is stale.
    pub fn set_flags(&self, flags: u32) -> bool {
        self.mapped.section.set_flags(&self.id, flags).is_ok()
    }

    /// True while the claim is still live: host mutex present, same epoch and generation,
    /// nonzero epoch, and a heartbeat that moved recently (the host beats every 250 ms).
    pub fn valid(&mut self) -> bool {
        if !host_mutex_present() {
            return false;
        }
        if self.mapped.section.validate_claim(&self.id).is_err() {
            return false;
        }
        if self.mapped.section.epoch() != self.id.epoch || self.id.epoch == 0 {
            return false;
        }
        let now = now_ms();
        let hb = self.mapped.section.heartbeat().load(core::sync::atomic::Ordering::Acquire);
        if hb != self.last_heartbeat {
            self.last_heartbeat = hb;
            self.last_change_ms = now;
        }
        now.saturating_sub(self.last_change_ms) <= HEARTBEAT_STALE_MS
    }

    /// Client -> host: pushes one record tagged with this claim's generation, then signals d2h.
    /// `Err(Push(Full))` means the ring is full: the caller drops and counts the message.
    pub fn push(&mut self, kind: u16, payload: &[u8]) -> Result<(), ClientError> {
        self.seq = self.seq.wrapping_add(1);
        self.mapped.section.client_push(&self.id, kind, 0, self.seq, payload)?;
        // SAFETY: `d2h` is open until Drop. A failed SetEvent only delays the host's next wake-up,
        // which its own bounded wait covers, so the result is ignored.
        unsafe { SetEvent(self.d2h) };
        Ok(())
    }

    /// Host -> client: pops the next live record into `buf` (discarding stale generations).
    pub fn pop(&self, buf: &mut [u8]) -> Result<Option<Record>, ClientError> {
        self.mapped.section.client_pop(&self.id, buf)
    }

    /// Opens this slot's host->client event (the worker waits on it). Caller closes it.
    pub fn open_h2d(&self) -> Handle {
        open_h2d_event(self.id.index)
    }
}

/// Opens the h2d event of slot `index` with SYNCHRONIZE only. Null on failure.
pub fn open_h2d_event(index: usize) -> Handle {
    let Some(name) = h2d_event_name(index) else {
        return ptr::null_mut();
    };
    let name = wide(name);
    // SAFETY: NUL-terminated name valid for the call.
    unsafe { OpenEventW(SYNCHRONIZE, 0, name.as_ptr()) }
}

/// Closes a handle returned by `open_h2d_event`.
pub fn close_handle(h: Handle) {
    if !h.is_null() {
        // SAFETY: `h` was opened by this module and is closed once by the caller.
        unsafe { CloseHandle(h) };
    }
}

impl Drop for Attachment {
    fn drop(&mut self) {
        // Stale claims are refused by `release`, which is the intended outcome after a restart.
        let _ = self.mapped.section.release(&self.id);
        // SAFETY: `d2h` was opened in `claim` and is closed exactly once here.
        unsafe { CloseHandle(self.d2h) };
        // `mapped` unmaps after this, when its own Drop runs.
    }
}

/// Largest record the driver accepts from the host (payload bytes).
pub const MAX_RECORD: usize = MAX_MESSAGE;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn region_size_offset_matches_the_sdk() {
        #[cfg(target_pointer_width = "64")]
        assert_eq!(core::mem::offset_of!(MemoryBasicInformation, region_size), 24);
        #[cfg(target_pointer_width = "32")]
        assert_eq!(core::mem::offset_of!(MemoryBasicInformation, region_size), 12);
    }
}


/// Serialises the unit tests that start an in-process host (the section name is machine-wide).
#[cfg(test)]
pub static HOST_TEST_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
