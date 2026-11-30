//! C ABI for Python ctypes. Every export validates its pointers and lengths, catches panics and
//! returns a code; nothing unwinds across the boundary.
//!
//! Return codes (all `i32`):
//! - `>= 0` success. For `vextmidi_host_poll` it is the number of bytes written (0 = timeout, no
//!   message; otherwise `buf[0]` is the record kind and `buf[1..n]` the payload). For
//!   `vextmidi_host_send` it is the number of client slots that received the message (0 when no
//!   client has its INPUT side open).
//! - `VEXTMIDI_ERR_ARG` (-1): null pointer, zero or oversized length.
//! - `VEXTMIDI_ERR_BUFFER_TOO_SMALL` (-2): output buffer too small; the message is kept queued.
//! - `VEXTMIDI_ERR_CORRUPT` (-3): shared-memory record failed its bounds or CRC checks.
//! - `VEXTMIDI_ERR_OS` (-4): a Windows call failed; see `vextmidi_host_last_error`.
//! - `VEXTMIDI_ERR_FULL` (-7): the outbound ring has no room; retry later.
//! - `VEXTMIDI_ERR_INVALID` (-8): message shape refused (see `Host::send_to_inputs`).
//! - `VEXTMIDI_ERR_AUTH` (-9): request id malformed or authorization table full.
//! - `VEXTMIDI_ERR_ALREADY_RUNNING` (-10): another live host holds the single-instance mutex
//!   `Local\VEXTMIDI.v1.host` (`start` only). Clients holding the section or events do NOT cause
//!   this: a start after a crash or a stop adopts the existing objects.
//! - `VEXTMIDI_ERR_LAYOUT` (-11): internal layout check failed (a bug; should not happen).
//! - `VEXTMIDI_ERR_PANIC` (-12): an internal panic was caught.
//! - `VEXTMIDI_ERR_SECTION_TOO_SMALL` (-13): `start` found an existing section smaller than the
//!   protocol needs. It was not touched; the caller must report it (it cannot be fixed in place).
//! - `VEXTMIDI_ERR_FOREIGN_OWNER` (-14): `start` found an existing section or event (left by a
//!   previous host or still held by a client) whose owner is not the current user. Adopting it
//!   would trust objects another account controls, so nothing was modified and the start is
//!   refused. `vextmidi_host_last_error` tells this apart from the other codes.
//!
//! Slot protocol: a client claims one of 8 slots (see the proto crate). `vextmidi_host_send`
//! broadcasts to every slot with its INPUT side open; `vextmidi_host_poll` returns the next
//! message from any slot's OUTPUT side, round-robin. `vextmidi_host_stats_json` adds a `slots`
//! array with per-slot state, pid, flags, dropped count and generation.
//!
//! `vextmidi_host_start` returns NULL on failure and records the code for
//! `vextmidi_host_last_error` (thread-local). The handle must not be used after `_stop`.

use crate::win::{Host, HostError};
use crate::policy::AuthError;
use vextmidi_proto::MAX_MESSAGE;
use std::cell::Cell;
use std::panic::{catch_unwind, AssertUnwindSafe};

pub const VEXTMIDI_OK: i32 = 0;
pub const VEXTMIDI_ERR_ARG: i32 = -1;
pub const VEXTMIDI_ERR_BUFFER_TOO_SMALL: i32 = -2;
pub const VEXTMIDI_ERR_CORRUPT: i32 = -3;
pub const VEXTMIDI_ERR_OS: i32 = -4;
pub const VEXTMIDI_ERR_FULL: i32 = -7;
pub const VEXTMIDI_ERR_INVALID: i32 = -8;
pub const VEXTMIDI_ERR_AUTH: i32 = -9;
pub const VEXTMIDI_ERR_ALREADY_RUNNING: i32 = -10;
pub const VEXTMIDI_ERR_LAYOUT: i32 = -11;
pub const VEXTMIDI_ERR_PANIC: i32 = -12;
pub const VEXTMIDI_ERR_SECTION_TOO_SMALL: i32 = -13;
pub const VEXTMIDI_ERR_FOREIGN_OWNER: i32 = -14;

/// Length of a request id on the C side (32 lowercase hex characters).
const ID_LEN: usize = crate::policy::REQUEST_ID_LEN;

thread_local! {
    static LAST_ERROR: Cell<i32> = const { Cell::new(VEXTMIDI_OK) };
}

fn set_last(code: i32) -> i32 {
    LAST_ERROR.with(|c| c.set(code));
    code
}

fn code_of(e: HostError) -> i32 {
    match e {
        HostError::AlreadyRunning => VEXTMIDI_ERR_ALREADY_RUNNING,
        HostError::SectionTooSmall { .. } => VEXTMIDI_ERR_SECTION_TOO_SMALL,
        HostError::ForeignOwner { .. } => VEXTMIDI_ERR_FOREIGN_OWNER,
        HostError::Os { .. } => VEXTMIDI_ERR_OS,
        HostError::Layout(_) => VEXTMIDI_ERR_LAYOUT,
        HostError::InvalidArgument => VEXTMIDI_ERR_INVALID,
        HostError::Full => VEXTMIDI_ERR_FULL,
        HostError::Corrupt => VEXTMIDI_ERR_CORRUPT,
        HostError::BufferTooSmall => VEXTMIDI_ERR_BUFFER_TOO_SMALL,
        HostError::Auth(AuthError::Malformed | AuthError::Full | AuthError::NotAuthorized) => VEXTMIDI_ERR_AUTH,
    }
}

/// Runs `f`, converting a panic into `VEXTMIDI_ERR_PANIC`.
fn guarded<F: FnOnce() -> i32>(f: F) -> i32 {
    match catch_unwind(AssertUnwindSafe(f)) {
        // Non-negative results (including byte counts) are not errors.
        Ok(code) if code >= 0 => {
            set_last(VEXTMIDI_OK);
            code
        }
        Ok(code) => set_last(code),
        Err(_) => set_last(VEXTMIDI_ERR_PANIC),
    }
}

/// Borrows a `Host` from a handle.
///
/// # Safety
/// `h` must be NULL or a pointer returned by `vextmidi_host_start` that has not been stopped.
unsafe fn host_ref<'a>(h: *mut Host) -> Option<&'a Host> {
    if h.is_null() {
        None
    } else {
        // SAFETY: per the caller contract `h` came from `Box::into_raw` in `vextmidi_host_start`
        // and is alive until `vextmidi_host_stop`; shared access only (Host is Sync).
        Some(unsafe { &*h })
    }
}

/// Borrows `len` bytes at `ptr` after checking for NULL and the length bound.
///
/// # Safety
/// If `ptr` is non-null, it must be valid for reads of `len` bytes for the duration of the call.
unsafe fn bytes_at<'a>(ptr: *const u8, len: usize) -> Option<&'a [u8]> {
    if ptr.is_null() || len == 0 || len > MAX_MESSAGE {
        None
    } else {
        // SAFETY: non-null and length bounded above; validity of the memory is the caller's
        // obligation (documented on the export).
        Some(unsafe { std::slice::from_raw_parts(ptr, len) })
    }
}

/// Borrows a mutable output buffer after checking for NULL and a positive capacity.
///
/// # Safety
/// If `ptr` is non-null, it must be valid for writes of `cap` bytes for the duration of the call.
unsafe fn out_at<'a>(ptr: *mut u8, cap: usize) -> Option<&'a mut [u8]> {
    if ptr.is_null() || cap == 0 || cap > MAX_MESSAGE + 1 {
        None
    } else {
        // SAFETY: non-null and bounded; validity is the caller's obligation (documented).
        Some(unsafe { std::slice::from_raw_parts_mut(ptr, cap) })
    }
}

/// Starts the host: takes the single-instance mutex, creates or adopts the section and events
/// (clients may still hold them), re-initialises the header with a new epoch, starts the
/// heartbeat. Returns NULL on failure; the code is available from `vextmidi_host_last_error`.
#[no_mangle]
pub extern "C" fn vextmidi_host_start() -> *mut Host {
    let r = catch_unwind(|| match Host::start() {
        Ok(h) => {
            set_last(VEXTMIDI_OK);
            Box::into_raw(Box::new(h))
        }
        Err(e) => {
            set_last(code_of(e));
            std::ptr::null_mut()
        }
    });
    match r {
        Ok(p) => p,
        Err(_) => {
            set_last(VEXTMIDI_ERR_PANIC);
            std::ptr::null_mut()
        }
    }
}

/// Stops the host and releases the handle. NULL is ignored.
///
/// # Safety
/// `h` must be NULL or a handle from `vextmidi_host_start` not yet stopped.
#[no_mangle]
pub unsafe extern "C" fn vextmidi_host_stop(h: *mut Host) {
    if h.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: `h` came from `Box::into_raw` and is stopped exactly once (caller contract);
        // `Box::from_raw` reclaims it and dropping it joins the heartbeat thread.
        let b = unsafe { Box::from_raw(h) };
        b.stop();
    }));
}

/// Queues one message for the driver's INPUT side. Kind inferred as in `Host::send_to_inputs`.
///
/// # Safety
/// `h` must be a live handle; `ptr` must be valid for `len` bytes (NULL is refused).
#[no_mangle]
pub unsafe extern "C" fn vextmidi_host_send(h: *mut Host, ptr: *const u8, len: usize) -> i32 {
    guarded(|| {
        // SAFETY: forwarded caller contracts for `h` and `ptr`.
        let (Some(host), Some(data)) = (unsafe { host_ref(h) }, unsafe { bytes_at(ptr, len) }) else {
            return VEXTMIDI_ERR_ARG;
        };
        match host.send_to_inputs(data) {
            Ok(n) => n as i32,
            Err(e) => code_of(e),
        }
    })
}

/// Waits up to `timeout_ms` for one policy-checked message from the driver's OUTPUT side.
/// Returns 0 on timeout; otherwise the number of bytes written: `buf[0]` is the kind and
/// `buf[1..n]` the payload. `cap` must hold the largest message plus the kind byte (65536).
///
/// # Safety
/// `h` must be a live handle; `buf` must be valid for writes of `cap` bytes.
#[no_mangle]
pub unsafe extern "C" fn vextmidi_host_poll(h: *mut Host, buf: *mut u8, cap: usize, timeout_ms: i32) -> i32 {
    guarded(|| {
        // SAFETY: forwarded caller contracts for `h` and `buf`.
        let (Some(host), Some(out)) = (unsafe { host_ref(h) }, unsafe { out_at(buf, cap) }) else {
            return VEXTMIDI_ERR_ARG;
        };
        if out.len() < 2 {
            return VEXTMIDI_ERR_ARG;
        }
        let timeout = timeout_ms.clamp(0, 60_000) as u32;
        let (kind_slot, payload) = out.split_at_mut(1);
        match host.recv_from_outputs(payload, timeout) {
            Ok(None) => VEXTMIDI_OK,
            Ok(Some(rec)) => {
                kind_slot[0] = rec.kind as u8;
                (1 + rec.len) as i32
            }
            Err(e) => code_of(e),
        }
    })
}

/// Grants one 32-character lowercase hex request id (30 s, one use).
///
/// # Safety
/// `h` must be a live handle; `id` must be valid for reads of 32 bytes.
#[no_mangle]
pub unsafe extern "C" fn vextmidi_host_authorize(h: *mut Host, id: *const u8) -> i32 {
    guarded(|| {
        // SAFETY: forwarded caller contracts for `h`; `id` is read for exactly ID_LEN bytes.
        let (Some(host), Some(id)) = (unsafe { host_ref(h) }, unsafe { bytes_at(id, ID_LEN) }) else {
            return VEXTMIDI_ERR_ARG;
        };
        match host.authorize(id) {
            Ok(()) => VEXTMIDI_OK,
            Err(e) => code_of(e),
        }
    })
}

/// Withdraws a pending authorization. Returns 1 if it was pending, 0 if not, negative on error.
///
/// # Safety
/// `h` must be a live handle; `id` must be valid for reads of 32 bytes.
#[no_mangle]
pub unsafe extern "C" fn vextmidi_host_revoke(h: *mut Host, id: *const u8) -> i32 {
    guarded(|| {
        // SAFETY: forwarded caller contracts.
        let (Some(host), Some(id)) = (unsafe { host_ref(h) }, unsafe { bytes_at(id, ID_LEN) }) else {
            return VEXTMIDI_ERR_ARG;
        };
        i32::from(host.revoke(id))
    })
}

/// Writes the counters and the per-slot array as one ASCII JSON object. Returns the byte count,
/// or -2 if `cap` is too small.
///
/// # Safety
/// `h` must be a live handle; `buf` must be valid for writes of `cap` bytes.
#[no_mangle]
pub unsafe extern "C" fn vextmidi_host_stats_json(h: *mut Host, buf: *mut u8, cap: usize) -> i32 {
    guarded(|| {
        // SAFETY: forwarded caller contracts for `h`.
        let Some(host) = (unsafe { host_ref(h) }) else {
            return VEXTMIDI_ERR_ARG;
        };
        if buf.is_null() || cap == 0 || cap > 1 << 20 {
            return VEXTMIDI_ERR_ARG;
        }
        // SAFETY: NULL and bounds were checked; validity is the caller's obligation.
        let out = unsafe { std::slice::from_raw_parts_mut(buf, cap) };
        match host.stats_json(out) {
            Some(n) => n as i32,
            None => VEXTMIDI_ERR_BUFFER_TOO_SMALL,
        }
    })
}

/// Code of the last failed call on this thread (`VEXTMIDI_OK` after success).
#[no_mangle]
pub extern "C" fn vextmidi_host_last_error() -> i32 {
    LAST_ERROR.with(|c| c.get())
}
