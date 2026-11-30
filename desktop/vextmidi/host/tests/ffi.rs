//! C ABI checks: NULL and bounds handling, return codes, last-error, stats JSON, poll timeout.
//! The full data path is covered by `loopback.rs` through the Rust API; these tests cover the
//! exported functions themselves.
#![cfg(windows)]

use std::sync::{Mutex, MutexGuard};
use vextmidi_host::ffi::*;

static SERIAL: Mutex<()> = Mutex::new(());

fn serial() -> MutexGuard<'static, ()> {
    SERIAL.lock().unwrap_or_else(|e| e.into_inner())
}

#[test]
fn null_and_bad_arguments_return_codes_without_crashing() {
    let _g = serial();
    let mut buf = [0u8; 16];
    let id = [b'0'; 32];
    // SAFETY: all calls pass NULL or valid buffers of the stated size; the handle is NULL, which
    // every export must refuse without dereferencing it.
    unsafe {
        assert_eq!(vextmidi_host_send(std::ptr::null_mut(), buf.as_ptr(), 3), VEXTMIDI_ERR_ARG);
        assert_eq!(vextmidi_host_send(std::ptr::null_mut(), std::ptr::null(), 3), VEXTMIDI_ERR_ARG);
        assert_eq!(vextmidi_host_poll(std::ptr::null_mut(), buf.as_mut_ptr(), 16, 0), VEXTMIDI_ERR_ARG);
        assert_eq!(vextmidi_host_poll(std::ptr::null_mut(), std::ptr::null_mut(), 16, 0), VEXTMIDI_ERR_ARG);
        assert_eq!(vextmidi_host_authorize(std::ptr::null_mut(), id.as_ptr()), VEXTMIDI_ERR_ARG);
        assert_eq!(vextmidi_host_revoke(std::ptr::null_mut(), id.as_ptr()), VEXTMIDI_ERR_ARG);
        assert_eq!(vextmidi_host_stats_json(std::ptr::null_mut(), buf.as_mut_ptr(), 16), VEXTMIDI_ERR_ARG);
        vextmidi_host_stop(std::ptr::null_mut());
    }
    assert_eq!(vextmidi_host_last_error(), VEXTMIDI_ERR_ARG);
}

#[test]
fn start_reports_already_running_and_stop_releases() {
    let _g = serial();
    let h = vextmidi_host_start();
    assert!(!h.is_null(), "start failed with code {}", vextmidi_host_last_error());
    assert_eq!(vextmidi_host_last_error(), VEXTMIDI_OK);

    let second = vextmidi_host_start();
    assert!(second.is_null());
    assert_eq!(vextmidi_host_last_error(), VEXTMIDI_ERR_ALREADY_RUNNING);

    // SAFETY: `h` is a live handle from start, stopped exactly once.
    unsafe { vextmidi_host_stop(h) };
}

#[test]
fn stats_json_and_small_buffers_and_poll_timeout() {
    let _g = serial();
    let h = vextmidi_host_start();
    assert!(!h.is_null());
    let mut buf = vec![0u8; 4096];
    // SAFETY: `h` is live; `buf` is valid for 4096 bytes.
    unsafe {
        let n = vextmidi_host_stats_json(h, buf.as_mut_ptr(), buf.len());
        assert!(n > 0, "stats returned {n}");
        let text = std::str::from_utf8(&buf[..n as usize]).unwrap();
        assert!(text.starts_with("{\"received\":0,") && text.ends_with('}'), "{text}");

        // A buffer that is too small is reported, not truncated silently.
        assert_eq!(vextmidi_host_stats_json(h, buf.as_mut_ptr(), 8), VEXTMIDI_ERR_BUFFER_TOO_SMALL);

        // Poll with nothing pending returns 0 (timeout) and is not an error.
        assert_eq!(vextmidi_host_poll(h, buf.as_mut_ptr(), buf.len(), 0), 0);
        assert_eq!(vextmidi_host_last_error(), VEXTMIDI_OK);

        // Refused sends: empty, and a SysEx without the closing F7.
        assert_eq!(vextmidi_host_send(h, buf.as_ptr(), 0), VEXTMIDI_ERR_ARG);
        let bad = [0xF0u8, 0x01, 0x02];
        assert_eq!(vextmidi_host_send(h, bad.as_ptr(), bad.len()), VEXTMIDI_ERR_INVALID);
        assert_eq!(vextmidi_host_last_error(), VEXTMIDI_ERR_INVALID);

        // Malformed request id.
        let short_id = b"0123";
        assert_eq!(vextmidi_host_authorize(h, short_id.as_ptr()), VEXTMIDI_ERR_AUTH);
        assert_eq!(vextmidi_host_last_error(), VEXTMIDI_ERR_AUTH);

        // Valid id: authorize then revoke reports it was pending.
        let id = b"0123456789abcdef0123456789abcdef";
        assert_eq!(vextmidi_host_authorize(h, id.as_ptr()), VEXTMIDI_OK);
        assert_eq!(vextmidi_host_revoke(h, id.as_ptr()), 1);
        assert_eq!(vextmidi_host_revoke(h, id.as_ptr()), 0);

        vextmidi_host_stop(h);
    }
}
