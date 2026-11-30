//! Integration tests of the real transport: the freshly built vextmidi.dll (a temp copy, loaded
//! with LoadLibraryW) talks to the real host (`vextmidi_host::Host`) in this process, and to a
//! second client process (this test binary re-invoked as a child). Nothing is registered.
//!
//! Tests share one host and one loaded driver, so they run one at a time (`serial()`), and each
//! closes every instance it opened.

use core::ffi::c_void;
use std::io::{BufRead, BufReader};
use std::os::windows::ffi::OsStrExt;
use std::process::{Command, Stdio};
use std::sync::{mpsc, Mutex, MutexGuard, OnceLock};
use std::time::{Duration, Instant};

use vextmidi::shm::{Attachment, Mapped};
use vextmidi::winmm::*;
use vextmidi_host::{Host, Received};
use vextmidi_proto::{KIND_SHORT, KIND_SYSEX};

#[link(name = "kernel32")]
extern "system" {
    fn LoadLibraryW(name: *const u16) -> *mut c_void;
    fn GetProcAddress(module: *mut c_void, name: *const u8) -> *mut c_void;
}

type MsgFn = unsafe extern "system" fn(u32, u32, usize, usize, usize) -> u32;

/// The two message entry points of the loaded DLL.
struct Lib {
    mod_message: MsgFn,
    mid_message: MsgFn,
}

static LIB: OnceLock<Lib> = OnceLock::new();
static SERIAL: Mutex<()> = Mutex::new(());
/// Every DriverCallback the DLL made into `record_cb`, in order.
static EVENTS: Mutex<Vec<Ev>> = Mutex::new(Vec::new());

fn serial() -> MutexGuard<'static, ()> {
    let g = SERIAL.lock().unwrap_or_else(|e| e.into_inner());
    EVENTS.lock().unwrap().clear();
    g
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Ev {
    msg: u32,
    hmidi: usize,
    instance: usize,
    p1: usize,
    p2: usize,
}

/// Callback target for CALLBACK_FUNCTION: (hMidi, msg, instance, p1, p2).
unsafe extern "system" fn record_cb(hmidi: usize, msg: u32, instance: usize, p1: usize, p2: usize) {
    if let Ok(mut v) = EVENTS.lock() {
        v.push(Ev { msg, hmidi, instance, p1, p2 });
    }
}

fn built_dll() -> std::path::PathBuf {
    let exe = std::env::current_exe().expect("current_exe");
    let dll = exe.parent().expect("deps dir").join("vextmidi.dll");
    assert!(dll.exists(), "cdylib not found at {}", dll.display());
    dll
}

/// Copies the built DLL to a fresh temp directory. The copy is never deleted (the process keeps it
/// loaded) and is never registered anywhere.
fn temp_copy() -> std::path::PathBuf {
    let stamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos();
    let dir = std::env::temp_dir().join(format!("vextmidi-real-{}-{}", std::process::id(), stamp));
    std::fs::create_dir_all(&dir).expect("temp dir");
    let dst = dir.join("vextmidi.dll");
    std::fs::copy(built_dll(), &dst).expect("copy dll");
    dst
}

fn load_path(path: &std::path::Path) -> Lib {
    let wide: Vec<u16> = path.as_os_str().encode_wide().chain(std::iter::once(0)).collect();
    // SAFETY: NUL-terminated UTF-16 path that outlives the call.
    let h = unsafe { LoadLibraryW(wide.as_ptr()) };
    assert!(!h.is_null(), "LoadLibraryW {}", path.display());
    let get = |name: &str| {
        let mut z = name.as_bytes().to_vec();
        z.push(0);
        // SAFETY: live module handle; NUL-terminated name.
        let p = unsafe { GetProcAddress(h, z.as_ptr()) };
        assert!(!p.is_null(), "GetProcAddress {name}");
        p
    };
    // SAFETY: the exports have the WinMM signatures used below.
    unsafe {
        Lib {
            mod_message: std::mem::transmute::<*mut c_void, MsgFn>(get("modMessage")),
            mid_message: std::mem::transmute::<*mut c_void, MsgFn>(get("midMessage")),
        }
    }
}

fn lib() -> &'static Lib {
    LIB.get_or_init(|| load_path(&temp_copy()))
}

/// Owns the instances one test opened and closes them all on drop.
struct Session {
    outs: Vec<usize>,
    ins: Vec<usize>,
}

impl Session {
    fn new() -> Session {
        Session { outs: Vec::new(), ins: Vec::new() }
    }

    fn open_out(&mut self, h_midi: usize, instance: usize) -> Result<usize, u32> {
        let desc = MidiOpenDesc { h_midi, dw_callback: record_cb as *const () as usize, dw_instance: instance, dn_dev_node: 0, c_ids: 0 };
        let mut user: usize = 0;
        // SAFETY: `user` and `desc` are live locals for the call.
        let rc = unsafe {
            (lib().mod_message)(0, MODM_OPEN, &mut user as *mut usize as usize, &desc as *const _ as usize, CALLBACK_FUNCTION as usize)
        };
        if rc != MMSYSERR_NOERROR {
            return Err(rc);
        }
        self.outs.push(user);
        Ok(user)
    }

    fn open_in(&mut self, h_midi: usize, instance: usize) -> Result<usize, u32> {
        let desc = MidiOpenDesc { h_midi, dw_callback: record_cb as *const () as usize, dw_instance: instance, dn_dev_node: 0, c_ids: 0 };
        let mut user: usize = 0;
        // SAFETY: as in `open_out`.
        let rc = unsafe {
            (lib().mid_message)(0, MIDM_OPEN, &mut user as *mut usize as usize, &desc as *const _ as usize, CALLBACK_FUNCTION as usize)
        };
        if rc != MMSYSERR_NOERROR {
            return Err(rc);
        }
        self.ins.push(user);
        Ok(user)
    }

    fn data(&self, h: usize, msg: u32) -> u32 {
        // SAFETY: plain values only.
        unsafe { (lib().mod_message)(0, MODM_DATA, h, msg as usize, 0) }
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        for &h in &self.ins {
            // SAFETY: plain values only; closes an instance this session opened.
            unsafe { (lib().mid_message)(0, MIDM_CLOSE, h, 0, 0) };
        }
        for &h in &self.outs {
            // SAFETY: as above.
            unsafe { (lib().mod_message)(0, MODM_CLOSE, h, 0, 0) };
        }
    }
}

/// A MIDIHDR with its own data buffer. Boxed so its address is stable.
struct Hdr {
    hdr: Box<MidiHdr>,
    _data: Vec<u8>,
}

impl Hdr {
    fn new(capacity: usize, payload: &[u8]) -> Hdr {
        let mut data = vec![0u8; capacity];
        data[..payload.len()].copy_from_slice(payload);
        let hdr = Box::new(MidiHdr {
            lp_data: data.as_mut_ptr(),
            dw_buffer_length: capacity as u32,
            dw_bytes_recorded: payload.len() as u32,
            dw_user: 0,
            dw_flags: 0,
            lp_next: core::ptr::null_mut(),
            reserved: 0,
            dw_offset: 0,
            dw_reserved: [0; 8],
        });
        Hdr { hdr, _data: data }
    }
    fn addr(&self) -> usize {
        &*self.hdr as *const MidiHdr as usize
    }
    fn flags(&self) -> u32 {
        self.hdr.dw_flags
    }
    fn recorded(&self) -> usize {
        self.hdr.dw_bytes_recorded as usize
    }
    fn bytes(&self) -> Vec<u8> {
        self.data_slice()[..self.recorded()].to_vec()
    }
    fn data_slice(&self) -> &[u8] {
        // SAFETY: `_data` is owned by this Hdr and has `dw_buffer_length` bytes.
        unsafe { std::slice::from_raw_parts(self.hdr.lp_data, self.hdr.dw_buffer_length as usize) }
    }
    fn prepare(&mut self, mod_or_mid: bool) {
        let msg = if mod_or_mid { MODM_PREPARE } else { MIDM_PREPARE };
        let rc = call(mod_or_mid, msg, 0, self.addr(), core::mem::size_of::<MidiHdr>());
        assert_eq!(rc, MMSYSERR_NOERROR, "prepare");
    }
}

fn call(out: bool, msg: u32, user: usize, p1: usize, p2: usize) -> u32 {
    // SAFETY: the caller passes pointers it owns for the duration of the call.
    unsafe {
        if out {
            (lib().mod_message)(0, msg, user, p1, p2)
        } else {
            (lib().mid_message)(0, msg, user, p1, p2)
        }
    }
}

fn wait_for(pred: impl Fn(&Ev) -> bool, timeout: Duration) -> Option<Ev> {
    let deadline = Instant::now() + timeout;
    loop {
        if let Some(e) = EVENTS.lock().unwrap().iter().copied().find(|e| pred(e)) {
            return Some(e);
        }
        if Instant::now() >= deadline {
            return None;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn recv(host: &Host, timeout_ms: u32) -> Option<(u16, Vec<u8>)> {
    let mut buf = vec![0u8; 65536];
    match host.recv_from_outputs(&mut buf, timeout_ms).expect("recv_from_outputs") {
        Some(Received { kind, len, .. }) => {
            buf.truncate(len);
            Some((kind, buf))
        }
        None => None,
    }
}

fn sysex(len: usize, seed: u8) -> Vec<u8> {
    let mut v = vec![0xF0u8];
    v.extend((1..len - 1).map(|i| (i as u8).wrapping_mul(7).wrapping_add(seed) & 0x7F));
    v.push(0xF7);
    v
}

#[test]
fn no_host_open_fails_fast_and_never_blocks() {
    let _g = serial();
    let mut s = Session::new();
    let start = Instant::now();
    let r = s.open_out(0xABC, 1);
    let elapsed = start.elapsed();
    assert_eq!(r, Err(MMSYSERR_NODRIVER));
    assert!(elapsed < Duration::from_millis(250), "open took {elapsed:?}");
    assert_eq!(s.open_in(0xABC, 1), Err(MMSYSERR_NODRIVER));
}

#[test]
fn output_short_and_sysex_reach_the_host_with_the_open_hmidi() {
    let _g = serial();
    let host = Host::start().expect("host");
    let mut s = Session::new();
    let h = s.open_out(0xABC, 7).expect("open");
    let opened = wait_for(|e| e.msg == MOM_OPEN, Duration::from_secs(2)).expect("MOM_OPEN");
    assert_eq!((opened.hmidi, opened.instance), (0xABC, 7));

    assert_eq!(s.data(h, 0x007F_3C90), MMSYSERR_NOERROR);
    let (kind, bytes) = recv(&host, 3000).expect("short record");
    assert_eq!(kind, KIND_SHORT);
    assert_eq!(bytes, vec![0x90, 0x3C, 0x7F]);

    let msg = sysex(60000, 3);
    let mut hdr = Hdr::new(60000, &msg);
    hdr.prepare(true);
    assert_eq!(call(true, MODM_LONGDATA, h, hdr.addr(), 0), MMSYSERR_NOERROR);
    let (kind, bytes) = recv(&host, 3000).expect("sysex record");
    assert_eq!(kind, KIND_SYSEX);
    assert_eq!(bytes, msg, "60000-byte SysEx must arrive byte-exact");
    let done = wait_for(|e| e.msg == MOM_DONE, Duration::from_secs(2)).expect("MOM_DONE");
    assert_eq!((done.hmidi, done.p1), (0xABC, hdr.addr()));
    assert_eq!(hdr.flags() & MHDR_DONE, MHDR_DONE);
}

#[test]
fn input_short_and_long_reach_the_client_with_the_open_hmidi() {
    let _g = serial();
    let host = Host::start().expect("host");
    let mut s = Session::new();
    let h = s.open_in(0xDEF, 9).expect("open input");
    assert!(wait_for(|e| e.msg == MIM_OPEN && e.hmidi == 0xDEF, Duration::from_secs(2)).is_some(), "MIM_OPEN");

    let mut buf = Hdr::new(4096, &[]);
    buf.prepare(false);
    assert_eq!(call(false, MIDM_ADDBUFFER, h, buf.addr(), core::mem::size_of::<MidiHdr>()), MMSYSERR_NOERROR);
    assert_eq!(call(false, MIDM_START, h, 0, 0), MMSYSERR_NOERROR);

    // The worker attaches on its first tick; resend until the short message is delivered.
    let mut got = None;
    let deadline = Instant::now() + Duration::from_secs(5);
    while got.is_none() && Instant::now() < deadline {
        host.send_to_inputs(&[0x90, 0x40, 0x7F]).expect("send_to_inputs");
        got = wait_for(|e| e.msg == MIM_DATA && e.hmidi == 0xDEF, Duration::from_millis(300));
    }
    let short = got.expect("MIM_DATA delivered");
    assert_eq!(short.p1, 0x007F_4090, "packed short message");

    let payload = sysex(1000, 11);
    host.send_to_inputs(&payload).expect("send sysex");
    let long = wait_for(|e| e.msg == MIM_LONGDATA && e.hmidi == 0xDEF, Duration::from_secs(3)).expect("MIM_LONGDATA");
    assert_eq!(long.p1, buf.addr(), "delivered into the queued buffer");
    assert_eq!(buf.recorded(), 1000);
    assert_eq!(buf.bytes(), payload);
    assert_eq!(buf.flags() & MHDR_DONE, MHDR_DONE);
}
#[test]
fn host_stop_then_restart_resumes_the_same_opens() {
    let _g = serial();
    let host = Host::start().expect("host");
    let mut s = Session::new();
    let out = s.open_out(0x1, 1).expect("open out");
    let inp = s.open_in(0x2, 2).expect("open in");
    assert_eq!(call(false, MIDM_START, inp, 0, 0), MMSYSERR_NOERROR);
    host.stop();
    let callbacks_at_stop = EVENTS.lock().unwrap().len();

    // While the host is down an open output is silent: short and long writes both succeed, the
    // long buffer is returned as done, and nothing reaches the (absent) host.
    assert_eq!(s.data(out, 0x0011_2290), MMSYSERR_NOERROR, "short write during outage");
    let mut hdr = Hdr::new(64, &[0xF0, 0x11, 0x22, 0xF7]);
    hdr.prepare(true);
    assert_eq!(call(true, MODM_LONGDATA, out, hdr.addr(), 0), MMSYSERR_NOERROR, "long write during outage");
    assert_eq!(hdr.flags() & MHDR_DONE, MHDR_DONE, "outage buffer returned as done");
    let done = wait_for(|e| e.msg == MOM_DONE && e.p1 == hdr.addr(), Duration::from_secs(2));
    assert!(done.is_some(), "MOM_DONE fired for the outage buffer");

    // Input delivers nothing while down.
    std::thread::sleep(Duration::from_millis(500));
    let input_events = EVENTS.lock().unwrap()[callbacks_at_stop..]
        .iter()
        .filter(|e| e.msg == MIM_DATA || e.msg == MIM_LONGDATA)
        .count();
    assert_eq!(input_events, 0, "no input callbacks while the host is down");

    // Restart: the same instances work again without reopening. Writes sent before the claim is
    // back are dropped; the first record the new host sees must be the post-restart message, never
    // an outage write.
    let host2 = Host::start().expect("restart");
    let deadline = Instant::now() + Duration::from_secs(5);
    let mut first = None;
    while first.is_none() && Instant::now() < deadline {
        assert_eq!(s.data(out, 0x007F_3C90), MMSYSERR_NOERROR);
        first = recv(&host2, 100);
    }
    let (kind, bytes) = first.expect("output resumes after restart");
    assert_eq!(kind, KIND_SHORT);
    assert_eq!(bytes, vec![0x90, 0x3C, 0x7F], "outage writes must never reach the host");

    let deadline = Instant::now() + Duration::from_secs(5);
    let mut seen = false;
    while !seen && Instant::now() < deadline {
        host2.send_to_inputs(&[0x90, 0x40, 0x7F]).expect("send");
        seen = wait_for(|e| e.msg == MIM_DATA && e.instance == 2, Duration::from_millis(300)).is_some();
    }
    assert!(seen, "input resumes after restart on the same instance");
}


#[test]
fn slot_exhaustion_reports_allocated_then_recovers() {
    let _g = serial();
    let _host = Host::start().expect("host");
    // Fill all eight slots with claims from this process.
    let mut claims = Vec::new();
    for _ in 0..vextmidi_proto::MAX_SLOTS {
        let mapped = Mapped::open().expect("open section");
        claims.push(Attachment::claim(mapped).expect("claim"));
    }
    let mut s = Session::new();
    assert_eq!(s.open_out(0x1, 1), Err(MMSYSERR_ALLOCATED));
    drop(claims);
    let h = s.open_out(0x1, 1).expect("open after slots are freed");
    assert_eq!(s.data(h, 0x90), MMSYSERR_NOERROR);
}

/// The child process: loads the DLL copy named in the environment, opens an output and an input,
/// announces READY, sends one short message, and prints INPUT when a broadcast arrives. It runs
/// only when re-invoked by `two_processes_broadcast_and_janitor_frees_the_killed_child`.
#[test]
fn child_entry() {
    if std::env::var("VEXTMIDI_CHILD_DLL").is_err() {
        return;
    }
    let lib = child_lib();
    let mut out: usize = 0;
    let mut inp: usize = 0;
    let od = MidiOpenDesc { h_midi: 0x51, dw_callback: record_cb as *const () as usize, dw_instance: 1, dn_dev_node: 0, c_ids: 0 };
    let id = MidiOpenDesc { h_midi: 0x52, dw_callback: record_cb as *const () as usize, dw_instance: 2, dn_dev_node: 0, c_ids: 0 };
    // SAFETY: plain pointers to live locals.
    unsafe {
        assert_eq!((lib.mod_message)(0, MODM_OPEN, &mut out as *mut usize as usize, &od as *const _ as usize, CALLBACK_FUNCTION as usize), 0);
        assert_eq!((lib.mid_message)(0, MIDM_OPEN, &mut inp as *mut usize as usize, &id as *const _ as usize, CALLBACK_FUNCTION as usize), 0);
        assert_eq!((lib.mid_message)(0, MIDM_START, inp, 0, 0), 0);
        assert_eq!((lib.mod_message)(0, MODM_DATA, out, 0x0000_0091 | (0x01 << 8) | (0x02 << 16), 0), 0);
    }
    println!("READY");
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        if wait_for(|e| e.msg == MIM_DATA && e.hmidi == 0x52, Duration::from_millis(200)).is_some() {
            println!("INPUT");
            break;
        }
        if Instant::now() > deadline {
            break;
        }
    }
    // Keep the claim until the parent kills this process.
    std::thread::sleep(Duration::from_secs(60));
}

/// The child's own copy of the lib: loaded from the path the parent passed on the command line.
fn child_lib() -> &'static Lib {
    LIB.get_or_init(|| {
        let p = std::env::var("VEXTMIDI_CHILD_DLL").expect("dll path");
        load_path(std::path::Path::new(&p))
    })
}

#[test]
fn two_processes_broadcast_and_janitor_frees_the_killed_child() {
    let _g = serial();
    let host = Host::start().expect("host");
    let mut s = Session::new();
    let out = s.open_out(0x1, 1).expect("parent out");
    let inp = s.open_in(0x2, 2).expect("parent in");
    assert_eq!(call(false, MIDM_START, inp, 0, 0), MMSYSERR_NOERROR);

    let exe = std::env::current_exe().expect("exe");
    let dll = temp_copy().to_string_lossy().into_owned();
    let mut child = Command::new(exe)
        .args(["--exact", "child_entry", "--nocapture", "--test-threads=1"])
        .env("VEXTMIDI_CHILD_DLL", &dll)
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("spawn child");
    let stdout = child.stdout.take().expect("child stdout");
    let (tx, rx) = mpsc::channel::<String>();
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    let wait_line = |want: &str, secs: u64| -> bool {
        let deadline = Instant::now() + Duration::from_secs(secs);
        while Instant::now() < deadline {
            if let Ok(l) = rx.recv_timeout(Duration::from_millis(100)) {
                if l.contains(want) {
                    return true;
                }
            }
        }
        false
    };
    assert!(wait_line("READY", 20), "child did not start");

    // Both clients reach the host: the child's short (0x91) and the parent's (0x90).
    assert_eq!(s.data(out, 0x007F_3C90), MMSYSERR_NOERROR);
    let mut kinds = Vec::new();
    for _ in 0..2 {
        if let Some((kind, bytes)) = recv(&host, 5000) {
            kinds.push((kind, bytes));
        }
    }
    assert!(kinds.contains(&(KIND_SHORT, vec![0x91, 0x01, 0x02])), "child output: {kinds:?}");
    assert!(kinds.contains(&(KIND_SHORT, vec![0x90, 0x3C, 0x7F])), "parent output: {kinds:?}");

    // A broadcast reaches the parent's input and the child's input.
    let deadline = Instant::now() + Duration::from_secs(5);
    let mut parent_got = false;
    while !parent_got && Instant::now() < deadline {
        host.send_to_inputs(&[0x90, 0x40, 0x7F]).expect("broadcast");
        parent_got = wait_for(|e| e.msg == MIM_DATA && e.hmidi == 0x2, Duration::from_millis(300)).is_some();
    }
    assert!(parent_got, "parent input got the broadcast");
    assert!(wait_line("INPUT", 10), "child input got the broadcast");

    // Find the child's slot, kill it, and expect the janitor to free that slot.
    let child_pid = child.id();
    let slot = (0..vextmidi_proto::MAX_SLOTS)
        .find(|&i| host.slot_info(i).map(|si| si.claimed() && si.pid == child_pid).unwrap_or(false))
        .expect("child slot");
    child.kill().expect("kill child");
    let _ = child.wait();
    let deadline = Instant::now() + Duration::from_millis(2500);
    let mut freed = false;
    while Instant::now() < deadline {
        if host.slot_info(slot).map(|si| !si.claimed()).unwrap_or(false) {
            freed = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(freed, "janitor did not free the killed child's slot within 2.5 s");
}
