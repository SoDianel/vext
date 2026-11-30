//! Pure WinMM driver logic. No raw pointers, no Win32 calls: the exports layer validates
//! client memory, calls into `Driver`, then performs the `DriverCallback` requests it collected
//! in an `Outbox` after releasing the driver lock (so a client callback may re-enter the driver).
//!
//! Every callback is addressed to one open instance. `Target` carries that instance's callback,
//! its DCB flags, its client instance value and its `hMidi` handle (MIDIOPENDESC.hMidi), which is
//! passed back to WinMM as the `hDevice` argument of DriverCallback.
//!
//! Wire payloads sent through `Transport` (private protocol, see `transport::kind`):
//! * OPEN / CLOSE:  `[dir, slot]`  with dir 0 = output, 1 = input, slot = handle value (1..=8)
//! * DATA:          the 1..3 status/data bytes of the short message
//! * LONGDATA:      raw bytes of the client buffer
//! * RESET, INPUT_START, INPUT_STOP: empty
//! * IN_DATA (host to driver): `[status, d1, d2, ts_ms_le: u32]` (ts optional, 0 when absent)
//! * IN_LONGDATA (host to driver): raw bytes

use crate::transport::{kind, Transport, TransportError};
use crate::winmm::*;
use vextmidi_proto::MAX_MESSAGE;

/// Maps a transport failure to the MMRESULT WinMM sees.
fn to_mm(e: TransportError) -> u32 {
    match e {
        TransportError::HostGone => MMSYSERR_NODRIVER,
        TransportError::Full => MMSYSERR_ALLOCATED,
        TransportError::TooLarge | TransportError::Failed => MMSYSERR_ERROR,
    }
}

/// Simultaneous opens per direction.
pub const MAX_OPENS: usize = 8;
/// Largest MIDIHDR payload accepted (bytes). Larger client buffers are rejected.
pub const MAX_LONG: u32 = 64 * 1024;
/// Input buffers that may be queued by MIDM_ADDBUFFER per driver.
pub const IN_BUFS: usize = 8;
/// Callback requests produced by one call. The exports layer fires them after unlocking.
pub const OUTBOX_CAP: usize = 16;
/// Largest inbound long message the driver will accept from the host.
pub const MAX_IN_LONG: usize = MAX_MESSAGE;

/// Who receives a callback: one open instance.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Target {
    /// Client callback (function pointer, window or event handle) from the open.
    pub callback: usize,
    /// DCB_* flags derived from the CALLBACK_* type of the open.
    pub dcb_flags: u32,
    /// Client instance value (dwInstance / dwCallbackInstance) from the open.
    pub instance: usize,
    /// MIDIOPENDESC.hMidi from the open: the `hDevice` argument of DriverCallback.
    pub hdevice: usize,
}

/// Parameters of one open, as read from the client's MIDIOPENDESC and fdwOpen.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct OpenArgs {
    pub callback: usize,
    pub instance: usize,
    pub h_midi: usize,
    pub fdw_open: u32,
}

/// One DriverCallback to perform: `msg` with parameters `p1`, `p2`, addressed to `target`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CallbackRequest {
    pub target: Target,
    pub msg: u32,
    pub p1: usize,
    pub p2: usize,
}

/// Bounded list of pending callbacks. Fixed size: no heap on the callback path.
pub struct Outbox {
    items: [Option<CallbackRequest>; OUTBOX_CAP],
    len: usize,
}

impl Default for Outbox {
    fn default() -> Self {
        Outbox { items: [None; OUTBOX_CAP], len: 0 }
    }
}

impl Outbox {
    pub fn new() -> Self {
        Self::default()
    }
    /// Returns false (and drops nothing) when full.
    pub fn push(&mut self, r: CallbackRequest) -> bool {
        if self.len >= OUTBOX_CAP {
            return false;
        }
        self.items[self.len] = Some(r);
        self.len += 1;
        true
    }
    pub fn room(&self) -> usize {
        OUTBOX_CAP - self.len
    }
    pub fn iter(&self) -> impl Iterator<Item = &CallbackRequest> {
        self.items[..self.len].iter().flatten()
    }
    pub fn len(&self) -> usize {
        self.len
    }
    pub fn is_empty(&self) -> bool {
        self.len == 0
    }
}

/// An event from the host for one open input instance.
#[derive(Debug, PartialEq, Eq)]
pub enum InboundEvent<'a> {
    /// Short message: deliver as MIM_DATA(msg, ts).
    Short { target: Target, msg: u32, ts: u32 },
    /// Long message: copy into the client buffer `hdr` (capacity `cap`), deliver MIM_LONGDATA.
    Long { target: Target, hdr: usize, cap: u32, data: &'a [u8] },
    /// Buffer handed back on reset: set MHDR_DONE and deliver MIM_LONGDATA with no data.
    Returned { target: Target, hdr: usize },
}

#[derive(Clone, Copy)]
struct Slot {
    target: Target,
    /// Input only: set by MIDM_START, cleared by MIDM_STOP / MIDM_RESET.
    started: bool,
}

#[derive(Clone, Copy)]
struct InBuf {
    hdr: usize,
    cap: u32,
    handle: usize,
}

/// Driver state for the one fixed port. `T` is the host transport.
pub struct Driver<T: Transport> {
    transport: T,
    out: [Option<Slot>; MAX_OPENS],
    inp: [Option<Slot>; MAX_OPENS],
    in_bufs: [Option<InBuf>; IN_BUFS],
}

/// Converts a 1-based handle back to a slot index.
fn index_of(handle: usize) -> Option<usize> {
    if handle == 0 || handle > MAX_OPENS {
        None
    } else {
        Some(handle - 1)
    }
}

/// Number of bytes of a short MIDI message with this status byte, or None if the status is
/// not valid in a short message (running status, SysEx, undefined).
pub fn short_len(status: u8) -> Option<usize> {
    match status {
        0x80..=0xBF | 0xE0..=0xEF => Some(3),
        0xC0..=0xDF => Some(2),
        0xF1 | 0xF3 => Some(2),
        0xF2 => Some(3),
        0xF6 | 0xF8..=0xFF => Some(1),
        _ => None,
    }
}

/// Packs a MODM_DATA dwParam1 (low byte status, then data1, then data2) into wire bytes.
/// Returns (bytes, len) or None when the message is invalid.
pub fn pack_short(msg: u32) -> Option<([u8; 3], usize)> {
    let status = (msg & 0xFF) as u8;
    let len = short_len(status)?;
    let d1 = ((msg >> 8) & 0xFF) as u8;
    let d2 = ((msg >> 16) & 0xFF) as u8;
    if len >= 2 && d1 >= 0x80 {
        return None;
    }
    if len == 3 && d2 >= 0x80 {
        return None;
    }
    Some(([status, d1, d2], len))
}

/// Capabilities of the single output port. Name is "VEXT" (4 units, well under 31).
pub fn out_caps() -> MidiOutCapsW {
    MidiOutCapsW {
        w_mid: MM_UNMAPPED_ID,
        w_pid: 0,
        v_driver_version: 0x0000_0100,
        sz_pname: port_name(),
        w_technology: MOD_MIDIPORT_ID,
        w_voices: 0,
        w_notes: 0,
        w_channel_mask: 0xFFFF,
        dw_support: 0,
    }
}

/// Capabilities of the single input port.
pub fn in_caps() -> MidiInCapsW {
    MidiInCapsW {
        w_mid: MM_UNMAPPED_ID,
        w_pid: 0,
        v_driver_version: 0x0000_0100,
        sz_pname: port_name(),
        dw_support: 0,
    }
}

const MM_UNMAPPED_ID: u16 = 0xFFFF;
const MOD_MIDIPORT_ID: u16 = 1;

fn port_name() -> [u16; 32] {
    let mut name = [0u16; 32];
    for (dst, src) in name.iter_mut().zip("VEXT".encode_utf16()) {
        *dst = src;
    }
    name
}

/// Number of devices exposed in each direction (fixed port table, one entry).
pub const NUM_DEVS: u32 = 1;

/// DriverProc return values for the messages this driver handles itself. `None` means the
/// message is not handled here and the caller must pass it to DefDriverProc, as the DDK
/// sample drivers do.
// ASSUMPTION: return values taken from the DDK documentation as remembered: DRV_LOAD/FREE,
// ENABLE/DISABLE, DRV_CLOSE and DRV_OPEN return nonzero on success (1 here); DRV_QUERYCONFIGURE
// returns 0 because there is no configuration dialog; DRV_CONFIGURE, DRV_INSTALL and DRV_REMOVE
// return DRVCNF_CANCEL. Not verified against a live Microsoft Learn page.
pub fn driver_proc(msg: u32, _l1: isize, _l2: isize) -> Option<isize> {
    match msg {
        DRV_LOAD | DRV_FREE | DRV_ENABLE | DRV_DISABLE | DRV_CLOSE => Some(1),
        DRV_OPEN => Some(1),
        DRV_QUERYCONFIGURE => Some(0),
        DRV_CONFIGURE | DRV_INSTALL | DRV_REMOVE => Some(DRVCNF_CANCEL),
        _ => None,
    }
}

/// Callback message WinMM expects when a port opens or closes.
fn open_msg(input: bool) -> u32 {
    if input {
        MIM_OPEN
    } else {
        MOM_OPEN
    }
}

fn close_msg(input: bool) -> u32 {
    if input {
        MIM_CLOSE
    } else {
        MOM_CLOSE
    }
}

impl<T: Transport> Driver<T> {
    pub const fn new(transport: T) -> Self {
        Driver { transport, out: [None; MAX_OPENS], inp: [None; MAX_OPENS], in_bufs: [None; IN_BUFS] }
    }

    pub fn transport(&self) -> &T {
        &self.transport
    }

    pub fn transport_mut(&mut self) -> &mut T {
        &mut self.transport
    }

    fn alive(&mut self) -> bool {
        self.transport.host_alive()
    }

    /// True when at least one input instance is started (the worker keeps running while so).
    pub fn input_started(&self) -> bool {
        self.inp.iter().flatten().any(|s| s.started)
    }

    fn table(&self, input: bool) -> &[Option<Slot>; MAX_OPENS] {
        if input {
            &self.inp
        } else {
            &self.out
        }
    }

    fn table_mut(&mut self, input: bool) -> &mut [Option<Slot>; MAX_OPENS] {
        if input {
            &mut self.inp
        } else {
            &mut self.out
        }
    }

    /// Shared open path. `input` selects the direction. The open-notification callback
    /// (MOM_OPEN / MIM_OPEN) is queued only after the host accepted the open.
    fn open(&mut self, input: bool, dev: u32, args: OpenArgs, outbox: &mut Outbox) -> Result<usize, u32> {
        if dev != 0 {
            return Err(MMSYSERR_BADDEVICEID);
        }
        let dcb_flags = dcb_flags_for_callback(args.fdw_open).ok_or(MMSYSERR_INVALFLAG)?;
        if !self.alive() {
            // Fast fail: no host means no port, and nothing is allocated.
            return Err(MMSYSERR_NODRIVER);
        }
        let index = self.table(input).iter().position(|s| s.is_none()).ok_or(MMSYSERR_ALLOCATED)?;
        if outbox.room() == 0 {
            return Err(MMSYSERR_NOMEM);
        }
        let handle = index + 1;
        self.transport.open_direction(input, handle as u8).map_err(to_mm)?;
        let target = Target { callback: args.callback, dcb_flags, instance: args.instance, hdevice: args.h_midi };
        self.table_mut(input)[index] = Some(Slot { target, started: false });
        outbox.push(CallbackRequest { target, msg: open_msg(input), p1: 0, p2: 0 });
        Ok(handle)
    }

    /// Shared close path. The close-notification callback (MOM_CLOSE / MIM_CLOSE) is queued
    /// with the slot's own target, so it carries that instance's hMidi.
    fn close(&mut self, input: bool, handle: usize, outbox: &mut Outbox) -> u32 {
        let Some(index) = index_of(handle) else { return MMSYSERR_INVALHANDLE };
        let Some(slot) = self.table(input)[index] else { return MMSYSERR_INVALHANDLE };
        if outbox.room() == 0 {
            return MMSYSERR_NOMEM;
        }
        // Best effort by contract: the local slot is released even if the host is gone.
        self.transport.close_direction(input, handle as u8);
        self.table_mut(input)[index] = None;
        if input {
            for b in self.in_bufs.iter_mut() {
                if b.map(|x| x.handle == handle).unwrap_or(false) {
                    *b = None;
                }
            }
        }
        outbox.push(CallbackRequest { target: slot.target, msg: close_msg(input), p1: 0, p2: 0 });
        MMSYSERR_NOERROR
    }

    fn slot_target(&self, input: bool, handle: usize) -> Option<Target> {
        let index = index_of(handle)?;
        self.table(input)[index].map(|s| s.target)
    }

    // ---- output (modMessage) ----

    pub fn out_open(&mut self, dev: u32, args: OpenArgs, outbox: &mut Outbox) -> Result<usize, u32> {
        self.open(false, dev, args, outbox)
    }

    pub fn out_close(&mut self, handle: usize, outbox: &mut Outbox) -> u32 {
        self.close(false, handle, outbox)
    }

    pub fn out_data(&mut self, handle: usize, msg: u32) -> u32 {
        if self.slot_target(false, handle).is_none() {
            return MMSYSERR_INVALHANDLE;
        }
        let Some((bytes, len)) = pack_short(msg) else { return MMSYSERR_INVALPARAM };
        // Once the instance is open, a host outage is silent: the transport drops and counts the
        // message, and WinMM sees success (a disconnected cable never errors either).
        self.send_or_drop(kind::DATA, &bytes[..len]);
        MMSYSERR_NOERROR
    }

    /// Sends a write that must never be reported as failed to the client. The transport counts
    /// what it drops. `alive()` is called first so a restarted host is re-attached to this write.
    fn send_or_drop(&mut self, kind: u8, payload: &[u8]) {
        let _ = self.alive();
        let _ = self.transport.send_to_host(kind, payload);
    }

    /// MODM_LONGDATA. `data` is the recorded part of the client buffer (already bounds-checked
    /// by the caller). `flags` is the MIDIHDR dwFlags field; on success it gets MHDR_DONE and
    /// loses MHDR_INQUEUE, and a MOM_DONE request for `hdr` is queued to this instance.
    pub fn out_long(&mut self, handle: usize, data: &[u8], hdr: usize, flags: &mut u32, outbox: &mut Outbox) -> u32 {
        let Some(target) = self.slot_target(false, handle) else { return MMSYSERR_INVALHANDLE };
        if *flags & MHDR_PREPARED == 0 {
            return MIDIERR_UNPREPARED;
        }
        if data.len() > MAX_LONG as usize {
            return MMSYSERR_INVALPARAM;
        }
        if outbox.room() == 0 {
            return MMSYSERR_NOMEM;
        }
        // Silent on outage: the buffer is returned as done so the client's header is never stuck.
        self.send_or_drop(kind::LONGDATA, data);
        *flags = (*flags & !MHDR_INQUEUE) | MHDR_DONE;
        outbox.push(CallbackRequest { target, msg: MOM_DONE, p1: hdr, p2: 0 });
        MMSYSERR_NOERROR
    }

    /// MODM_PREPARE / MODM_UNPREPARE on the MIDIHDR flags.
    pub fn out_prepare(&mut self, prepare: bool, flags: &mut u32) -> u32 {
        if prepare {
            *flags |= MHDR_PREPARED;
            *flags &= !MHDR_DONE;
            MMSYSERR_NOERROR
        } else {
            if *flags & MHDR_PREPARED == 0 {
                return MIDIERR_UNPREPARED;
            }
            if *flags & MHDR_INQUEUE != 0 {
                return MIDIERR_STILLPLAYING;
            }
            *flags &= !MHDR_PREPARED;
            MMSYSERR_NOERROR
        }
    }

    pub fn out_reset(&mut self, handle: usize) -> u32 {
        if self.slot_target(false, handle).is_none() {
            return MMSYSERR_INVALHANDLE;
        }
        self.send_or_drop(kind::RESET, &[]);
        MMSYSERR_NOERROR
    }

    // ---- input (midMessage) ----

    pub fn in_open(&mut self, dev: u32, args: OpenArgs, outbox: &mut Outbox) -> Result<usize, u32> {
        self.open(true, dev, args, outbox)
    }

    pub fn in_close(&mut self, handle: usize, outbox: &mut Outbox) -> u32 {
        self.close(true, handle, outbox)
    }

    /// MIDM_ADDBUFFER: queue a buffer for this instance. `hdr`/`cap` are validated by the caller
    /// for pointer and size; here only the handle and queue space are checked.
    pub fn in_addbuffer(&mut self, handle: usize, hdr: usize, cap: u32) -> u32 {
        if self.slot_target(true, handle).is_none() {
            return MMSYSERR_INVALHANDLE;
        }
        if cap == 0 || cap > MAX_LONG {
            return MMSYSERR_INVALPARAM;
        }
        match self.in_bufs.iter_mut().find(|b| b.is_none()) {
            Some(slot) => {
                *slot = Some(InBuf { hdr, cap, handle });
                MMSYSERR_NOERROR
            }
            None => MMSYSERR_NOMEM,
        }
    }

    fn set_started(&mut self, handle: usize, started: bool) -> u32 {
        let Some(index) = index_of(handle) else { return MMSYSERR_INVALHANDLE };
        match self.inp[index].as_mut() {
            Some(slot) => {
                slot.started = started;
                MMSYSERR_NOERROR
            }
            None => MMSYSERR_INVALHANDLE,
        }
    }

    pub fn in_start(&mut self, handle: usize) -> u32 {
        if self.slot_target(true, handle).is_none() {
            return MMSYSERR_INVALHANDLE;
        }
        // An open input stays silent through an outage: it simply delivers nothing until the host
        // is back (the worker re-attaches on its own ticks).
        self.send_or_drop(kind::INPUT_START, &[]);
        self.set_started(handle, true)
    }

    pub fn in_stop(&mut self, handle: usize) -> u32 {
        if self.slot_target(true, handle).is_none() {
            return MMSYSERR_INVALHANDLE;
        }
        if self.alive() {
            let _ = self.transport.send_to_host(kind::INPUT_STOP, &[]);
        }
        self.set_started(handle, false)
    }

    /// MIDM_RESET: stop this instance, and hand each of its queued buffers back through `sink`.
    pub fn in_reset(&mut self, handle: usize, sink: &mut dyn FnMut(InboundEvent<'_>)) -> u32 {
        let Some(target) = self.slot_target(true, handle) else { return MMSYSERR_INVALHANDLE };
        self.set_started(handle, false);
        for i in 0..IN_BUFS {
            if let Some(b) = self.in_bufs[i] {
                if b.handle == handle {
                    self.in_bufs[i] = None;
                    sink(InboundEvent::Returned { target, hdr: b.hdr });
                }
            }
        }
        MMSYSERR_NOERROR
    }

    /// Pulls host messages while every started input instance can still receive a callback
    /// within `budget`. Each host message is delivered to every started instance, addressed to
    /// that instance's own target (and hMidi), and a long message uses that instance's own queued
    /// buffer. Never blocks. Returns the number of host messages consumed.
    pub fn poll_input(&mut self, mut budget: usize, sink: &mut dyn FnMut(InboundEvent<'_>)) -> usize {
        if !self.alive() {
            return 0;
        }
        // Snapshot the started instances: (handle, target). Fixed array, no heap.
        let mut started = [None::<(usize, Target)>; MAX_OPENS];
        let mut n = 0;
        for (i, s) in self.inp.iter().enumerate() {
            if let Some(s) = s {
                if s.started {
                    started[n] = Some((i + 1, s.target));
                    n += 1;
                }
            }
        }
        if n == 0 {
            return 0;
        }
        let mut consumed = 0;
        let mut buf = [0u8; MAX_IN_LONG];
        while budget >= n {
            let Some((k, len)) = self.transport.recv_from_host(&mut buf) else { break };
            for (handle, target) in started[..n].iter().flatten().copied() {
                match k {
                    kind::IN_DATA if len >= 3 => {
                        let ts = if len >= 7 { u32::from_le_bytes([buf[3], buf[4], buf[5], buf[6]]) } else { 0 };
                        let msg = buf[0] as u32 | ((buf[1] as u32) << 8) | ((buf[2] as u32) << 16);
                        sink(InboundEvent::Short { target, msg, ts });
                    }
                    kind::IN_LONGDATA => {
                        // Use this instance's first queued buffer; skip it when none is queued.
                        if let Some(b) = self.take_buffer(handle) {
                            sink(InboundEvent::Long { target, hdr: b.hdr, cap: b.cap, data: &buf[..len] });
                        }
                    }
                    _ => {}
                }
            }
            consumed += 1;
            budget -= n;
        }
        consumed
    }

    fn take_buffer(&mut self, handle: usize) -> Option<InBuf> {
        for slot in self.in_bufs.iter_mut() {
            if let Some(b) = *slot {
                if b.handle == handle {
                    *slot = None;
                    return Some(b);
                }
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::transport::MockTransport;

    const CB: usize = 0x1000;
    const INST: usize = 0x42;
    const FN: u32 = CALLBACK_FUNCTION;
    const H_OUT: usize = 0xA1;
    const H_IN: usize = 0xB2;

    fn alive() -> Driver<MockTransport> {
        Driver::new(MockTransport::alive())
    }

    fn args(h_midi: usize) -> OpenArgs {
        OpenArgs { callback: CB, instance: INST, h_midi, fdw_open: FN }
    }

    /// Opens an output instance and drops the MOM_OPEN request the open queued.
    fn open_out(d: &mut Driver<MockTransport>, h_midi: usize) -> usize {
        let mut ob = Outbox::new();
        let h = d.out_open(0, args(h_midi), &mut ob).expect("open");
        h
    }

    fn open_in(d: &mut Driver<MockTransport>, h_midi: usize) -> usize {
        let mut ob = Outbox::new();
        d.in_open(0, args(h_midi), &mut ob).expect("open")
    }

    #[derive(Debug, PartialEq)]
    enum Owned {
        Short(u32, u32, usize),
        Long(usize, u32, Vec<u8>, usize),
        Returned(usize, usize),
    }

    fn collect(e: InboundEvent<'_>, out: &mut Vec<Owned>) {
        out.push(match e {
            InboundEvent::Short { msg, ts, target } => Owned::Short(msg, ts, target.hdevice),
            InboundEvent::Long { hdr, cap, data, target } => Owned::Long(hdr, cap, data.to_vec(), target.hdevice),
            InboundEvent::Returned { hdr, target } => Owned::Returned(hdr, target.hdevice),
        });
    }

    #[test]
    fn device_count_and_caps_name() {
        assert_eq!(NUM_DEVS, 1);
        let caps = out_caps();
        let name = caps.sz_pname;
        let units: Vec<u16> = name.iter().copied().take_while(|&u| u != 0).collect();
        assert_eq!(String::from_utf16(&units).unwrap(), "VEXT");
        assert!(units.len() <= 31);
        assert_eq!(caps.w_technology, MOD_MIDIPORT_ID);
        assert_eq!(in_caps().sz_pname, name);
    }

    #[test]
    fn short_message_lengths() {
        assert_eq!(short_len(0x90), Some(3));
        assert_eq!(short_len(0xC3), Some(2));
        assert_eq!(short_len(0xF2), Some(3));
        assert_eq!(short_len(0xF8), Some(1));
        assert_eq!(short_len(0x40), None);
        assert_eq!(short_len(0xF0), None);
        assert_eq!(short_len(0xF4), None);
    }

    #[test]
    fn short_message_packing() {
        // dwParam1 layout: low byte status, then data1, then data2.
        assert_eq!(pack_short(0x007F_3C90), Some(([0x90, 0x3C, 0x7F], 3)));
        assert_eq!(pack_short(0x0000_05C0), Some(([0xC0, 0x05, 0x00], 2)));
        assert_eq!(pack_short(0x0000_0040), None); // running status not allowed
        assert_eq!(pack_short(0x0080_3C90), None); // data2 has high bit set
    }

    #[test]
    fn open_fails_fast_without_host_and_allocates_nothing() {
        let mut d = Driver::new(MockTransport::dead());
        let mut ob = Outbox::new();
        assert_eq!(d.out_open(0, args(H_OUT), &mut ob), Err(MMSYSERR_NODRIVER));
        assert!(d.transport().sent.is_empty());
        assert!(ob.is_empty());
        d.transport_mut().alive = true;
        assert_eq!(d.out_open(0, args(H_OUT), &mut ob), Ok(1));
    }

    #[test]
    fn open_validates_device_and_callback_flags() {
        let mut d = alive();
        let mut ob = Outbox::new();
        assert_eq!(d.out_open(1, args(H_OUT), &mut ob), Err(MMSYSERR_BADDEVICEID));
        let bad = OpenArgs { fdw_open: 0x0006_0000, ..args(H_OUT) };
        assert_eq!(d.out_open(0, bad, &mut ob), Err(MMSYSERR_INVALFLAG));
        assert!(d.transport().sent.is_empty());
    }

    #[test]
    fn open_sends_open_and_caps_at_eight() {
        let mut d = alive();
        let mut ob = Outbox::new();
        for expect in 1..=MAX_OPENS {
            let mut ob2 = Outbox::new();
            assert_eq!(d.out_open(0, args(H_OUT), &mut ob2), Ok(expect));
        }
        assert_eq!(d.out_open(0, args(H_OUT), &mut ob), Err(MMSYSERR_ALLOCATED));
        assert_eq!(d.transport().sent[0], (kind::OPEN, vec![0, 1]));
    }

    #[test]
    fn open_queues_mom_open_with_the_instance_hmidi() {
        let mut d = alive();
        let mut ob = Outbox::new();
        d.out_open(0, args(H_OUT), &mut ob).unwrap();
        let reqs: Vec<CallbackRequest> = ob.iter().copied().collect();
        assert_eq!(reqs.len(), 1);
        assert_eq!(reqs[0].msg, MOM_OPEN);
        assert_eq!(reqs[0].target, Target { callback: CB, dcb_flags: DCB_FUNCTION, instance: INST, hdevice: H_OUT });
    }

    #[test]
    fn input_open_queues_mim_open_with_its_own_hmidi() {
        let mut d = alive();
        let mut ob = Outbox::new();
        d.in_open(0, args(H_IN), &mut ob).unwrap();
        let reqs: Vec<CallbackRequest> = ob.iter().copied().collect();
        assert_eq!(reqs.len(), 1);
        assert_eq!(reqs[0].msg, MIM_OPEN);
        assert_eq!(reqs[0].target.hdevice, H_IN);
    }

    #[test]
    fn open_without_outbox_room_is_refused_before_sending() {
        let mut d = alive();
        let mut ob = Outbox::new();
        let filler = CallbackRequest { target: Target { callback: 0, dcb_flags: 0, instance: 0, hdevice: 0 }, msg: 0, p1: 0, p2: 0 };
        for _ in 0..OUTBOX_CAP {
            assert!(ob.push(filler));
        }
        assert_eq!(d.out_open(0, args(H_OUT), &mut ob), Err(MMSYSERR_NOMEM));
        assert!(d.transport().sent.is_empty());
    }

    #[test]
    fn close_releases_slot_queues_mom_close_and_rejects_bad_handles() {
        let mut d = alive();
        let mut ob = Outbox::new();
        assert_eq!(d.out_close(0, &mut ob), MMSYSERR_INVALHANDLE);
        assert_eq!(d.out_close(1, &mut ob), MMSYSERR_INVALHANDLE);
        let h = open_out(&mut d, H_OUT);
        let mut ob = Outbox::new();
        assert_eq!(d.out_close(h, &mut ob), MMSYSERR_NOERROR);
        let reqs: Vec<CallbackRequest> = ob.iter().copied().collect();
        assert_eq!(reqs.len(), 1);
        assert_eq!(reqs[0].msg, MOM_CLOSE);
        assert_eq!(reqs[0].target.hdevice, H_OUT);
        assert_eq!(d.out_close(h, &mut ob), MMSYSERR_INVALHANDLE);
        assert_eq!(d.transport().sent.last().unwrap(), &(kind::CLOSE, vec![0, 1]));
        let mut ob = Outbox::new();
        assert_eq!(d.out_open(0, args(H_OUT), &mut ob), Ok(1));
    }

    #[test]
    fn input_close_queues_mim_close() {
        let mut d = alive();
        let h = open_in(&mut d, H_IN);
        let mut ob = Outbox::new();
        assert_eq!(d.in_close(h, &mut ob), MMSYSERR_NOERROR);
        let reqs: Vec<CallbackRequest> = ob.iter().copied().collect();
        assert_eq!(reqs[0].msg, MIM_CLOSE);
        assert_eq!(reqs[0].target.hdevice, H_IN);
    }

    #[test]
    fn data_is_packed_and_sent() {
        let mut d = alive();
        let h = open_out(&mut d, H_OUT);
        assert_eq!(d.out_data(h, 0x007F_3C90), MMSYSERR_NOERROR);
        assert_eq!(d.out_data(h, 0x0000_05C0), MMSYSERR_NOERROR);
        assert_eq!(d.transport().sent[1], (kind::DATA, vec![0x90, 0x3C, 0x7F]));
        assert_eq!(d.transport().sent[2], (kind::DATA, vec![0xC0, 0x05]));
        assert_eq!(d.out_data(h + 1, 0x90), MMSYSERR_INVALHANDLE);
        assert_eq!(d.out_data(h, 0x40), MMSYSERR_INVALPARAM);
    }

    #[test]
    fn outage_on_an_open_output_is_silent_and_counted() {
        let mut d = alive();
        let h = open_out(&mut d, H_OUT);
        // A failing send is a drop, not an error to the client.
        d.transport_mut().fail_send = true;
        assert_eq!(d.out_data(h, 0x90), MMSYSERR_NOERROR);
        d.transport_mut().fail_send = false;
        // Host gone: short and long writes both succeed; long data still completes.
        d.transport_mut().alive = false;
        assert_eq!(d.out_data(h, 0x007F_3C90), MMSYSERR_NOERROR);
        let mut flags = MHDR_PREPARED | MHDR_INQUEUE;
        let mut ob = Outbox::new();
        assert_eq!(d.out_long(h, &[0xF0, 0xF7], 0xBEEF, &mut flags, &mut ob), MMSYSERR_NOERROR);
        assert_eq!(flags & MHDR_DONE, MHDR_DONE);
        assert_eq!(flags & MHDR_INQUEUE, 0);
        let reqs: Vec<CallbackRequest> = ob.iter().copied().collect();
        assert_eq!((reqs.len(), reqs[0].msg, reqs[0].p1), (1, MOM_DONE, 0xBEEF));
        assert_eq!(d.out_reset(h), MMSYSERR_NOERROR);
        // Nothing reached the transport while down, and every drop was counted.
        assert_eq!(d.transport().dropped, 4);
        assert_eq!(d.transport().sent.len(), 1); // only the OPEN was delivered
    }

    #[test]
    fn outage_on_an_open_input_delivers_nothing_and_start_still_succeeds() {
        let mut d = alive();
        let h = d.in_open(0, args(H_IN), &mut Outbox::new()).unwrap();
        d.transport_mut().alive = false;
        assert_eq!(d.in_start(h), MMSYSERR_NOERROR);
        assert_eq!(d.poll_input(8, &mut |_| panic!("no input while the host is down")), 0);
        assert_eq!(d.in_stop(h), MMSYSERR_NOERROR);
    }

    #[test]
    fn long_data_copies_then_signals_done_with_the_instance_hmidi() {
        let mut d = alive();
        let h = open_out(&mut d, H_OUT);
        let mut flags = MHDR_PREPARED | MHDR_INQUEUE;
        let mut outbox = Outbox::new();
        let sysex = [0xF0u8, 0x7D, 0x01, 0xF7];
        assert_eq!(d.out_long(h, &sysex, 0xABC0, &mut flags, &mut outbox), MMSYSERR_NOERROR);
        assert_eq!(d.transport().sent.last().unwrap(), &(kind::LONGDATA, sysex.to_vec()));
        assert_eq!(flags & MHDR_DONE, MHDR_DONE);
        assert_eq!(flags & MHDR_INQUEUE, 0);
        let reqs: Vec<&CallbackRequest> = outbox.iter().collect();
        assert_eq!(reqs.len(), 1);
        assert_eq!(reqs[0].msg, MOM_DONE);
        assert_eq!(reqs[0].p1, 0xABC0);
        assert_eq!(reqs[0].target, Target { callback: CB, dcb_flags: DCB_FUNCTION, instance: INST, hdevice: H_OUT });
    }

    #[test]
    fn long_data_requires_prepare_and_bounds() {
        let mut d = alive();
        let h = open_out(&mut d, H_OUT);
        let mut outbox = Outbox::new();
        let mut flags = 0;
        assert_eq!(d.out_long(h, &[0xF0, 0xF7], 1, &mut flags, &mut outbox), MIDIERR_UNPREPARED);
        flags = MHDR_PREPARED;
        let big = vec![0u8; MAX_LONG as usize + 1];
        assert_eq!(d.out_long(h, &big, 1, &mut flags, &mut outbox), MMSYSERR_INVALPARAM);
        assert!(outbox.is_empty());
    }

    #[test]
    fn long_data_with_full_outbox_is_refused_before_sending() {
        let mut d = alive();
        let h = open_out(&mut d, H_OUT);
        let mut outbox = Outbox::new();
        let filler = CallbackRequest { target: Target { callback: 0, dcb_flags: 0, instance: 0, hdevice: 0 }, msg: 0, p1: 0, p2: 0 };
        for _ in 0..OUTBOX_CAP {
            assert!(outbox.push(filler));
        }
        let mut flags = MHDR_PREPARED;
        assert_eq!(d.out_long(h, &[0xF7], 1, &mut flags, &mut outbox), MMSYSERR_NOMEM);
        assert_eq!(d.transport().sent.len(), 1); // only the OPEN
    }

    #[test]
    fn prepare_and_unprepare_flag_rules() {
        let mut d = alive();
        let mut f = 0u32;
        assert_eq!(d.out_prepare(false, &mut f), MIDIERR_UNPREPARED);
        assert_eq!(d.out_prepare(true, &mut f), MMSYSERR_NOERROR);
        assert_eq!(f & MHDR_PREPARED, MHDR_PREPARED);
        f |= MHDR_INQUEUE;
        assert_eq!(d.out_prepare(false, &mut f), MIDIERR_STILLPLAYING);
        f &= !MHDR_INQUEUE;
        assert_eq!(d.out_prepare(false, &mut f), MMSYSERR_NOERROR);
        assert_eq!(f & MHDR_PREPARED, 0);
    }

    #[test]
    fn reset_sends_reset() {
        let mut d = alive();
        let h = open_out(&mut d, H_OUT);
        assert_eq!(d.out_reset(h), MMSYSERR_NOERROR);
        assert_eq!(d.transport().sent.last().unwrap(), &(kind::RESET, vec![]));
        assert_eq!(d.out_reset(9), MMSYSERR_INVALHANDLE);
    }

    #[test]
    fn input_delivers_short_and_long_messages_with_hmidi() {
        let mut d = alive();
        let h = open_in(&mut d, H_IN);
        assert_eq!(d.in_addbuffer(h, 0x5000, 256), MMSYSERR_NOERROR);
        assert_eq!(d.in_start(h), MMSYSERR_NOERROR);
        {
            let t = d.transport_mut();
            t.inbox.push_back((kind::IN_DATA, vec![0x90, 0x40, 0x7F, 4, 3, 2, 1]));
            t.inbox.push_back((kind::IN_LONGDATA, vec![0xF0, 0x01, 0xF7]));
            t.inbox.push_back((kind::IN_LONGDATA, vec![0xF0, 0x02, 0xF7])); // no buffer left: skipped
        }
        let mut got = Vec::new();
        let n = d.poll_input(8, &mut |e| collect(e, &mut got));
        assert_eq!(n, 3);
        assert_eq!(
            got,
            vec![Owned::Short(0x007F_4090, 0x0102_0304, H_IN), Owned::Long(0x5000, 256, vec![0xF0, 0x01, 0xF7], H_IN)]
        );
    }

    #[test]
    fn input_poll_respects_budget_and_started_state() {
        let mut d = alive();
        let h = open_in(&mut d, H_IN);
        d.transport_mut().inbox.push_back((kind::IN_DATA, vec![0x90, 0x40, 0x7F]));
        let mut got = Vec::new();
        assert_eq!(d.poll_input(8, &mut |e| collect(e, &mut got)), 0); // not started
        assert_eq!(d.in_start(h), MMSYSERR_NOERROR);
        assert_eq!(d.poll_input(0, &mut |e| collect(e, &mut got)), 0); // no budget: nothing taken
        assert!(got.is_empty());
        assert_eq!(d.poll_input(1, &mut |e| collect(e, &mut got)), 1);
        assert_eq!(got.len(), 1);
    }

    #[test]
    fn input_reset_returns_queued_buffers_with_hmidi() {
        let mut d = alive();
        let h = open_in(&mut d, H_IN);
        assert_eq!(d.in_addbuffer(h, 0x7000, 64), MMSYSERR_NOERROR);
        assert_eq!(d.in_addbuffer(h, 0x7100, 64), MMSYSERR_NOERROR);
        assert_eq!(d.in_addbuffer(h, 0x7200, 0), MMSYSERR_INVALPARAM);
        let mut got = Vec::new();
        assert_eq!(d.in_reset(h, &mut |e| collect(e, &mut got)), MMSYSERR_NOERROR);
        assert_eq!(got, vec![Owned::Returned(0x7000, H_IN), Owned::Returned(0x7100, H_IN)]);
        assert_eq!(d.in_addbuffer(h + 5, 1, 1), MMSYSERR_INVALHANDLE);
    }

    #[test]
    fn two_output_instances_never_mix_hmidi() {
        let mut d = alive();
        let a = open_out(&mut d, 0x111);
        let b = open_out(&mut d, 0x222);
        assert_ne!(a, b);
        let mut ob = Outbox::new();
        let mut fa = MHDR_PREPARED;
        assert_eq!(d.out_long(a, &[0xF7], 0x9000, &mut fa, &mut ob), MMSYSERR_NOERROR);
        let mut fb = MHDR_PREPARED;
        assert_eq!(d.out_long(b, &[0xF7], 0xA000, &mut fb, &mut ob), MMSYSERR_NOERROR);
        let reqs: Vec<CallbackRequest> = ob.iter().copied().collect();
        assert_eq!(reqs.len(), 2);
        assert_eq!((reqs[0].p1, reqs[0].target.hdevice), (0x9000, 0x111));
        assert_eq!((reqs[1].p1, reqs[1].target.hdevice), (0xA000, 0x222));
        // Closing one must not disturb the other's handle.
        let mut ob = Outbox::new();
        assert_eq!(d.out_close(a, &mut ob), MMSYSERR_NOERROR);
        assert_eq!(ob.iter().next().unwrap().target.hdevice, 0x111);
        let mut ob = Outbox::new();
        assert_eq!(d.out_reset(b), MMSYSERR_NOERROR);
        let mut fb2 = MHDR_PREPARED;
        assert_eq!(d.out_long(b, &[0xF7], 0xA100, &mut fb2, &mut ob), MMSYSERR_NOERROR);
        assert_eq!(ob.iter().next().unwrap().target.hdevice, 0x222);
    }

    #[test]
    fn two_input_instances_each_get_their_own_hmidi_and_buffers() {
        let mut d = alive();
        let a = open_in(&mut d, 0x333);
        let b = open_in(&mut d, 0x444);
        assert_eq!(d.in_addbuffer(a, 0x6000, 64), MMSYSERR_NOERROR);
        assert_eq!(d.in_addbuffer(b, 0x6100, 64), MMSYSERR_NOERROR);
        assert_eq!(d.in_start(a), MMSYSERR_NOERROR);
        assert_eq!(d.in_start(b), MMSYSERR_NOERROR);
        {
            let t = d.transport_mut();
            t.inbox.push_back((kind::IN_DATA, vec![0x90, 0x40, 0x7F]));
            t.inbox.push_back((kind::IN_LONGDATA, vec![0xF0, 0xF7]));
        }
        let mut got = Vec::new();
        // Budget 4 covers two messages for two started instances.
        assert_eq!(d.poll_input(4, &mut |e| collect(e, &mut got)), 2);
        assert_eq!(
            got,
            vec![
                Owned::Short(0x007F_4090, 0, 0x333),
                Owned::Short(0x007F_4090, 0, 0x444),
                Owned::Long(0x6000, 64, vec![0xF0, 0xF7], 0x333),
                Owned::Long(0x6100, 64, vec![0xF0, 0xF7], 0x444),
            ]
        );
        // Stopping one instance stops only its deliveries.
        assert_eq!(d.in_stop(a), MMSYSERR_NOERROR);
        let mut got2 = Vec::new();
        d.transport_mut().inbox.push_back((kind::IN_DATA, vec![0x80, 0x01, 0x02]));
        assert_eq!(d.poll_input(2, &mut |e| collect(e, &mut got2)), 1);
        assert_eq!(got2, vec![Owned::Short(0x0002_0180, 0, 0x444)]);
    }

    #[test]
    fn driver_proc_handled_messages_and_unhandled_fall_through() {
        assert_eq!(driver_proc(DRV_LOAD, 0, 0), Some(1));
        assert_eq!(driver_proc(DRV_ENABLE, 0, 0), Some(1));
        assert_eq!(driver_proc(DRV_OPEN, 0, 0), Some(1));
        assert_eq!(driver_proc(DRV_CLOSE, 0, 0), Some(1));
        assert_eq!(driver_proc(DRV_DISABLE, 0, 0), Some(1));
        assert_eq!(driver_proc(DRV_FREE, 0, 0), Some(1));
        assert_eq!(driver_proc(DRV_QUERYCONFIGURE, 0, 0), Some(0));
        assert_eq!(driver_proc(DRV_CONFIGURE, 0, 0), Some(DRVCNF_CANCEL));
        // Not handled here: the exports layer must pass these to DefDriverProc.
        assert_eq!(driver_proc(DRV_USER + 7, 0, 0), None);
        assert_eq!(driver_proc(DRV_EXITSESSION, 0, 0), None);
    }
}
