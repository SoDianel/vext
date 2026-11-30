//! The real transport: this process's attachment to the host's shared section.
//!
//! * Lazy: nothing is mapped until the first instance opens. Dropping the last instance releases
//!   the claim and unmaps. DllMain and DRV_LOAD never touch the section.
//! * One claim per process, shared by every instance. The slot's INPUT_OPEN / OUTPUT_OPEN flags
//!   follow the per-direction instance counts.
//! * Host restart: `host_alive` notices a stale claim (epoch change, host mutex gone, heartbeat
//!   stopped) and drops it; the next operation re-attaches and re-claims, re-applying the flags.
//! * Writes never block. A full ring, or no host, drops the message and counts it.
//!
//! Everything here runs under the driver lock (see exports.rs), so no internal locking is needed.

use vextmidi_proto::{ClientError, PushError, FLAG_INPUT_OPEN, FLAG_OUTPUT_OPEN, KIND_CONTROL, KIND_SHORT, KIND_SYSEX, MAX_MESSAGE};

use crate::shm::{Attachment, ClaimError, Mapped};
use crate::transport::{kind, Transport, TransportError};

/// Slot flags for the given instance counts.
pub fn flags_for(input_instances: u32, output_instances: u32) -> u32 {
    let mut f = 0;
    if input_instances > 0 {
        f |= FLAG_INPUT_OPEN;
    }
    if output_instances > 0 {
        f |= FLAG_OUTPUT_OPEN;
    }
    f
}

/// Converts a host short-message record (1 to 3 payload bytes, already in `buf[..len]`) into the
/// dispatcher's IN_DATA payload `[status, d1, d2, ts_ms_le: u32]` in place. Missing data bytes are
/// zero and the timestamp is zero (the host does not send one). Returns the new length (7).
pub fn short_to_in_data(buf: &mut [u8], len: usize) -> Option<usize> {
    if !(1..=3).contains(&len) || buf.len() < 7 {
        return None;
    }
    let mut m = [0u8; 3];
    m[..len].copy_from_slice(&buf[..len]);
    buf[..3].copy_from_slice(&m);
    buf[3..7].copy_from_slice(&[0, 0, 0, 0]);
    Some(7)
}

pub struct RealTransport {
    att: Option<Attachment>,
    input_instances: u32,
    output_instances: u32,
    /// Bumped on every successful attach; the worker uses it to reopen its h2d event.
    attach_seq: u32,
    dropped: u64,
}

impl RealTransport {
    pub const fn new() -> Self {
        RealTransport { att: None, input_instances: 0, output_instances: 0, attach_seq: 0, dropped: 0 }
    }

    /// Messages dropped because the host was down or a ring was full.
    pub fn dropped(&self) -> u64 {
        self.dropped
    }

    /// True while this process holds a claim.
    pub fn attached(&self) -> bool {
        self.att.is_some()
    }

    /// (attach sequence, slot index) of the current claim, for the input worker.
    pub fn worker_view(&self) -> Option<(u32, usize)> {
        self.att.as_ref().map(|a| (self.attach_seq, a.id.index))
    }

    fn instances(&self) -> u32 {
        self.input_instances + self.output_instances
    }

    /// Writes the current flags to the claim. False if the claim turned out to be stale.
    fn apply_flags(&mut self) -> bool {
        let flags = flags_for(self.input_instances, self.output_instances);
        match self.att.as_ref() {
            Some(a) => a.set_flags(flags),
            None => true,
        }
    }

    /// Ensures a live claim, attaching (and claiming a slot) if needed.
    fn attach(&mut self) -> Result<(), TransportError> {
        if let Some(a) = self.att.as_mut() {
            if a.valid() {
                return Ok(());
            }
        }
        self.att = None; // Stale: releases and unmaps through Drop.
        let mapped: Mapped = Mapped::open().map_err(|_| TransportError::HostGone)?;
        let att = Attachment::claim(mapped).map_err(|e| match e {
            ClaimError::Full => TransportError::Full,
            ClaimError::Refused => TransportError::HostGone,
        })?;
        self.att = Some(att);
        self.attach_seq = self.attach_seq.wrapping_add(1);
        if !self.apply_flags() {
            self.att = None;
            return Err(TransportError::HostGone);
        }
        Ok(())
    }

    fn push(&mut self, kind: u16, payload: &[u8]) -> Result<(), TransportError> {
        if payload.len() > MAX_MESSAGE {
            return Err(TransportError::TooLarge);
        }
        let Some(a) = self.att.as_mut() else {
            self.dropped += 1;
            return Err(TransportError::HostGone);
        };
        match a.push(kind, payload) {
            Ok(()) => Ok(()),
            Err(ClientError::Push(PushError::Full)) => {
                // Never block a client: the message is dropped and counted, WinMM sees success.
                self.dropped += 1;
                Ok(())
            }
            Err(ClientError::Push(PushError::TooBig)) => Err(TransportError::TooLarge),
            Err(ClientError::Slot(_)) => {
                self.att = None;
                self.dropped += 1;
                Err(TransportError::HostGone)
            }
            Err(ClientError::Push(PushError::Corrupt)) | Err(ClientError::Pop(_)) => {
                self.att = None;
                self.dropped += 1;
                Err(TransportError::Failed)
            }
        }
    }
}

impl Transport for RealTransport {
    fn host_alive(&mut self) -> bool {
        if let Some(a) = self.att.as_mut() {
            if a.valid() {
                return true;
            }
            self.att = None;
        }
        if self.instances() > 0 {
            return self.attach().is_ok();
        }
        // Nothing open: only report whether a host is there. No claim is taken.
        Mapped::open().is_ok()
    }

    fn send_to_host(&mut self, kind_id: u8, payload: &[u8]) -> Result<(), TransportError> {
        match kind_id {
            kind::DATA => self.push(KIND_SHORT, payload),
            kind::LONGDATA => self.push(KIND_SYSEX, payload),
            // ASSUMPTION: the host accepts a control record with no payload as a reset request.
            kind::RESET => self.push(KIND_CONTROL, &[]),
            // The worker follows each slot's started state in the dispatcher; nothing to send.
            kind::INPUT_START | kind::INPUT_STOP => Ok(()),
            _ => Err(TransportError::Failed),
        }
    }

    fn recv_from_host(&mut self, buf: &mut [u8]) -> Option<(u8, usize)> {
        loop {
            let rec = {
                let a = self.att.as_ref()?;
                a.pop(buf)
            };
            match rec {
                Ok(None) => return None,
                Ok(Some(r)) => {
                    if r.kind == KIND_SHORT {
                        if let Some(n) = short_to_in_data(buf, r.len) {
                            return Some((kind::IN_DATA, n));
                        }
                    } else if r.kind == KIND_SYSEX {
                        return Some((kind::IN_LONGDATA, r.len));
                    }
                    // Control or malformed-but-well-framed record: skip it and keep reading.
                }
                Err(_) => {
                    // Corrupt record: fail closed. The next operation re-attaches.
                    self.att = None;
                    return None;
                }
            }
        }
    }

    fn open_direction(&mut self, input: bool, _handle: u8) -> Result<(), TransportError> {
        self.attach()?;
        if input {
            self.input_instances += 1;
        } else {
            self.output_instances += 1;
        }
        // A failure here leaves the counts correct; the next operation re-attaches and re-applies.
        self.apply_flags();
        Ok(())
    }

    fn close_direction(&mut self, input: bool, _handle: u8) {
        if input {
            self.input_instances = self.input_instances.saturating_sub(1);
        } else {
            self.output_instances = self.output_instances.saturating_sub(1);
        }
        if self.instances() == 0 {
            // Last instance: release the claim and unmap.
            self.att = None;
        } else {
            self.apply_flags();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flags_follow_the_instance_counts() {
        assert_eq!(flags_for(0, 0), 0);
        assert_eq!(flags_for(1, 0), FLAG_INPUT_OPEN);
        assert_eq!(flags_for(0, 3), FLAG_OUTPUT_OPEN);
        assert_eq!(flags_for(2, 1), FLAG_INPUT_OPEN | FLAG_OUTPUT_OPEN);
    }

    #[test]
    fn short_record_becomes_in_data_with_zero_timestamp() {
        let mut buf = [0u8; 16];
        buf[..2].copy_from_slice(&[0xC0, 0x05]);
        assert_eq!(short_to_in_data(&mut buf, 2), Some(7));
        assert_eq!(&buf[..7], &[0xC0, 0x05, 0x00, 0, 0, 0, 0]);
        let mut buf = [0u8; 16];
        buf[0] = 0xF8;
        assert_eq!(short_to_in_data(&mut buf, 1), Some(7));
        assert_eq!(&buf[..3], &[0xF8, 0, 0]);
        assert_eq!(short_to_in_data(&mut [0u8; 16], 0), None);
        assert_eq!(short_to_in_data(&mut [0u8; 16], 4), None);
    }

    #[test]
    fn without_a_host_writes_are_dropped_and_counted() {
        let mut t = RealTransport::new();
        assert!(!t.attached());
        assert_eq!(t.send_to_host(kind::DATA, &[0x90, 0x3C, 0x7F]), Err(TransportError::HostGone));
        assert_eq!(t.dropped(), 1);
        assert_eq!(t.recv_from_host(&mut [0u8; 16]), None);
    }

    #[test]
    fn host_alive_is_false_when_no_host_runs() {
        let _g = crate::shm::HOST_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let mut t = RealTransport::new();
        assert!(!t.host_alive());
        assert_eq!(t.open_direction(false, 1), Err(TransportError::HostGone));
    }

    #[test]
    fn ring_full_drops_are_counted_and_writes_still_succeed() {
        let _g = crate::shm::HOST_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let host = vextmidi_host::Host::start().expect("host");
        let mut t = RealTransport::new();
        t.open_direction(false, 1).expect("open");
        // The host never drains this slot's d2h ring. Its capacity (131072 bytes) holds two
        // 60000-byte SysEx records; the other six writes find it full.
        let mut sysex = vec![0xF0u8; 60000];
        sysex[59999] = 0xF7;
        for _ in 0..8 {
            assert_eq!(t.send_to_host(kind::LONGDATA, &sysex), Ok(()), "a full ring is not an error");
        }
        assert_eq!(t.dropped(), 6, "each write that found the ring full is counted");
        t.close_direction(false, 1);
        host.stop();
    }
}
