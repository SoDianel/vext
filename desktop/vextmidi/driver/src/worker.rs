//! The input worker: one thread per process, started by the first started input instance.
//!
//! It waits on this process's h2d event for at most `WAIT_MS`, then delivers host input under the
//! driver lock (callbacks fire after the lock is released, as in exports.rs). Each tick also runs
//! the liveness check, so a restarted host is picked up without any client call.
//!
//! The thread exits on its own when no input instance is started; nothing joins it, and no loader
//! lock is held while it runs. The module is pinned before the thread is created, so the code the
//! thread executes can never be unloaded underneath it.

use core::ffi::c_void;
use core::ptr;
use core::sync::atomic::{AtomicBool, Ordering};
use std::panic::{catch_unwind, AssertUnwindSafe};

use crate::exports::{deliver, run};
use crate::shm::{self, Handle, WAIT_FAILED, WAIT_MS};

/// True while a worker thread is alive. Written only while the driver lock is held.
static RUNNING: AtomicBool = AtomicBool::new(false);

const GET_MODULE_HANDLE_EX_FLAG_PIN: u32 = 0x1;
const GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS: u32 = 0x4;

#[link(name = "kernel32")]
extern "system" {
    fn GetModuleHandleExW(flags: u32, addr: *const c_void, module: *mut Handle) -> i32;
    fn CreateThread(
        attrs: *const c_void,
        stack: usize,
        start: unsafe extern "system" fn(*mut c_void) -> u32,
        param: *mut c_void,
        flags: u32,
        thread_id: *mut u32,
    ) -> Handle;
}

/// Starts the worker unless one is running. Must be called with the driver lock held, so that the
/// exit decision in `tick` and this start cannot interleave. Returns false if it could not start.
pub fn ensure_running() -> bool {
    if RUNNING.load(Ordering::Acquire) {
        return true;
    }
    let entry: unsafe extern "system" fn(*mut c_void) -> u32 = worker_main;
    let mut module: Handle = ptr::null_mut();
    // SAFETY: `entry` is a function of this module. PIN keeps the module mapped for the life of the
    // process, so the thread's code cannot be unloaded while it runs. FROM_ADDRESS makes the
    // lookup by address, which is valid for any function in the DLL.
    let pinned = unsafe {
        GetModuleHandleExW(
            GET_MODULE_HANDLE_EX_FLAG_PIN | GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
            entry as *const c_void,
            &mut module,
        )
    };
    if pinned == 0 {
        return false;
    }
    // SAFETY: `entry` is a valid thread start routine; default attributes and stack; no thread id
    // is needed. The returned handle is closed at once: nothing joins the thread.
    let thread = unsafe { CreateThread(ptr::null(), 0, entry, ptr::null_mut(), 0, ptr::null_mut()) };
    if thread.is_null() {
        return false;
    }
    shm::close_handle(thread);
    RUNNING.store(true, Ordering::Release);
    true
}

/// Thread entry point. Never unwinds into the OS (panics are caught in debug builds; release
/// builds abort).
unsafe extern "system" fn worker_main(_param: *mut c_void) -> u32 {
    if catch_unwind(AssertUnwindSafe(run_loop)).is_err() {
        RUNNING.store(false, Ordering::Release);
    }
    0
}

enum Tick {
    /// No input instance is started: the thread should exit.
    Exit,
    /// Keep going; the value is the current claim's (attach sequence, slot index), if any.
    Continue(Option<(u32, usize)>),
}

/// One bounded step under the lock: deliver what the host has queued, check liveness (inside
/// `poll_input`), and report which h2d event to wait on. Exits under the same lock that a new
/// start takes, so a start cannot be lost.
fn tick() -> Tick {
    run(|d, ob| {
        if !d.input_started() {
            RUNNING.store(false, Ordering::Release);
            return Tick::Exit;
        }
        let budget = ob.room();
        d.poll_input(budget, &mut |e| deliver(e, ob));
        Tick::Continue(d.transport().worker_view())
    })
}

fn run_loop() {
    let mut event: Handle = ptr::null_mut();
    let mut seen: Option<(u32, usize)> = None;
    loop {
        match tick() {
            Tick::Exit => break,
            Tick::Continue(view) => {
                if view != seen {
                    // The claim changed (attach or re-attach): wait on the new slot's event.
                    shm::close_handle(event);
                    event = match view {
                        Some((_, index)) => shm::open_h2d_event(index),
                        None => ptr::null_mut(),
                    };
                    seen = view;
                }
            }
        }
        if event.is_null() {
            shm::sleep_ms(WAIT_MS);
        } else if shm::wait_event(event, WAIT_MS) == WAIT_FAILED {
            // The handle went bad (for example the host removed the event): reopen next tick.
            shm::close_handle(event);
            event = ptr::null_mut();
            seen = None;
        }
    }
    shm::close_handle(event);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::dispatch::OpenArgs;
    use crate::winmm::{CALLBACK_NULL, MMSYSERR_NOERROR};

    #[test]
    fn worker_exits_once_no_input_instance_is_started() {
        let _g = crate::shm::HOST_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let host = vextmidi_host::Host::start().expect("host");
        let args = OpenArgs { callback: 0, instance: 0, h_midi: 1, fdw_open: CALLBACK_NULL };
        let h = run(|d, ob| d.in_open(0, args, ob)).expect("open input");
        assert_eq!(run(|d, _| d.in_start(h)), MMSYSERR_NOERROR);
        assert!(ensure_running());
        assert!(RUNNING.load(Ordering::Acquire));
        // Stopping the only started instance lets the worker exit on its next tick (bounded wait).
        assert_eq!(run(|d, _| d.in_stop(h)), MMSYSERR_NOERROR);
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while RUNNING.load(Ordering::Acquire) && std::time::Instant::now() < deadline {
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        assert!(!RUNNING.load(Ordering::Acquire), "worker still running with no started input");
        run(|d, ob| d.in_close(h, ob));
        host.stop();
    }
}
