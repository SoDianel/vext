//! Host + clients in one test binary, over the real named section and events.
//!
//! Each `Client` is a driver-side stand-in written against `vextmidi-proto` only: it opens the
//! section and events by name, claims a slot, sets its flags, and uses its own rings. Tests are
//! serialized (they share `Local\` names). Child processes are used for the crash cases.
#![cfg(windows)]

use std::ffi::c_void;
use std::io::{BufRead, BufReader, Write};
use std::process::{Command, Stdio};
use std::sync::{mpsc, Barrier, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use vextmidi_host::win::process_creation_time;
use vextmidi_host::{Host, HostError};
use vextmidi_proto::section::{ClientError, SlotError, SlotId};
use vextmidi_proto::{
    header::d2h_ring_off, Header, Record, Section, FLAG_INPUT_OPEN, FLAG_OUTPUT_OPEN, KIND_CONTROL, KIND_SHORT,
    KIND_SYSEX, MAX_MESSAGE, MAX_SLOTS, MAX_SYSEX_LOGICAL, NAME_D2H, NAME_H2D, NAME_SECTION, RING_CTRL_SIZE,
    SECTION_SIZE,
};
use windows::core::PCWSTR;
use windows::Win32::Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE, WAIT_OBJECT_0};
use windows::Win32::System::Memory::{
    CreateFileMappingW, MapViewOfFile, OpenFileMappingW, UnmapViewOfFile, VirtualQuery, FILE_MAP_ALL_ACCESS,
    MEMORY_BASIC_INFORMATION, MEMORY_MAPPED_VIEW_ADDRESS, PAGE_READWRITE,
};
use windows::Win32::System::Threading::{OpenEventW, SetEvent, WaitForSingleObject, EVENT_ALL_ACCESS};

static SERIAL: Mutex<()> = Mutex::new(());

fn serial() -> MutexGuard<'static, ()> {
    SERIAL.lock().unwrap_or_else(|e| e.into_inner())
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn open_event(name: &str) -> Result<HANDLE, String> {
    let w = wide(name);
    // SAFETY: NUL-terminated name, valid for the call.
    unsafe { OpenEventW(EVENT_ALL_ACCESS, false, PCWSTR(w.as_ptr())) }.map_err(|e| format!("OpenEventW {name}: {e}"))
}

/// Client-side stand-in for a driver instance: one claimed slot, its flags, its rings.
struct Client {
    section_handle: HANDLE,
    view: *mut u8,
    section: Section,
    h2d_ev: HANDLE,
    d2h_ev: HANDLE,
    id: SlotId,
    seq: u32,
}

impl Client {
    /// Opens the section, checks the epoch if given, claims a slot for this process and sets flags.
    fn connect(expected_epoch: Option<u64>, flags: u32) -> Result<Client, String> {
        let name = wide(NAME_SECTION);
        // SAFETY: NUL-terminated name, valid for the call.
        let section_handle = unsafe { OpenFileMappingW(FILE_MAP_ALL_ACCESS.0, false, PCWSTR(name.as_ptr())) }
            .map_err(|e| format!("OpenFileMappingW: {e}"))?;
        // SAFETY: live mapping handle; length 0 maps the whole section.
        let view = unsafe { MapViewOfFile(section_handle, FILE_MAP_ALL_ACCESS, 0, 0, 0) }.Value as *mut u8;
        let close_all = |view: *mut u8, handle: HANDLE| {
            if !view.is_null() {
                // SAFETY: `view` came from MapViewOfFile and is unmapped once here.
                let _ = unsafe { UnmapViewOfFile(MEMORY_MAPPED_VIEW_ADDRESS { Value: view as *mut c_void }) };
            }
            // SAFETY: `handle` came from OpenFileMappingW and is closed once here.
            let _ = unsafe { CloseHandle(handle) };
        };
        if view.is_null() {
            close_all(view, section_handle);
            return Err("MapViewOfFile failed".into());
        }
        let mut mbi = MEMORY_BASIC_INFORMATION::default();
        // SAFETY: `view` is live; `mbi` is a valid out buffer of the given size.
        let got = unsafe {
            VirtualQuery(Some(view as *const c_void), &mut mbi, std::mem::size_of::<MEMORY_BASIC_INFORMATION>())
        };
        if got == 0 {
            close_all(view, section_handle);
            return Err("VirtualQuery failed".into());
        }
        // SAFETY: `view` is 8-aligned and valid for the mapped region size reported by the OS.
        let section = match unsafe { Section::from_raw(view, mbi.RegionSize) } {
            Ok(s) => s,
            Err(e) => {
                close_all(view, section_handle);
                return Err(format!("layout: {e:?}"));
            }
        };
        if let Some(e) = expected_epoch {
            if section.epoch() != e {
                close_all(view, section_handle);
                return Err("epoch mismatch".into());
            }
        }
        let pid = std::process::id();
        let Some(created) = process_creation_time(pid) else {
            close_all(view, section_handle);
            return Err("own creation time".into());
        };
        let Some(id) = section.claim(pid, created) else {
            close_all(view, section_handle);
            return Err("no free slot".into());
        };
        let mut client = Client {
            section_handle,
            view,
            section,
            h2d_ev: HANDLE::default(),
            d2h_ev: HANDLE::default(),
            id,
            seq: 0,
        };
        // From here on, dropping `client` releases the claim and closes everything.
        client.h2d_ev = open_event(NAME_H2D[id.index])?;
        client.d2h_ev = open_event(NAME_D2H)?;
        section.set_flags(&id, flags).map_err(|e| format!("set_flags: {e:?}"))?;
        Ok(client)
    }

    fn slot(&self) -> usize {
        self.id.index
    }

    /// Client -> host.
    fn send(&mut self, kind: u16, payload: &[u8]) -> Result<(), ClientError> {
        self.seq = self.seq.wrapping_add(1);
        self.section.client_push(&self.id, kind, 0, self.seq, payload)?;
        // SAFETY: event handle is open until Drop.
        unsafe { SetEvent(self.d2h_ev) }.expect("SetEvent d2h");
        Ok(())
    }

    /// Host -> client, non-blocking.
    fn try_recv(&self, buf: &mut [u8]) -> Option<Record> {
        self.section.client_pop(&self.id, buf).expect("client_pop")
    }

    /// Host -> client, waits up to `timeout`.
    fn recv(&self, buf: &mut [u8], timeout: Duration) -> Option<Record> {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(r) = self.try_recv(buf) {
                return Some(r);
            }
            let now = Instant::now();
            if now >= deadline {
                return None;
            }
            let ms = (deadline - now).as_millis() as u32;
            // SAFETY: event handle is open until Drop.
            let r = unsafe { WaitForSingleObject(self.h2d_ev, ms) };
            assert!(r == WAIT_OBJECT_0 || r.0 == 258, "wait failed: {r:?}");
        }
    }

    /// Host-side write into this slot's h2d ring, as the host would do (tagged with the claim).
    fn host_push_h2d(&self, kind: u16, payload: &[u8]) {
        let gen = self.section.slot_info(self.id.index).unwrap().generation;
        self.section
            .ring_h2d(self.id.index)
            .unwrap()
            .push(kind, 0, vextmidi_proto::tag_sequence(gen, 1), payload)
            .expect("h2d push");
    }

    /// Host-side read of this slot's d2h ring (no policy), used where the host policy would drop
    /// the message on purpose (SysEx above the logical limit).
    fn host_pop_d2h(&self, buf: &mut [u8]) -> Option<Record> {
        self.section.ring_d2h(self.id.index).unwrap().pop(buf).expect("d2h pop")
    }

    fn epoch_now(&self) -> u64 {
        self.section.epoch()
    }

    fn header_now(&self) -> Header {
        self.section.header().expect("header decodes")
    }

    /// Flips one payload byte of the first record in this slot's d2h ring (shared memory).
    fn corrupt_first_d2h_payload(&self) {
        let off = d2h_ring_off(self.id.index).unwrap() + RING_CTRL_SIZE + 16;
        // SAFETY: the record was just pushed, so this byte is inside the section.
        unsafe { *self.view.add(off) ^= 0x40 };
    }
}

impl Drop for Client {
    fn drop(&mut self) {
        // Stale claims (epoch changed, slot already freed) are refused by `release`; that is fine.
        let _ = self.section.release(&self.id);
        // SAFETY: handles and view were obtained in `connect` (and the event handles only if set,
        // which is checked here) and are released exactly once.
        unsafe {
            if !self.h2d_ev.0.is_null() {
                let _ = CloseHandle(self.h2d_ev);
            }
            if !self.d2h_ev.0.is_null() {
                let _ = CloseHandle(self.d2h_ev);
            }
            let _ = UnmapViewOfFile(MEMORY_MAPPED_VIEW_ADDRESS { Value: self.view as *mut c_void });
            let _ = CloseHandle(self.section_handle);
        }
    }
}

/// Deterministic SysEx of exactly `len` bytes: F0 ... F7 with a position-dependent pattern.
fn sysex(len: usize, seed: u8) -> Vec<u8> {
    let mut v = vec![0u8; len];
    v[0] = 0xF0;
    for (i, b) in v.iter_mut().enumerate().take(len - 1).skip(1) {
        *b = ((i as u32).wrapping_mul(31) as u8).wrapping_add(seed) & 0x7F;
    }
    v[len - 1] = 0xF7;
    v
}

/// Section size the protocol requires.
fn required_total() -> usize {
    SECTION_SIZE
}

/// Creates a section with the protocol's name and the given size (default security). The caller
/// closes the handle. Used only to simulate pre-existing sections.
fn create_test_section(size: usize) -> HANDLE {
    let name = wide(NAME_SECTION);
    // SAFETY: invalid handle => anonymous mapping; default security; NUL-terminated name.
    unsafe { CreateFileMappingW(INVALID_HANDLE_VALUE, None, PAGE_READWRITE, 0, size as u32, PCWSTR(name.as_ptr())) }
        .expect("create test section")
}

const IN_OUT: u32 = FLAG_INPUT_OPEN | FLAG_OUTPUT_OPEN;

#[test]
fn second_start_is_refused_while_running() {
    let _g = serial();
    let host = Host::start().expect("first start");
    match Host::start() {
        Err(HostError::AlreadyRunning) => {}
        other => panic!("expected AlreadyRunning, got {:?}", other.map(|_| ())),
    }
    host.stop();
}

#[test]
fn loopback_short_and_60000_byte_sysex_both_ways() {
    let _g = serial();
    let host = Host::start().expect("start");
    let mut c = Client::connect(Some(host.epoch()), IN_OUT).expect("connect");
    let mut buf = vec![0u8; 65_535];

    assert_eq!(host.send_to_inputs(&[0x90, 0x3C, 0x64]).expect("send short"), 1);
    let r = c.recv(&mut buf, Duration::from_secs(2)).expect("short arrives");
    assert_eq!((r.kind, r.len), (KIND_SHORT, 3));
    assert_eq!(&buf[..3], &[0x90, 0x3C, 0x64]);

    let out = sysex(MAX_SYSEX_LOGICAL, 1);
    assert_eq!(host.send_to_inputs(&out).expect("send sysex"), 1);
    let r = c.recv(&mut buf, Duration::from_secs(2)).expect("sysex arrives");
    assert_eq!((r.kind, r.len), (KIND_SYSEX, MAX_SYSEX_LOGICAL));
    assert!(buf[..r.len] == out[..], "host->client sysex corrupted");

    c.send(KIND_SHORT, &[0x80, 0x3C, 0x00]).unwrap();
    let got = host.recv_from_outputs(&mut buf, 2000).expect("recv short").expect("present");
    assert_eq!((got.slot, got.kind, got.len), (c.slot(), KIND_SHORT, 3));
    assert_eq!(&buf[..3], &[0x80, 0x3C, 0x00]);

    let back = sysex(MAX_SYSEX_LOGICAL, 9);
    c.send(KIND_SYSEX, &back).unwrap();
    let got = host.recv_from_outputs(&mut buf, 2000).expect("recv sysex").expect("present");
    assert_eq!((got.kind, got.len), (KIND_SYSEX, MAX_SYSEX_LOGICAL));
    assert!(buf[..got.len] == back[..], "client->host sysex corrupted");

    assert_eq!(host.recv_from_outputs(&mut buf, 0).expect("poll"), None);
    let c_stats = host.counters();
    assert_eq!((c_stats.sent, c_stats.received), (2, 2));
    assert_eq!((c_stats.rate_limited, c_stats.oversize, c_stats.corrupt), (0, 0, 0));
    drop(c);
    host.stop();
}

#[test]
fn refused_and_no_reader_sends() {
    let _g = serial();
    let host = Host::start().expect("start");
    let mut too_long = sysex(MAX_SYSEX_LOGICAL, 3);
    too_long.insert(1, 0x00);
    assert_eq!(host.send_to_inputs(&too_long), Err(HostError::InvalidArgument));
    assert_eq!(host.send_to_inputs(&[0xF0, 0x01]), Err(HostError::InvalidArgument));
    assert_eq!(host.send_to_inputs(&[]), Err(HostError::InvalidArgument));
    assert_eq!(host.send_to_inputs(&[0x90, 1, 2, 3]), Err(HostError::InvalidArgument));
    // No client has its INPUT side open: nothing is delivered, and that is not an error.
    assert_eq!(host.send_to_inputs(&[0x90, 1, 2]).unwrap(), 0);
    host.stop();
}

#[test]
fn heartbeat_and_epoch_change_across_restart() {
    let _g = serial();
    let host = Host::start().expect("start");
    let e1 = host.epoch();
    let c = Client::connect(Some(e1), IN_OUT).expect("connect");
    let hb0 = host.heartbeat();
    std::thread::sleep(Duration::from_millis(600));
    let hb1 = host.heartbeat();
    assert!(hb1 > hb0, "heartbeat did not advance ({hb0} -> {hb1})");

    host.stop();
    assert_eq!(c.epoch_now(), 0, "stop must retire the epoch");
    let frozen = c.header_now().heartbeat;
    std::thread::sleep(Duration::from_millis(400));
    assert_eq!(c.header_now().heartbeat, frozen, "heartbeat must stop after stop()");
    drop(c);

    // Nobody holds the section any more, so this start creates a fresh one with a fresh epoch.
    // (Strictly greater epochs are checked where a client keeps the section open.)
    let host2 = Host::start().expect("restart");
    let e2 = host2.epoch();
    assert_ne!(e1, e2, "epoch must change on restart");
    assert!(Client::connect(Some(e1), IN_OUT).is_err(), "old epoch must be rejected");
    let c2 = Client::connect(Some(e2), IN_OUT).expect("connect after restart");
    let h0 = host2.heartbeat();
    std::thread::sleep(Duration::from_millis(600));
    assert!(host2.heartbeat() > h0, "heartbeat must advance after restart");
    drop(c2);
    host2.stop();
}

#[test]
fn corrupted_record_fails_closed_and_frees_the_slot() {
    let _g = serial();
    let host = Host::start().expect("start");
    let mut c = Client::connect(Some(host.epoch()), IN_OUT).expect("connect");
    c.send(KIND_SHORT, &[1, 2, 3]).unwrap();
    c.corrupt_first_d2h_payload();
    let mut buf = [0u8; 64];
    // The bad record is refused, its slot is freed, and the host keeps running.
    assert_eq!(host.recv_from_outputs(&mut buf, 0).expect("recv"), None);
    assert_eq!(host.counters().corrupt, 1);
    let info = host.slot_info(c.slot()).unwrap();
    assert!(!info.claimed(), "corrupt slot must be freed");
    // The freed claim is refused (NotClaimed: the slot is free now).
    assert_eq!(c.send(KIND_SHORT, &[9]), Err(ClientError::Slot(SlotError::NotClaimed)));
    drop(c);
    host.stop();
}

#[test]
fn vext_request_needs_one_shot_authorization() {
    let _g = serial();
    let host = Host::start().expect("start");
    let mut c = Client::connect(Some(host.epoch()), IN_OUT).expect("connect");
    let id = b"0123456789abcdef0123456789abcdef";
    let mut req = vec![0xF0, 0x7D, b'V', b'E', b'X', b'T', 0x01];
    req.extend_from_slice(id);
    req.extend_from_slice(b"{\"op\":\"ping\"}");
    req.push(0xF7);
    let mut buf = vec![0u8; 65_535];

    c.send(KIND_SYSEX, &req).unwrap();
    assert_eq!(host.recv_from_outputs(&mut buf, 100).expect("recv"), None);
    assert_eq!(host.counters().unauthorized, 1);

    host.authorize(id).expect("authorize");
    c.send(KIND_SYSEX, &req).unwrap();
    let got = host.recv_from_outputs(&mut buf, 2000).expect("recv").expect("delivered");
    assert_eq!(got.len, req.len());
    assert!(buf[..got.len] == req[..]);
    c.send(KIND_SYSEX, &req).unwrap();
    assert_eq!(host.recv_from_outputs(&mut buf, 100).expect("recv"), None);
    assert_eq!(host.counters().unauthorized, 2);
    drop(c);
    host.stop();
}

#[test]
fn restart_adopts_section_held_open_by_client_and_refuses_old_claims() {
    let _g = serial();
    let host = Host::start().expect("start");
    let e1 = host.epoch();
    let old = Client::connect(Some(e1), IN_OUT).expect("client keeps its handles");
    host.stop();
    assert_eq!(old.epoch_now(), 0);

    let host2 = Host::start().expect("restart adopts the section the client still holds");
    let e2 = host2.epoch();
    assert!(e2 > e1, "epoch must increase: {e1} -> {e2}");
    // Every claim from before the restart is stale: the old client must re-claim.
    assert!(old.section.validate_claim(&old.id).is_err());
    let mut old = old;
    assert_eq!(old.send(KIND_SHORT, &[1]), Err(ClientError::Slot(SlotError::StaleClaim)));

    let mut c2 = Client::connect(Some(e2), IN_OUT).expect("re-claim after restart");
    let mut buf = vec![0u8; 65_535];
    assert_eq!(host2.send_to_inputs(&[0x90, 0x3C, 0x64]).unwrap(), 1);
    let r = c2.recv(&mut buf, Duration::from_secs(2)).expect("client receives");
    assert_eq!(r.len, 3);
    c2.send(KIND_SHORT, &[0x80, 0x3C, 0x00]).unwrap();
    let got = host2.recv_from_outputs(&mut buf, 2000).expect("recv").expect("present");
    assert_eq!((got.slot, got.len), (c2.slot(), 3));
    drop(c2);
    drop(old);
    host2.stop();
}

#[test]
fn stale_records_from_an_earlier_claim_are_never_delivered() {
    let _g = serial();
    let host = Host::start().expect("start");
    let old = Client::connect(Some(host.epoch()), IN_OUT).expect("first claim");
    let slot = old.slot();
    // Written to the first claim's ring, never read, then the claim is released.
    assert_eq!(host.send_to_inputs(&[0x90, 0x01, 0x01]).unwrap(), 1);
    drop(old);
    let mut new = Client::connect(Some(host.epoch()), IN_OUT).expect("second claim");
    assert_eq!(new.slot(), slot, "the lowest free slot is reused");
    assert_eq!(host.send_to_inputs(&[0x90, 0x02, 0x02]).unwrap(), 1);
    let mut buf = [0u8; 16];
    let r = new.recv(&mut buf, Duration::from_secs(2)).expect("new message");
    assert_eq!(&buf[..3], &[0x90, 0x02, 0x02]);
    assert_eq!(r.len, 3);
    assert!(new.try_recv(&mut buf).is_none(), "the old record must not reappear");
    new.send(KIND_SHORT, &[7]).unwrap();
    drop(new);
    host.stop();
}

/// WinMM RESET and other driver control records, unknown kinds and zero-length records are never
/// returned to the caller: only the real messages come back, in order, and the counters say why
/// the rest was dropped.
#[test]
fn control_unknown_and_empty_records_are_never_returned() {
    let _g = serial();
    let host = Host::start().expect("start");
    let mut c = Client::connect(Some(host.epoch()), IN_OUT).expect("connect");
    let mut buf = vec![0u8; 65_535];

    c.send(KIND_CONTROL, &[]).unwrap(); // midiOutReset from the driver
    c.send(KIND_SHORT, &[0x90, 0x01, 0x7F]).unwrap();
    c.send(KIND_CONTROL, &[1, 2]).unwrap();
    c.send(99, &[5, 5, 5]).unwrap(); // unknown kind
    c.send(KIND_SHORT, &[0x90, 0x02, 0x7F]).unwrap();
    c.send(KIND_SHORT, &[]).unwrap(); // zero-length MIDI
    c.send(KIND_CONTROL, &[]).unwrap(); // reset again
    c.send(KIND_SHORT, &[0x90, 0x03, 0x7F]).unwrap();

    for expect in [0x01u8, 0x02, 0x03] {
        let r = host.recv_from_outputs(&mut buf, 2000).expect("recv").expect("a real message");
        assert_eq!((r.slot, r.kind, r.len), (c.slot(), KIND_SHORT, 3));
        assert_eq!(&buf[..3], &[0x90, expect, 0x7F], "in order");
    }
    assert_eq!(host.recv_from_outputs(&mut buf, 100).expect("poll"), None, "nothing else is returned");

    let counters = host.counters();
    assert_eq!(counters.received, 3);
    assert_eq!(counters.control, 3);
    assert_eq!(counters.unknown_kind, 1);
    assert_eq!(counters.empty, 1);
    assert_eq!(counters.rate_limited, 0);
    drop(c);
    host.stop();
}

/// A flood of control records from one client costs no rate-limit budget and does not starve a
/// second client: the real messages of the second client all arrive, early in the round-robin.
#[test]
fn control_flood_neither_spends_budget_nor_starves_other_slots() {
    let _g = serial();
    let host = Host::start().expect("start");
    let e = host.epoch();
    let mut flooder = Client::connect(Some(e), FLAG_OUTPUT_OPEN).expect("flooder");
    let mut real = Client::connect(Some(e), FLAG_OUTPUT_OPEN).expect("real");
    // More control records than the 2000 messages/s burst: if they were charged, the real
    // messages below would be refused.
    const FLOOD: u32 = 3000;
    const REAL: u32 = 300;
    for _ in 0..FLOOD {
        flooder.send(KIND_CONTROL, &[0, 0, 0, 0]).expect("flood record fits the ring");
    }
    for seq in 0..REAL {
        real.send(KIND_SHORT, &[0x90, seq as u8, 0x40]).unwrap();
    }

    let mut buf = vec![0u8; 65_535];
    let mut controls_before_first_real: Option<u64> = None;
    for seq in 0..REAL {
        let r = host.recv_from_outputs(&mut buf, 2000).expect("recv").expect("a real message");
        if seq == 0 {
            controls_before_first_real = Some(host.counters().control);
        }
        assert_eq!((r.slot, r.len), (real.slot(), 3), "real messages come from the real client");
        assert_eq!(buf[1], seq as u8, "in order");
    }
    // Round-robin: the real client was served after at most one flood record.
    assert!(controls_before_first_real.unwrap() <= 1, "flood starved the other slot");
    // Drain the rest of the flood (each zero-timeout call consumes records until one is dropped).
    let until = Instant::now() + Duration::from_secs(5);
    while host.counters().control < FLOOD as u64 && Instant::now() < until {
        assert_eq!(host.recv_from_outputs(&mut buf, 0).expect("drain"), None);
    }
    let counters = host.counters();
    assert_eq!(counters.control, FLOOD as u64, "every flood record was counted and dropped");
    assert_eq!(counters.rate_limited, 0, "control records consume no budget");
    assert_eq!(counters.received, REAL as u64);
    drop((flooder, real));
    host.stop();
}

/// Child process used by the crash tests. Runs only when `VEXTMIDI_TEST_CHILD` is set.
/// `host`: starts a host and never stops it. `client`: connects at `VEXTMIDI_TEST_EPOCH`.
#[test]
#[ignore = "child helper for the crash tests"]
fn crash_child_helper() {
    let Ok(mode) = std::env::var("VEXTMIDI_TEST_CHILD") else {
        return;
    };
    match mode.as_str() {
        "host" => {
            let host = Host::start().expect("child host start");
            println!("READY {}", host.epoch());
            std::io::stdout().flush().ok();
            loop {
                std::thread::sleep(Duration::from_secs(60));
            }
        }
        "client" => {
            let epoch: u64 = std::env::var("VEXTMIDI_TEST_EPOCH").unwrap().parse().unwrap();
            let c = Client::connect(Some(epoch), IN_OUT).expect("child client connect");
            println!("READY {} {}", c.slot(), std::process::id());
            std::io::stdout().flush().ok();
            loop {
                std::thread::sleep(Duration::from_secs(60));
            }
        }
        other => panic!("unknown child mode {other}"),
    }
}

/// Spawns this test binary as a child running `crash_child_helper` in `mode`; returns the child and
/// the `READY` line's fields.
fn spawn_child(mode: &str, epoch: Option<u64>) -> (std::process::Child, Vec<String>) {
    let exe = std::env::current_exe().expect("test exe");
    let mut cmd = Command::new(exe);
    cmd.args(["crash_child_helper", "--exact", "--ignored", "--nocapture"])
        .env("VEXTMIDI_TEST_CHILD", mode)
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    if let Some(e) = epoch {
        cmd.env("VEXTMIDI_TEST_EPOCH", e.to_string());
    }
    let mut child = cmd.spawn().expect("spawn child");
    let mut out = BufReader::new(child.stdout.take().expect("child stdout"));
    loop {
        let mut line = String::new();
        let n = out.read_line(&mut line).expect("read child");
        assert!(n > 0, "child exited before READY");
        if let Some(rest) = line.trim().strip_prefix("READY") {
            return (child, rest.split_whitespace().map(str::to_string).collect());
        }
    }
}

/// A host that dies without stop() (killed while a client holds handles) does not block the next
/// start; the new start adopts the section and the epoch is strictly greater.
#[test]
fn crash_recovery_after_killed_host() {
    let _g = serial();
    let (mut child, fields) = spawn_child("host", None);
    let child_epoch: u64 = fields[0].parse().unwrap();
    assert_ne!(child_epoch, 0);
    let c = Client::connect(Some(child_epoch), IN_OUT).expect("client opens the child's section");

    child.kill().expect("kill child host");
    child.wait().expect("reap child");

    let host = Host::start().expect("start after crash must succeed");
    let e = host.epoch();
    assert!(e > child_epoch, "epoch must increase after crash: {child_epoch} -> {e}");
    assert!(c.section.validate_claim(&c.id).is_err(), "claims from the crashed host are stale");
    drop(c);

    let mut c2 = Client::connect(Some(e), IN_OUT).expect("re-claim");
    let mut buf = vec![0u8; 65_535];
    assert_eq!(host.send_to_inputs(&[0x90, 0x40, 0x7F]).unwrap(), 1);
    let r = c2.recv(&mut buf, Duration::from_secs(2)).expect("client receives after crash");
    assert_eq!(r.len, 3);
    c2.send(KIND_SHORT, &[1]).unwrap();
    assert!(host.recv_from_outputs(&mut buf, 2000).unwrap().is_some());
    drop(c2);
    host.stop();
}

/// A client process killed while it holds a slot: the janitor frees the slot within a few seconds,
/// and the slot can be claimed again.
#[test]
fn killed_client_slot_is_freed_by_the_janitor() {
    let _g = serial();
    let host = Host::start().expect("start");
    let (mut child, fields) = spawn_child("client", Some(host.epoch()));
    let slot: usize = fields[0].parse().unwrap();
    let child_pid: u32 = fields[1].parse().unwrap();
    let info = host.slot_info(slot).unwrap();
    assert!(info.claimed());
    assert_eq!(info.pid, child_pid);
    assert_eq!(info.flags, IN_OUT);

    child.kill().expect("kill child client");
    child.wait().expect("reap child client");

    let started = Instant::now();
    loop {
        if !host.slot_info(slot).unwrap().claimed() {
            break;
        }
        assert!(started.elapsed() < Duration::from_secs(4), "janitor did not free slot {slot} in time");
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(started.elapsed() < Duration::from_secs(3), "freed after {:?}", started.elapsed());

    let c = Client::connect(Some(host.epoch()), IN_OUT).expect("slot can be claimed again");
    assert_eq!(c.slot(), slot);
    drop(c);
    host.stop();
}

#[test]
fn three_drivers_get_distinct_slots_and_broadcast_reaches_the_input_readers_in_order() {
    let _g = serial();
    let host = Host::start().expect("start");
    let e = host.epoch();
    let a = Client::connect(Some(e), FLAG_INPUT_OPEN).expect("a");
    let b = Client::connect(Some(e), FLAG_INPUT_OPEN).expect("b");
    let o = Client::connect(Some(e), FLAG_OUTPUT_OPEN).expect("output-only");
    let mut slots = vec![a.slot(), b.slot(), o.slot()];
    slots.sort_unstable();
    slots.dedup();
    assert_eq!(slots.len(), 3, "three distinct slots");

    for n in 0..3u8 {
        assert_eq!(host.send_to_inputs(&[0x90, 0x10 + n, 0x7F]).unwrap(), 2, "two input readers");
    }
    let mut buf = [0u8; 16];
    for reader in [&a, &b] {
        for n in 0..3u8 {
            let r = reader.recv(&mut buf, Duration::from_secs(2)).expect("message");
            assert_eq!((r.len, buf[1]), (3, 0x10 + n), "in order");
        }
        assert!(reader.try_recv(&mut buf).is_none());
    }
    assert!(o.recv(&mut buf, Duration::from_millis(100)).is_none(), "output-only client gets nothing");
    drop((a, b, o));
    host.stop();
}

#[test]
fn two_drivers_writing_output_at_once_lose_nothing_and_corrupt_nothing() {
    let _g = serial();
    let host = Host::start().expect("start");
    let e = host.epoch();
    const PER_CLIENT: u32 = 300;
    let barrier = std::sync::Arc::new(Barrier::new(2));
    let mut done_senders = Vec::new();
    let mut threads = Vec::new();
    for marker in [1u8, 2u8] {
        let barrier = std::sync::Arc::clone(&barrier);
        let (done_tx, done) = mpsc::channel::<()>();
        done_senders.push(done_tx);
        threads.push(std::thread::spawn(move || {
            let mut c = Client::connect(Some(e), FLAG_OUTPUT_OPEN).expect("client connect");
            barrier.wait();
            for seq in 0..PER_CLIENT {
                let len = 1 + ((seq as usize) * 37 + marker as usize) % 400;
                let mut payload = vec![marker, (seq >> 8) as u8, seq as u8];
                payload.extend((0..len).map(|i| (i as u8) ^ (seq as u8) ^ marker));
                loop {
                    match c.send(KIND_SYSEX, &payload) {
                        Ok(()) => break,
                        Err(ClientError::Push(_)) => std::thread::yield_now(),
                        Err(e) => panic!("send: {e:?}"),
                    }
                }
            }
            // Keep the claim until the host has read everything (the janitor and release would
            // otherwise drop records the host has not taken yet).
            done.recv().ok();
            c.slot()
        }));
    }
    let mut next: [u32; 3] = [0; 3]; // expected seq per marker
    let mut slot_of: [Option<usize>; 3] = [None; 3];
    let mut buf = vec![0u8; 65_535];
    let total = 2 * PER_CLIENT;
    let mut got = 0;
    let deadline = Instant::now() + Duration::from_secs(20);
    while got < total {
        assert!(Instant::now() < deadline, "timed out after {got} of {total} messages");
        let Some(r) = host.recv_from_outputs(&mut buf, 200).expect("recv") else {
            continue;
        };
        let marker = buf[0] as usize;
        let seq = ((buf[1] as u32) << 8) | buf[2] as u32;
        assert!(marker == 1 || marker == 2, "unknown marker {marker}");
        assert_eq!(seq, next[marker], "per-client order and no loss");
        let len = 1 + ((seq as usize) * 37 + marker) % 400;
        assert_eq!(r.len, 3 + len, "length");
        for (i, b) in buf[3..r.len].iter().enumerate() {
            assert_eq!(*b, (i as u8) ^ (seq as u8) ^ marker as u8, "payload byte {i} of seq {seq}");
        }
        match slot_of[marker] {
            None => slot_of[marker] = Some(r.slot),
            Some(s) => assert_eq!(s, r.slot, "one client = one slot"),
        }
        next[marker] += 1;
        got += 1;
    }
    assert_ne!(slot_of[1], slot_of[2], "two clients, two slots");
    // Release the clients: their receivers see a disconnect.
    drop(done_senders);
    for t in threads {
        t.join().expect("client thread");
    }
    host.stop();
}

#[test]
fn slow_reader_fills_only_its_own_ring() {
    let _g = serial();
    let host = Host::start().expect("start");
    let e = host.epoch();
    let slow = Client::connect(Some(e), FLAG_INPUT_OPEN).expect("slow");
    let fast = Client::connect(Some(e), FLAG_INPUT_OPEN).expect("fast");
    let mut buf = [0u8; 16];
    const N: usize = 6000; // 24-byte records: the slow ring holds about 5400 before it is full
    for i in 0..N {
        let delivered = host.send_to_inputs(&[0x90, (i % 128) as u8, 0x40]).expect("send never fails while fast reads");
        assert!((1..=2).contains(&delivered));
        let r = fast.recv(&mut buf, Duration::from_secs(2)).expect("fast keeps receiving");
        assert_eq!((r.len, buf[1]), (3, (i % 128) as u8), "fast reader in order at {i}");
    }
    assert!(fast.try_recv(&mut buf).is_none());
    assert_eq!(host.slot_dropped(fast.slot()), 0, "the fast reader never loses a message");
    let dropped = host.slot_dropped(slow.slot());
    assert!(dropped > 0, "the slow reader's ring must have overflowed");
    // What the slow reader still holds plus what was dropped for it is everything sent.
    let mut held = 0u64;
    while slow.try_recv(&mut buf).is_some() {
        held += 1;
    }
    assert_eq!(held + dropped, N as u64, "no message lost except those counted as dropped");
    drop((slow, fast));
    host.stop();
}

#[test]
fn full_size_record_round_trip_per_slot() {
    let _g = serial();
    let host = Host::start().expect("start");
    let e = host.epoch();
    let mut a = Client::connect(Some(e), IN_OUT).expect("a");
    let b = Client::connect(Some(e), IN_OUT).expect("b");
    let mut buf = vec![0u8; 65_535];

    // Logical SysEx at the host's limit, to each slot.
    let msg = sysex(MAX_SYSEX_LOGICAL, 40);
    assert_eq!(host.send_to_inputs(&msg).unwrap(), 2, "broadcast to both slots");
    for c in [&a, &b] {
        let r = c.recv(&mut buf, Duration::from_secs(2)).expect("60000-byte sysex");
        assert_eq!((r.kind, r.len), (KIND_SYSEX, MAX_SYSEX_LOGICAL));
        assert!(buf[..r.len] == msg[..]);
        assert!(c.try_recv(&mut buf).is_none());
    }

    // The transport record maximum (65535 bytes) per slot, both directions, at ring level: the
    // host policy refuses SysEx above the 60000 logical limit by design, so the host side is
    // emulated here.
    let max = sysex(MAX_MESSAGE, 77);
    for c in [&a, &b] {
        c.host_push_h2d(KIND_SYSEX, &max);
        let r = c.recv(&mut buf, Duration::from_secs(2)).expect("65535-byte record");
        assert_eq!((r.kind, r.len), (KIND_SYSEX, MAX_MESSAGE));
        assert!(buf[..r.len] == max[..]);
    }
    a.send(KIND_SYSEX, &max).unwrap();
    assert!(b.host_pop_d2h(&mut buf).is_none(), "b's ring must not contain a's message");
    let r = a.host_pop_d2h(&mut buf).expect("65535-byte record upstream");
    assert_eq!((r.kind, r.len), (KIND_SYSEX, MAX_MESSAGE));
    assert!(buf[..r.len] == max[..]);
    drop((a, b));
    host.stop();
}

#[test]
fn stats_json_lists_every_slot() {
    let _g = serial();
    let host = Host::start().expect("start");
    let c = Client::connect(Some(host.epoch()), IN_OUT).expect("connect");
    let mut buf = vec![0u8; 4096];
    let n = host.stats_json(&mut buf).expect("fits");
    let text = std::str::from_utf8(&buf[..n]).unwrap();
    assert!(text.contains("\"slots\":["), "{text}");
    assert_eq!(text.matches("\"slot\":").count(), MAX_SLOTS, "{text}");
    assert!(text.contains(&format!("\"slot\":{},\"state\":1,\"pid\":{}", c.slot(), std::process::id())), "{text}");
    drop(c);
    host.stop();
}

#[test]
fn adopted_section_too_small_is_rejected() {
    let _g = serial();
    let small = create_test_section(4096);
    match Host::start() {
        Err(HostError::SectionTooSmall { have, need }) => {
            assert!(have < need, "have {have} need {need}");
            assert_eq!(need, required_total());
        }
        other => panic!("expected SectionTooSmall, got {:?}", other.map(|_| ())),
    }
    // SAFETY: `small` was created above and is closed exactly once here.
    unsafe { CloseHandle(small) }.expect("close small section");
    let host = Host::start().expect("start after the small section is released");
    host.stop();
}

#[test]
fn adopted_garbage_section_is_reinitialised() {
    let _g = serial();
    let total = required_total();
    let sec = create_test_section(total);
    // SAFETY: `sec` is a live mapping handle; the view is unmapped below.
    let view = unsafe { MapViewOfFile(sec, FILE_MAP_ALL_ACCESS, 0, 0, 0) }.Value as *mut u8;
    assert!(!view.is_null());
    // SAFETY: the section is `total` bytes long; the whole range is writable and ours here.
    unsafe { std::ptr::write_bytes(view, 0xA5, total) };
    // SAFETY: `view` came from MapViewOfFile above and is unmapped exactly once.
    unsafe { UnmapViewOfFile(MEMORY_MAPPED_VIEW_ADDRESS { Value: view as *mut c_void }) }.expect("unmap");

    let host = Host::start().expect("garbage section must be adopted and re-initialised");
    assert_ne!(host.epoch(), 0);
    for slot in 0..MAX_SLOTS {
        assert!(!host.slot_info(slot).unwrap().claimed(), "garbage claims must be cleared");
    }
    let mut c = Client::connect(Some(host.epoch()), IN_OUT).expect("client validates the new header");
    let mut buf = vec![0u8; 65_535];
    assert!(c.try_recv(&mut buf).is_none());
    assert_eq!(host.send_to_inputs(&[0x90, 0x3C, 0x64]).unwrap(), 1);
    let r = c.recv(&mut buf, Duration::from_secs(2)).expect("receive");
    assert_eq!(r.len, 3);
    c.send(KIND_SHORT, &[1]).unwrap();
    drop(c);
    host.stop();
    // SAFETY: `sec` was created above and is closed exactly once here.
    unsafe { CloseHandle(sec) }.expect("close test section");
}
