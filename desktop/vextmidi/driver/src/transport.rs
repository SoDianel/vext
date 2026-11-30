//! The seam between the WinMM driver logic and the host. Synchronous and deliberately small.
//! `RealTransport` (in `real.rs`) implements it over the shared section; `MockTransport` is for
//! the unit tests.

/// Message kinds of the driver-side transport. OPEN/CLOSE are the default `open_direction` /
/// `close_direction` encoding (used by the mock); the real transport maps them to slot flags.
pub mod kind {
    /// Port opened. Payload: `[dir: u8, handle: u8]`, dir 0 = output, 1 = input.
    pub const OPEN: u8 = 1;
    /// Port closed. Payload: `[dir: u8, handle: u8]`.
    pub const CLOSE: u8 = 2;
    /// Short MIDI message, 1 to 3 bytes.
    pub const DATA: u8 = 3;
    /// Long MIDI message (SysEx or raw bytes) copied from a client MIDIHDR.
    pub const LONGDATA: u8 = 4;
    /// Output reset.
    pub const RESET: u8 = 5;
    /// Input started / stopped by the client.
    pub const INPUT_START: u8 = 6;
    pub const INPUT_STOP: u8 = 7;
    /// Host to driver (as seen by the dispatcher): a short MIDI message for input.
    /// Payload: `[status, d1, d2, ts_ms_le: u32]`.
    pub const IN_DATA: u8 = 0x80;
    /// Host to driver: a long MIDI message for input. Payload: raw bytes.
    pub const IN_LONGDATA: u8 = 0x81;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TransportError {
    /// The host is not running or the channel is gone.
    HostGone,
    /// No free slot: every slot of the section is claimed.
    Full,
    /// The payload does not fit the channel.
    TooLarge,
    /// Any other failure reported by the channel.
    Failed,
}

/// Synchronous transport to the VEXT host.
///
/// Contract:
/// * `host_alive()` returns quickly. It may (re)attach to a restarted host, which is why it
///   takes `&mut self`.
/// * `open_direction` / `close_direction` are called once per instance; the transport decides
///   what the first and last instance mean (for the real transport: claim, flags, release).
/// * `send_to_host` never blocks. A full ring drops the message and counts it, returning `Ok`.
/// * `recv_from_host` never blocks: it returns `None` when nothing is pending.
pub trait Transport {
    fn host_alive(&mut self) -> bool;
    fn send_to_host(&mut self, kind: u8, payload: &[u8]) -> Result<(), TransportError>;
    fn recv_from_host(&mut self, buf: &mut [u8]) -> Option<(u8, usize)>;

    /// An instance of the given direction was opened with port handle `handle`.
    fn open_direction(&mut self, input: bool, handle: u8) -> Result<(), TransportError> {
        let dir = if input { 1 } else { 0 };
        self.send_to_host(kind::OPEN, &[dir, handle])
    }

    /// An instance of the given direction was closed.
    fn close_direction(&mut self, input: bool, handle: u8) {
        let dir = if input { 1 } else { 0 };
        let _ = self.send_to_host(kind::CLOSE, &[dir, handle]);
    }
}

/// In-memory transport for unit tests. Records everything sent and replays queued input.
#[cfg(test)]
pub struct MockTransport {
    pub alive: bool,
    pub fail_send: bool,
    /// When set, `open_direction` reports that no slot is free.
    pub full: bool,
    pub sent: Vec<(u8, Vec<u8>)>,
    pub inbox: std::collections::VecDeque<(u8, Vec<u8>)>,
    /// Writes the mock could not deliver (host gone or send failing). Mirrors the real counter.
    pub dropped: u64,
}

#[cfg(test)]
impl MockTransport {
    pub fn alive() -> Self {
        MockTransport { alive: true, fail_send: false, full: false, sent: Vec::new(), inbox: Default::default(), dropped: 0 }
    }
    pub fn dead() -> Self {
        MockTransport { alive: false, ..Self::alive() }
    }
}

#[cfg(test)]
impl Transport for MockTransport {
    fn host_alive(&mut self) -> bool {
        self.alive
    }
    fn send_to_host(&mut self, kind: u8, payload: &[u8]) -> Result<(), TransportError> {
        if !self.alive {
            self.dropped += 1;
            return Err(TransportError::HostGone);
        }
        if self.fail_send {
            self.dropped += 1;
            return Err(TransportError::Failed);
        }
        self.sent.push((kind, payload.to_vec()));
        Ok(())
    }
    fn recv_from_host(&mut self, buf: &mut [u8]) -> Option<(u8, usize)> {
        let (kind, data) = self.inbox.pop_front()?;
        if data.len() > buf.len() {
            // Oversized host message: drop it rather than truncate silently.
            return None;
        }
        buf[..data.len()].copy_from_slice(&data);
        Some((kind, data.len()))
    }
    fn open_direction(&mut self, input: bool, handle: u8) -> Result<(), TransportError> {
        if self.full {
            return Err(TransportError::Full);
        }
        let dir = if input { 1 } else { 0 };
        self.send_to_host(kind::OPEN, &[dir, handle])
    }
}
