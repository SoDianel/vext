//! C entry points of vextmidi.dll: `DriverProc`, `modMessage`, `midMessage`.
//!
//! This is the only layer with raw pointers and Win32 calls. It validates every client pointer,
//! takes the driver lock only for the state change, and fires `DriverCallback` requests after the
//! lock is released so a client callback can safely call back into the driver.
use core::mem::{align_of, size_of};
use core::ptr;
use core::slice;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::Mutex;

use crate::dispatch::{driver_proc, CallbackRequest, Driver, InboundEvent, OpenArgs, Outbox, MAX_LONG, NUM_DEVS};
use crate::real::RealTransport;
use crate::winmm::*;

#[link(name = "winmm")]
extern "system" {
    // ASSUMPTION: DriverCallback is exported by winmm.dll (the windows crate links it from there).
    fn DriverCallback(
        dwcallback: usize,
        dwflags: u32,
        hdevice: usize,
        dwmsg: u32,
        dwuser: usize,
        dwparam1: usize,
        dwparam2: usize,
    ) -> i32;

    // Default processing for DriverProc messages this driver does not handle (winmm.dll exports it).
    fn DefDriverProc(dwdriveridentifier: usize, hdrvr: usize, umsg: u32, lparam1: isize, lparam2: isize) -> isize;
}

/// The one driver instance. Shipped with the no-host transport; wave B replaces it.
static DRIVER: Mutex<Driver<RealTransport>> = Mutex::new(Driver::new(RealTransport::new()));

/// Runs `f` and turns a panic into `fallback`. Release builds use panic=abort, where this is a no-op.
fn guarded<R>(fallback: R, f: impl FnOnce() -> R) -> R {
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(v) => v,
        Err(_) => fallback,
    }
}

/// Runs a driver operation under the lock, then fires the callbacks it queued, unlocked.
pub(crate) fn run<R>(f: impl FnOnce(&mut Driver<RealTransport>, &mut Outbox) -> R) -> R {
    let mut outbox = Outbox::new();
    let result = {
        let mut guard = DRIVER.lock().unwrap_or_else(|e| e.into_inner());
        f(&mut guard, &mut outbox)
    };
    fire(&outbox);
    result
}

fn fire(outbox: &Outbox) {
    for r in outbox.iter() {
        // SAFETY: DriverCallback takes plain values only. The target (callback, flags, instance)
        // was supplied by the client when it opened the port; `hdevice` is the MIDIOPENDESC.hMidi
        // WinMM handed the driver for that same open, which is the handle the client expects.
        unsafe {
            DriverCallback(
                r.target.callback,
                r.target.dcb_flags,
                r.target.hdevice,
                r.msg,
                r.target.instance,
                r.p1,
                r.p2,
            );
        }
    }
}

/// Runs an operation on one port. For input, polls the host afterwards so queued host input is
/// delivered on the client's next midMessage call. (Wave B adds a worker thread for this.)
fn port(input: bool, f: impl FnOnce(&mut Driver<RealTransport>, &mut Outbox) -> u32) -> u32 {
    run(|d, ob| {
        let r = f(d, ob);
        if input {
            let budget = ob.room();
            d.poll_input(budget, &mut |e| deliver(e, ob));
        }
        r
    })
}

/// Turns an inbound host event into callback requests, writing client buffers in place.
pub(crate) fn deliver(e: InboundEvent<'_>, outbox: &mut Outbox) {
    match e {
        InboundEvent::Short { target, msg, ts } => {
            outbox.push(CallbackRequest { target, msg: MIM_DATA, p1: msg as usize, p2: ts as usize });
        }
        InboundEvent::Long { target, hdr, cap, data } => {
            let n = data.len().min(cap as usize);
            if let Some(h) = hdr_ptr(hdr) {
                // SAFETY: the header was validated when MIDM_ADDBUFFER queued it (non-null data,
                // aligned, buffer length >= cap). WinMM keeps a queued buffer unchanged and
                // allocated until the driver returns it, so writing n <= cap bytes is in bounds.
                unsafe {
                    let dst = (*h).lp_data;
                    if !dst.is_null() {
                        ptr::copy_nonoverlapping(data.as_ptr(), dst, n);
                    }
                    (*h).dw_bytes_recorded = n as u32;
                    (*h).dw_flags = ((*h).dw_flags & !MHDR_INQUEUE) | MHDR_DONE;
                }
            }
            outbox.push(CallbackRequest { target, msg: MIM_LONGDATA, p1: hdr, p2: 0 });
        }
        InboundEvent::Returned { target, hdr } => {
            if let Some(h) = hdr_ptr(hdr) {
                // SAFETY: same contract as the Long case; the header is only touched, not written
                // beyond its own flags and recorded-byte count.
                unsafe {
                    (*h).dw_bytes_recorded = 0;
                    (*h).dw_flags = ((*h).dw_flags & !MHDR_INQUEUE) | MHDR_DONE;
                }
            }
            outbox.push(CallbackRequest { target, msg: MIM_LONGDATA, p1: hdr, p2: 0 });
        }
    }
}

/// Validates a MIDIHDR pointer from the client: non-null and aligned.
fn hdr_ptr(p: usize) -> Option<*mut MidiHdr> {
    if p == 0 || p % align_of::<MidiHdr>() != 0 {
        None
    } else {
        Some(p as *mut MidiHdr)
    }
}

/// Copies a capabilities struct into the client buffer, never writing more than `size` bytes.
fn copy_out<T: Copy>(value: &T, dst: usize, size: usize) -> u32 {
    if dst == 0 || size == 0 {
        return MMSYSERR_INVALPARAM;
    }
    let n = size.min(size_of::<T>());
    // SAFETY: `dst` is the client's MIDIOUTCAPS/MIDIINCAPS buffer; WinMM passes its size as `size`,
    // and n <= size, so the write stays inside that buffer. `value` is a live local of size_of::<T>().
    unsafe {
        ptr::copy_nonoverlapping(value as *const T as *const u8, dst as *mut u8, n);
    }
    MMSYSERR_NOERROR
}

/// Opens a port. The driver writes its instance handle into `*user` on success
/// (ASSUMPTION: for MODM_OPEN / MIDM_OPEN, dwUser points to a DWORD_PTR that receives it).
fn open(input: bool, dev: u32, user: usize, p1: usize, p2: usize) -> u32 {
    if user == 0 || p1 == 0 || user % align_of::<usize>() != 0 {
        return MMSYSERR_INVALPARAM;
    }
    // SAFETY: p1 is the MIDIOPENDESC WinMM passes for an open. Only its leading fields are read,
    // and read_unaligned tolerates any alignment the caller used.
    let desc = unsafe { ptr::read_unaligned(p1 as *const MidiOpenDesc) };
    let args = OpenArgs {
        callback: desc.dw_callback,
        instance: desc.dw_instance,
        h_midi: desc.h_midi,
        fdw_open: p2 as u32,
    };
    let opened = run(|d, ob| if input { d.in_open(dev, args, ob) } else { d.out_open(dev, args, ob) });
    match opened {
        Ok(handle) => {
            // SAFETY: `user` is non-null and aligned (checked above); WinMM passes a DWORD_PTR out
            // parameter here, so one usize write is in bounds.
            unsafe { *(user as *mut usize) = handle };
            MMSYSERR_NOERROR
        }
        Err(e) => e,
    }
}

/// MODM_LONGDATA: validates the client MIDIHDR, then sends its recorded bytes.
fn long_data(handle: usize, p1: usize) -> u32 {
    let Some(h) = hdr_ptr(p1) else { return MMSYSERR_INVALPARAM };
    // SAFETY: WinMM keeps the MIDIHDR valid for the duration of the call. Fields are read once here.
    let (data, buf_len, recorded) = unsafe { ((*h).lp_data, (*h).dw_buffer_length, (*h).dw_bytes_recorded) };
    if data.is_null() || buf_len > MAX_LONG || recorded > buf_len {
        return MMSYSERR_INVALPARAM;
    }
    run(|d, ob| {
        // SAFETY: recorded <= buf_len, and the client guarantees buf_len bytes at lp_data.
        let bytes = unsafe { slice::from_raw_parts(data as *const u8, recorded as usize) };
        // SAFETY: the header is valid for the call (see above); the flags field is written only here.
        let flags = unsafe { &mut (*h).dw_flags };
        d.out_long(handle, bytes, p1, flags, ob)
    })
}

/// MODM_PREPARE / MODM_UNPREPARE (and the MIDM_ forms): dwParam2 is the MIDIHDR size.
fn prepare(p1: usize, p2: usize, prepare: bool) -> u32 {
    let Some(h) = hdr_ptr(p1) else { return MMSYSERR_INVALPARAM };
    if p2 < size_of::<MidiHdr>() {
        return MMSYSERR_INVALPARAM;
    }
    run(|d, _| {
        // SAFETY: the header is valid for the call; only the flags field is accessed.
        let flags = unsafe { &mut (*h).dw_flags };
        d.out_prepare(prepare, flags)
    })
}

/// MIDM_ADDBUFFER: queues a prepared, idle MIDIHDR for input.
fn add_buffer(handle: usize, p1: usize) -> u32 {
    let Some(h) = hdr_ptr(p1) else { return MMSYSERR_INVALPARAM };
    // SAFETY: WinMM keeps the MIDIHDR valid for the duration of the call.
    let (data, buf_len) = unsafe { ((*h).lp_data, (*h).dw_buffer_length) };
    if data.is_null() || buf_len == 0 || buf_len > MAX_LONG {
        return MMSYSERR_INVALPARAM;
    }
    run(|d, _| {
        // SAFETY: header valid for the call; flags and recorded count are only written here.
        let flags = unsafe { &mut (*h).dw_flags };
        if *flags & MHDR_PREPARED == 0 {
            return MIDIERR_UNPREPARED;
        }
        if *flags & MHDR_INQUEUE != 0 {
            return MIDIERR_STILLPLAYING;
        }
        let r = d.in_addbuffer(handle, p1, buf_len);
        if r == MMSYSERR_NOERROR {
            *flags = (*flags | MHDR_INQUEUE) & !MHDR_DONE;
            // SAFETY: as above.
            unsafe { (*h).dw_bytes_recorded = 0 };
        }
        r
    })
}

/// Message classes shared by the output and input entry points.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Op {
    GetNumDevs,
    GetDevCaps,
    Open,
    Close,
    Prepare,
    Unprepare,
    Data,
    LongData,
    AddBuffer,
    Start,
    Stop,
    Reset,
    Unknown,
}

fn op_for(input: bool, msg: u32) -> Op {
    if input {
        match msg {
            MIDM_GETNUMDEVS => Op::GetNumDevs,
            MIDM_GETDEVCAPS => Op::GetDevCaps,
            MIDM_OPEN => Op::Open,
            MIDM_CLOSE => Op::Close,
            MIDM_PREPARE => Op::Prepare,
            MIDM_UNPREPARE => Op::Unprepare,
            MIDM_ADDBUFFER => Op::AddBuffer,
            MIDM_START => Op::Start,
            MIDM_STOP => Op::Stop,
            MIDM_RESET => Op::Reset,
            _ => Op::Unknown,
        }
    } else {
        match msg {
            MODM_GETNUMDEVS => Op::GetNumDevs,
            MODM_GETDEVCAPS => Op::GetDevCaps,
            MODM_OPEN => Op::Open,
            MODM_CLOSE => Op::Close,
            MODM_PREPARE => Op::Prepare,
            MODM_UNPREPARE => Op::Unprepare,
            MODM_DATA => Op::Data,
            MODM_LONGDATA => Op::LongData,
            MODM_RESET => Op::Reset,
            _ => Op::Unknown,
        }
    }
}

/// Shared body of modMessage (input = false) and midMessage (input = true).
fn message(input: bool, dev: u32, msg: u32, user: usize, p1: usize, p2: usize) -> u32 {
    match op_for(input, msg) {
        Op::GetNumDevs => NUM_DEVS,
        Op::GetDevCaps => {
            if input {
                copy_out(&crate::dispatch::in_caps(), p1, p2)
            } else {
                copy_out(&crate::dispatch::out_caps(), p1, p2)
            }
        }
        Op::Open => open(input, dev, user, p1, p2),
        Op::Close => port(input, |d, ob| if input { d.in_close(user, ob) } else { d.out_close(user, ob) }),
        Op::Prepare => prepare(p1, p2, true),
        Op::Unprepare => prepare(p1, p2, false),
        Op::Data => port(false, |d, _| d.out_data(user, p1 as u32)),
        Op::LongData => long_data(user, p1),
        Op::AddBuffer => add_buffer(user, p1),
        Op::Start => port(true, |d, _| {
            // The first started input instance starts the worker (pinned, outside DllMain).
            let r = d.in_start(user);
            if r == MMSYSERR_NOERROR && !crate::worker::ensure_running() {
                MMSYSERR_ERROR
            } else {
                r
            }
        }),
        Op::Stop => port(true, |d, _| d.in_stop(user)),
        Op::Reset => {
            if input {
                port(true, |d, ob| d.in_reset(user, &mut |e| deliver(e, ob)))
            } else {
                port(false, |d, _| d.out_reset(user))
            }
        }
        Op::Unknown => MMSYSERR_NOTSUPPORTED,
    }
}

/// DriverProc: the lifecycle entry point WinMM calls when it loads, opens and frees the driver.
///
/// # Safety
/// Called by WinMM with the DriverProc calling convention. No pointers are dereferenced.
#[no_mangle]
pub unsafe extern "system" fn DriverProc(driver_id: usize, hdriver: usize, msg: u32, l1: isize, l2: isize) -> isize {
    guarded(0, || match driver_proc(msg, l1, l2) {
        Some(v) => v,
        // Messages this driver does not handle go to the system default, as the DDK requires.
        // SAFETY: DefDriverProc is the winmm export for this purpose; the identifier and handle
        // are the values WinMM passed to us, and the lParams are plain values.
        None => unsafe { DefDriverProc(driver_id, hdriver, msg, l1, l2) },
    })
}

/// modMessage: output device messages (MODM_*).
///
/// # Safety
/// Called by WinMM. `user`, `p1` and `p2` are interpreted per the message; every pointer is
/// null- and alignment-checked before use, and buffer lengths are bounded.
#[no_mangle]
pub unsafe extern "system" fn modMessage(dev: u32, msg: u32, user: usize, p1: usize, p2: usize) -> u32 {
    guarded(MMSYSERR_ERROR, || message(false, dev, msg, user, p1, p2))
}

/// midMessage: input device messages (MIDM_*).
///
/// # Safety
/// Same contract as `modMessage`.
#[no_mangle]
pub unsafe extern "system" fn midMessage(dev: u32, msg: u32, user: usize, p1: usize, p2: usize) -> u32 {
    guarded(MMSYSERR_ERROR, || message(true, dev, msg, user, p1, p2))
}
