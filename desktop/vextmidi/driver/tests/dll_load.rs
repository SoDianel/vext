//! Loads the freshly built vextmidi.dll inside this test process and calls its exports by their
//! plain names. Nothing is registered: no Drivers32 entry, no copy outside the temp directory.
//! Runs unchanged on x86_64 and i686 (the bitness of this test process decides the DLL).

use std::ffi::c_void;
use std::os::windows::ffi::OsStrExt;
use std::time::{Duration, Instant};

use vextmidi::winmm::*;

#[link(name = "kernel32")]
extern "system" {
    fn LoadLibraryW(name: *const u16) -> *mut c_void;
    fn GetProcAddress(module: *mut c_void, name: *const u8) -> *mut c_void;
    fn FreeLibrary(module: *mut c_void) -> i32;
}

type ModMessageFn = unsafe extern "system" fn(u32, u32, usize, usize, usize) -> u32;
type DriverProcFn = unsafe extern "system" fn(usize, usize, u32, isize, isize) -> isize;

/// The DLL the build produced: next to this test executable's `deps` directory.
fn built_dll() -> std::path::PathBuf {
    let exe = std::env::current_exe().expect("current_exe");
    // target/<profile>/deps/dll_load-xxxx.exe -> target/<profile>/deps/vextmidi.dll
    let dll = exe.parent().expect("deps dir").join("vextmidi.dll");
    assert!(dll.exists(), "cdylib not found at {}", dll.display());
    dll
}

/// Copies the DLL into a fresh temp directory and returns the copy's path.
fn copy_to_temp(src: &std::path::Path) -> std::path::PathBuf {
    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!("vextmidi-dll-load-{}-{}", std::process::id(), stamp));
    std::fs::create_dir_all(&dir).expect("create temp dir");
    let dst = dir.join("vextmidi.dll");
    std::fs::copy(src, &dst).expect("copy dll");
    dst
}

struct Loaded(*mut c_void);

impl Loaded {
    fn load(path: &std::path::Path) -> Loaded {
        let wide: Vec<u16> = path.as_os_str().encode_wide().chain(std::iter::once(0)).collect();
        // SAFETY: `wide` is a NUL-terminated UTF-16 path that outlives the call.
        let h = unsafe { LoadLibraryW(wide.as_ptr()) };
        assert!(!h.is_null(), "LoadLibraryW failed for {}", path.display());
        Loaded(h)
    }

    fn proc(&self, name: &str) -> *mut c_void {
        let mut z = name.as_bytes().to_vec();
        z.push(0);
        // SAFETY: the module handle is live (held by self) and `z` is NUL-terminated.
        let p = unsafe { GetProcAddress(self.0, z.as_ptr()) };
        assert!(!p.is_null(), "GetProcAddress({name}) failed: the export is not undecorated");
        p
    }
}

impl Drop for Loaded {
    fn drop(&mut self) {
        // SAFETY: handle returned by LoadLibraryW and not yet freed.
        unsafe { FreeLibrary(self.0) };
    }
}

#[test]
fn plain_export_names_resolve_and_messages_work() {
    let src = built_dll();
    let copy = copy_to_temp(&src);
    let lib = Loaded::load(&copy);

    // GetProcAddress by the undecorated names: fails the test on i686 if they are decorated.
    let mod_message: ModMessageFn = unsafe { std::mem::transmute(lib.proc("modMessage")) };
    let mid_message: ModMessageFn = unsafe { std::mem::transmute(lib.proc("midMessage")) };
    let driver_proc: DriverProcFn = unsafe { std::mem::transmute(lib.proc("DriverProc")) };

    // SAFETY: the function pointers come from the DLL's documented WinMM exports; the argument
    // types match the WinMM driver signatures.
    unsafe {
        assert_eq!(mod_message(0, MODM_GETNUMDEVS, 0, 0, 0), 1);
        assert_eq!(mid_message(0, MIDM_GETNUMDEVS, 0, 0, 0), 1);

        let mut out = MidiOutCapsW {
            w_mid: 0,
            w_pid: 0,
            v_driver_version: 0,
            sz_pname: [0; 32],
            w_technology: 0,
            w_voices: 0,
            w_notes: 0,
            w_channel_mask: 0,
            dw_support: 0,
        };
        let size = std::mem::size_of::<MidiOutCapsW>();
        let rc = mod_message(0, MODM_GETDEVCAPS, 0, &mut out as *mut _ as usize, size);
        assert_eq!(rc, MMSYSERR_NOERROR);
        assert_eq!(name_of(&out.sz_pname), "VEXT");

        let mut inc = MidiInCapsW { w_mid: 0, w_pid: 0, v_driver_version: 0, sz_pname: [0; 32], dw_support: 0 };
        let isize_ = std::mem::size_of::<MidiInCapsW>();
        let rc = mid_message(0, MIDM_GETDEVCAPS, 0, &mut inc as *mut _ as usize, isize_);
        assert_eq!(rc, MMSYSERR_NOERROR);
        assert_eq!(name_of(&inc.sz_pname), "VEXT");

        assert_eq!(driver_proc(0, 0, DRV_LOAD, 0, 0), 1);
        assert_eq!(driver_proc(0, 0, DRV_QUERYCONFIGURE, 0, 0), 0);
        // Unhandled message: DriverProc must hand it to DefDriverProc (winmm). The result for an
        // unknown message is 0 in the default driver; ASSUMPTION, not checked against Learn.
        assert_eq!(driver_proc(0, 0, DRV_USER + 7, 0, 0), 0);
    }
}

#[test]
fn open_without_host_fails_fast_and_never_blocks() {
    let src = built_dll();
    let copy = copy_to_temp(&src);
    let lib = Loaded::load(&copy);
    let mod_message: ModMessageFn = unsafe { std::mem::transmute(lib.proc("modMessage")) };

    let desc = MidiOpenDesc { h_midi: 0, dw_callback: 0, dw_instance: 0, dn_dev_node: 0, c_ids: 0 };
    let mut user: usize = 0;
    let start = Instant::now();
    // SAFETY: `user` and `desc` are live locals; the DLL only writes `user` on success.
    let rc = unsafe {
        mod_message(0, MODM_OPEN, &mut user as *mut usize as usize, &desc as *const _ as usize, CALLBACK_NULL as usize)
    };
    let elapsed = start.elapsed();
    assert_eq!(rc, MMSYSERR_NODRIVER, "open with no host must fail");
    assert_eq!(user, 0, "a failed open must not write a handle");
    assert!(elapsed < Duration::from_millis(250), "open took {elapsed:?}");
}

#[test]
fn invalid_pointers_are_rejected_not_dereferenced() {
    let src = built_dll();
    let copy = copy_to_temp(&src);
    let lib = Loaded::load(&copy);
    let mod_message: ModMessageFn = unsafe { std::mem::transmute(lib.proc("modMessage")) };
    // SAFETY: null and misaligned pointers are what this test sends on purpose; the DLL must check them.
    unsafe {
        assert_eq!(mod_message(0, MODM_GETDEVCAPS, 0, 0, 84), MMSYSERR_INVALPARAM);
        assert_eq!(mod_message(0, MODM_OPEN, 0, 0, CALLBACK_NULL as usize), MMSYSERR_INVALPARAM);
        assert_eq!(mod_message(0, MODM_LONGDATA, 0, 0, 0), MMSYSERR_INVALPARAM);
        assert_eq!(mod_message(0, MODM_LONGDATA, 0, 3, 0), MMSYSERR_INVALPARAM);
        assert_eq!(mod_message(0, 0xBEEF, 0, 0, 0), MMSYSERR_NOTSUPPORTED);
    }
}

fn name_of(units: &[u16; 32]) -> String {
    let end = units.iter().position(|&u| u == 0).unwrap_or(units.len());
    String::from_utf16(&units[..end]).expect("valid UTF-16")
}
