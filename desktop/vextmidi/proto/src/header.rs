//! Shared-section layout (little endian), protocol version 1.
//!
//! The section is one fixed-size region:
//!
//! ```text
//! [0, 72)                 header
//! [72, 72 + 8*64)         slot table: MAX_SLOTS entries of SLOT_ENTRY_SIZE bytes
//! [584, 584 + 16*RING_LEN) rings: for slot i, h2d = 584 + (2i)*RING_LEN, d2h = 584 + (2i+1)*RING_LEN
//! ```
//!
//! Header fields (offsets):
//!
//! | off | field                  | off | field                  |
//! |-----|------------------------|-----|------------------------|
//! | 0   | magic[8] "VEXTMIDI"    | 40  | slot_count u32         |
//! | 8   | version u32            | 44  | slot_table_off u32     |
//! | 12  | header_size u32        | 48  | slot_stride u32        |
//! | 16  | total_size u32         | 52  | ring_len u32           |
//! | 20  | flags u32              | 56  | max_message u32        |
//! | 24  | epoch u64 (atomic)     | 60  | reserved (zero)        |
//! | 32  | heartbeat u64 (atomic) | 64  | last_epoch u64         |
//!
//! `last_epoch` is written by the host on `stop()` (the epoch itself is then zeroed) so that the
//! next `start()` can pick a strictly greater epoch even after a clean stop.
//!
//! Slot entry (offsets relative to the entry, all atomics):
//!
//! | off | field                                              |
//! |-----|----------------------------------------------------|
//! | 0   | state u32: 0 free, 1 claimed                       |
//! | 4   | flags u32: bit0 INPUT_OPEN, bit1 OUTPUT_OPEN       |
//! | 8   | pid u32 (0 when free)                              |
//! | 12  | generation u32 (bumped on every release)           |
//! | 16  | created u64: process creation time of `pid`        |
//! | 24..64 reserved (zero)                                 |
//!
//! Each ring region starts with a 64-byte control block (`head` u64 at 0, `tail` u64 at 8).
//! Records in a slot ring carry the slot generation in the high 32 bits of `sequence`, so
//! records left over from a previous claim of the same slot are recognised and discarded.

use crate::ring::record_size;

pub const MAGIC: [u8; 8] = *b"VEXTMIDI";
pub const PROTO_VERSION: u32 = 1;
/// Largest single transport record payload, in bytes.
pub const MAX_MESSAGE: usize = 65535;
/// Largest logical SysEx message the host accepts (transport max is `MAX_MESSAGE`).
pub const MAX_SYSEX_LOGICAL: usize = 60000;

/// Client slots per section.
pub const MAX_SLOTS: usize = 8;
pub const HEADER_SIZE: usize = 72;
pub const SLOT_ENTRY_SIZE: usize = 64;
pub const SLOT_TABLE_OFF: usize = HEADER_SIZE;
pub const RING_CTRL_SIZE: usize = 64;
/// Data bytes per ring. One maximum record (65560 bytes) fits with room for about one more.
pub const RING_DATA_CAPACITY: usize = 131_072;
/// Bytes per ring including its control block.
pub const RING_LEN: usize = RING_CTRL_SIZE + RING_DATA_CAPACITY;
/// Offset of the first ring (right after the slot table).
pub const RINGS_OFF: usize = SLOT_TABLE_OFF + MAX_SLOTS * SLOT_ENTRY_SIZE;
/// Total section size in bytes: header + slot table + 2 rings per slot.
pub const SECTION_SIZE: usize = RINGS_OFF + 2 * MAX_SLOTS * RING_LEN;

pub const OFF_VERSION: usize = 8;
pub const OFF_HEADER_SIZE: usize = 12;
pub const OFF_TOTAL_SIZE: usize = 16;
pub const OFF_FLAGS: usize = 20;
pub const OFF_EPOCH: usize = 24;
pub const OFF_HEARTBEAT: usize = 32;
pub const OFF_SLOT_COUNT: usize = 40;
pub const OFF_SLOT_TABLE: usize = 44;
pub const OFF_SLOT_STRIDE: usize = 48;
pub const OFF_RING_LEN: usize = 52;
pub const OFF_MAX_MESSAGE: usize = 56;
pub const OFF_LAST_EPOCH: usize = 64;

/// Slot entry field offsets (relative to the entry start).
pub const SLOT_STATE: usize = 0;
pub const SLOT_FLAGS: usize = 4;
pub const SLOT_PID: usize = 8;
pub const SLOT_GEN: usize = 12;
pub const SLOT_CREATED: usize = 16;

pub const SLOT_STATE_FREE: u32 = 0;
pub const SLOT_STATE_CLAIMED: u32 = 1;
/// Slot flag: the client reads INPUT (host -> client) messages.
pub const FLAG_INPUT_OPEN: u32 = 1;
/// Slot flag: the client writes OUTPUT (client -> host) messages.
pub const FLAG_OUTPUT_OPEN: u32 = 2;

/// Record kinds carried in the `kind` field of a ring record.
pub const KIND_SHORT: u16 = 1;
pub const KIND_SYSEX: u16 = 2;
pub const KIND_CONTROL: u16 = 3;

/// Named kernel objects in the `Local\` namespace (fixed names, protocol version 1).
pub const NAME_SECTION: &str = r"Local\VEXTMIDI.v1.section";
/// Client -> host: one auto-reset event shared by all clients (any client signals it).
pub const NAME_D2H: &str = r"Local\VEXTMIDI.v1.d2h";
pub const NAME_SHUTDOWN: &str = r"Local\VEXTMIDI.v1.shutdown";
/// Host-only single-instance mutex. Only the host process opens it; the driver never does.
pub const NAME_HOST_MUTEX: &str = r"Local\VEXTMIDI.v1.host";

/// Host -> client: one auto-reset event per slot (`Local\VEXTMIDI.v1.h2d.<slot>`).
pub const NAME_H2D: [&str; MAX_SLOTS] = [
    r"Local\VEXTMIDI.v1.h2d.0",
    r"Local\VEXTMIDI.v1.h2d.1",
    r"Local\VEXTMIDI.v1.h2d.2",
    r"Local\VEXTMIDI.v1.h2d.3",
    r"Local\VEXTMIDI.v1.h2d.4",
    r"Local\VEXTMIDI.v1.h2d.5",
    r"Local\VEXTMIDI.v1.h2d.6",
    r"Local\VEXTMIDI.v1.h2d.7",
];

/// Name of the host -> client event for `slot`, or `None` if out of range.
pub fn h2d_event_name(slot: usize) -> Option<&'static str> {
    NAME_H2D.get(slot).copied()
}

/// Offset of slot `index`'s entry, or `None` if out of range.
pub const fn slot_entry_off(index: usize) -> Option<usize> {
    if index < MAX_SLOTS {
        Some(SLOT_TABLE_OFF + index * SLOT_ENTRY_SIZE)
    } else {
        None
    }
}

/// Offset of slot `index`'s host -> client ring (h2d), or `None` if out of range.
pub const fn h2d_ring_off(index: usize) -> Option<usize> {
    if index < MAX_SLOTS {
        Some(RINGS_OFF + 2 * index * RING_LEN)
    } else {
        None
    }
}

/// Offset of slot `index`'s client -> host ring (d2h), or `None` if out of range.
pub const fn d2h_ring_off(index: usize) -> Option<usize> {
    if index < MAX_SLOTS {
        Some(RINGS_OFF + (2 * index + 1) * RING_LEN)
    } else {
        None
    }
}

/// Size of the largest record a ring must be able to hold.
pub const MAX_RECORD_SIZE: usize = record_size(MAX_MESSAGE);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HeaderError {
    /// Fewer bytes than a header.
    Truncated,
    BadMagic,
    BadVersion,
    BadHeaderSize,
    /// Sizes, slot table or ring layout do not match the fixed version-1 layout, or exceed the
    /// mapping.
    BadLayout,
    BadMaxMessage,
    /// Epoch is zero or differs from the expected one.
    BadEpoch,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Header {
    pub version: u32,
    pub total_size: u32,
    pub flags: u32,
    pub epoch: u64,
    pub heartbeat: u64,
    pub slot_count: u32,
    pub slot_table_off: u32,
    pub slot_stride: u32,
    pub ring_len: u32,
    pub max_message: u32,
    pub last_epoch: u64,
}

impl Header {
    /// Header for a fresh section. `last_epoch` is the epoch superseded by this one (0 if none).
    pub fn new(epoch: u64, last_epoch: u64) -> Header {
        Header {
            version: PROTO_VERSION,
            total_size: SECTION_SIZE as u32,
            flags: 0,
            epoch,
            heartbeat: 0,
            slot_count: MAX_SLOTS as u32,
            slot_table_off: SLOT_TABLE_OFF as u32,
            slot_stride: SLOT_ENTRY_SIZE as u32,
            ring_len: RING_LEN as u32,
            max_message: MAX_MESSAGE as u32,
            last_epoch,
        }
    }

    pub fn encode(&self) -> [u8; HEADER_SIZE] {
        let mut b = [0u8; HEADER_SIZE];
        b[0..8].copy_from_slice(&MAGIC);
        b[OFF_VERSION..OFF_VERSION + 4].copy_from_slice(&self.version.to_le_bytes());
        b[OFF_HEADER_SIZE..OFF_HEADER_SIZE + 4].copy_from_slice(&(HEADER_SIZE as u32).to_le_bytes());
        b[OFF_TOTAL_SIZE..OFF_TOTAL_SIZE + 4].copy_from_slice(&self.total_size.to_le_bytes());
        b[OFF_FLAGS..OFF_FLAGS + 4].copy_from_slice(&self.flags.to_le_bytes());
        b[OFF_EPOCH..OFF_EPOCH + 8].copy_from_slice(&self.epoch.to_le_bytes());
        b[OFF_HEARTBEAT..OFF_HEARTBEAT + 8].copy_from_slice(&self.heartbeat.to_le_bytes());
        b[OFF_SLOT_COUNT..OFF_SLOT_COUNT + 4].copy_from_slice(&self.slot_count.to_le_bytes());
        b[OFF_SLOT_TABLE..OFF_SLOT_TABLE + 4].copy_from_slice(&self.slot_table_off.to_le_bytes());
        b[OFF_SLOT_STRIDE..OFF_SLOT_STRIDE + 4].copy_from_slice(&self.slot_stride.to_le_bytes());
        b[OFF_RING_LEN..OFF_RING_LEN + 4].copy_from_slice(&self.ring_len.to_le_bytes());
        b[OFF_MAX_MESSAGE..OFF_MAX_MESSAGE + 4].copy_from_slice(&self.max_message.to_le_bytes());
        b[OFF_LAST_EPOCH..OFF_LAST_EPOCH + 8].copy_from_slice(&self.last_epoch.to_le_bytes());
        b
    }

    /// Parses and checks magic, version and header size. Does not check the layout: call
    /// `validate_layout` or `validate`.
    pub fn decode(bytes: &[u8]) -> Result<Header, HeaderError> {
        if bytes.len() < HEADER_SIZE {
            return Err(HeaderError::Truncated);
        }
        let u32_at = |o: usize| {
            let mut a = [0u8; 4];
            a.copy_from_slice(&bytes[o..o + 4]);
            u32::from_le_bytes(a)
        };
        let u64_at = |o: usize| {
            let mut a = [0u8; 8];
            a.copy_from_slice(&bytes[o..o + 8]);
            u64::from_le_bytes(a)
        };
        if bytes[0..8] != MAGIC {
            return Err(HeaderError::BadMagic);
        }
        if u32_at(OFF_VERSION) != PROTO_VERSION {
            return Err(HeaderError::BadVersion);
        }
        if u32_at(OFF_HEADER_SIZE) as usize != HEADER_SIZE {
            return Err(HeaderError::BadHeaderSize);
        }
        Ok(Header {
            version: u32_at(OFF_VERSION),
            total_size: u32_at(OFF_TOTAL_SIZE),
            flags: u32_at(OFF_FLAGS),
            epoch: u64_at(OFF_EPOCH),
            heartbeat: u64_at(OFF_HEARTBEAT),
            slot_count: u32_at(OFF_SLOT_COUNT),
            slot_table_off: u32_at(OFF_SLOT_TABLE),
            slot_stride: u32_at(OFF_SLOT_STRIDE),
            ring_len: u32_at(OFF_RING_LEN),
            max_message: u32_at(OFF_MAX_MESSAGE),
            last_epoch: u64_at(OFF_LAST_EPOCH),
        })
    }

    /// Checks the epoch (non-zero, and equal to `expected_epoch` when given), then the layout.
    pub fn validate(&self, mapped_len: usize, expected_epoch: Option<u64>) -> Result<(), HeaderError> {
        if self.epoch == 0 {
            return Err(HeaderError::BadEpoch);
        }
        if let Some(e) = expected_epoch {
            if e != self.epoch {
                return Err(HeaderError::BadEpoch);
            }
        }
        self.validate_layout(mapped_len)
    }

    /// Checks everything except the epoch: version, total size, slot table and ring geometry
    /// against the fixed version-1 layout, and `max_message`. `mapped_len` is the real size of the
    /// mapping; the section must fit in it.
    pub fn validate_layout(&self, mapped_len: usize) -> Result<(), HeaderError> {
        if self.version != PROTO_VERSION {
            return Err(HeaderError::BadVersion);
        }
        if self.max_message as usize != MAX_MESSAGE {
            return Err(HeaderError::BadMaxMessage);
        }
        if self.total_size as usize != SECTION_SIZE || SECTION_SIZE > mapped_len {
            return Err(HeaderError::BadLayout);
        }
        if self.slot_count as usize != MAX_SLOTS
            || self.slot_table_off as usize != SLOT_TABLE_OFF
            || self.slot_stride as usize != SLOT_ENTRY_SIZE
            || self.ring_len as usize != RING_LEN
        {
            return Err(HeaderError::BadLayout);
        }
        Ok(())
    }
}

/// Writes a fresh header and zeroes the whole section (every slot free, every ring empty).
///
/// # Safety
/// `base` must be valid for writes of `mapped_len` bytes and 8-byte aligned, and no other party
/// may use the region while this runs.
pub unsafe fn init_region(base: *mut u8, mapped_len: usize, header: &Header) -> Result<(), HeaderError> {
    header.validate(mapped_len, None)?;
    let bytes = header.encode();
    // SAFETY: `validate` ensured SECTION_SIZE <= mapped_len, so `base` is valid for that many
    // bytes; the zeroing covers exactly that range.
    unsafe { core::ptr::write_bytes(base, 0, SECTION_SIZE) };
    // SAFETY: HEADER_SIZE <= SECTION_SIZE <= mapped_len; `bytes` is a separate buffer.
    unsafe { core::ptr::copy_nonoverlapping(bytes.as_ptr(), base, HEADER_SIZE) };
    Ok(())
}

/// Returns the heartbeat counter as an atomic, located at its fixed offset.
///
/// # Safety
/// `base` must point to a live, 8-byte aligned shared section of at least `HEADER_SIZE` bytes
/// that stays mapped for `'a`.
pub unsafe fn heartbeat<'a>(base: *const u8) -> &'a core::sync::atomic::AtomicU64 {
    // SAFETY: `base + OFF_HEARTBEAT` is 8-byte aligned (offset 32 from an aligned base) and
    // inside the header, per the caller contract; the field is only accessed atomically.
    unsafe { &*(base.add(OFF_HEARTBEAT) as *const core::sync::atomic::AtomicU64) }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::Aligned;

    fn good() -> Header {
        Header::new(0x1122_3344_5566_7788, 0)
    }

    #[test]
    fn layout_constants_are_consistent() {
        assert_eq!(HEADER_SIZE, 72);
        assert_eq!(SLOT_TABLE_OFF + MAX_SLOTS * SLOT_ENTRY_SIZE, RINGS_OFF);
        assert_eq!(RINGS_OFF, 584);
        assert_eq!(RING_LEN, 131_136);
        assert_eq!(SECTION_SIZE, 2_098_760);
        assert_eq!(RING_LEN % 8, 0);
        assert!(RING_LEN - RING_CTRL_SIZE >= record_size(MAX_MESSAGE));
        assert_eq!(h2d_ring_off(0), Some(RINGS_OFF));
        assert_eq!(d2h_ring_off(0), Some(RINGS_OFF + RING_LEN));
        assert_eq!(d2h_ring_off(7).unwrap() + RING_LEN, SECTION_SIZE);
        assert_eq!(h2d_ring_off(MAX_SLOTS), None);
        assert_eq!(slot_entry_off(MAX_SLOTS - 1), Some(SLOT_TABLE_OFF + 7 * SLOT_ENTRY_SIZE));
        assert_eq!(h2d_event_name(3), Some(r"Local\VEXTMIDI.v1.h2d.3"));
        assert_eq!(h2d_event_name(8), None);
    }

    #[test]
    fn encode_decode_round_trip() {
        let mut h = good();
        h.heartbeat = 42;
        h.last_epoch = 9;
        let b = h.encode();
        assert_eq!(&b[0..8], b"VEXTMIDI");
        assert_eq!(&b[OFF_HEADER_SIZE..OFF_HEADER_SIZE + 4], &(HEADER_SIZE as u32).to_le_bytes());
        assert_eq!(Header::decode(&b).unwrap(), h);
    }

    #[test]
    fn decode_rejects_bad_magic_version_size_and_truncation() {
        let b = good().encode();
        let mut m = b;
        m[0] ^= 1;
        assert_eq!(Header::decode(&m), Err(HeaderError::BadMagic));
        let mut v = b;
        v[OFF_VERSION] = 2;
        assert_eq!(Header::decode(&v), Err(HeaderError::BadVersion));
        let mut s = b;
        s[OFF_HEADER_SIZE] = 0x80;
        assert_eq!(Header::decode(&s), Err(HeaderError::BadHeaderSize));
        assert_eq!(Header::decode(&b[..HEADER_SIZE - 1]), Err(HeaderError::Truncated));
    }

    #[test]
    fn validate_accepts_fresh_layout_and_checks_epoch() {
        let h = good();
        assert_eq!(h.validate(SECTION_SIZE, Some(h.epoch)), Ok(()));
        assert_eq!(h.validate(SECTION_SIZE + 4096, None), Ok(()));
        assert_eq!(h.validate(SECTION_SIZE, Some(h.epoch + 1)), Err(HeaderError::BadEpoch));
        let mut z = h;
        z.epoch = 0;
        assert_eq!(z.validate(SECTION_SIZE, None), Err(HeaderError::BadEpoch));
        // Layout is checked even without an epoch.
        assert_eq!(z.validate_layout(SECTION_SIZE), Ok(()));
    }

    #[test]
    fn validate_rejects_bad_slot_tables_and_sizes() {
        let h = good();
        let mapped = SECTION_SIZE;
        let mut t = h;
        t.total_size -= 8;
        assert_eq!(t.validate_layout(mapped), Err(HeaderError::BadLayout));
        assert_eq!(h.validate_layout(SECTION_SIZE - 8), Err(HeaderError::BadLayout));
        let mut c = h;
        c.slot_count = 9;
        assert_eq!(c.validate_layout(mapped), Err(HeaderError::BadLayout));
        let mut o = h;
        o.slot_table_off = 80;
        assert_eq!(o.validate_layout(mapped), Err(HeaderError::BadLayout));
        let mut s = h;
        s.slot_stride = 128;
        assert_eq!(s.validate_layout(mapped), Err(HeaderError::BadLayout));
        let mut r = h;
        r.ring_len = RING_LEN as u32 - 8;
        assert_eq!(r.validate_layout(mapped), Err(HeaderError::BadLayout));
        let mut m = h;
        m.max_message = 65536;
        assert_eq!(m.validate_layout(mapped), Err(HeaderError::BadMaxMessage));
        let mut v = h;
        v.version = 9;
        assert_eq!(v.validate_layout(mapped), Err(HeaderError::BadVersion));
    }

    #[test]
    fn last_epoch_round_trips() {
        let mut h = Header::new(0, 77);
        h.epoch = 0;
        let d = Header::decode(&h.encode()).unwrap();
        assert_eq!(d.last_epoch, 77);
        assert_eq!(d.epoch, 0);
        assert_eq!(OFF_LAST_EPOCH + 8, HEADER_SIZE);
    }

    #[test]
    fn init_region_zeroes_everything_and_writes_header() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        buf.fill(0xAB);
        let h = good();
        // SAFETY: buf is a live, 8-aligned allocation of SECTION_SIZE bytes, exclusively owned here.
        unsafe { init_region(buf.as_mut_ptr(), SECTION_SIZE, &h) }.unwrap();
        assert_eq!(Header::decode(&buf).unwrap().epoch, h.epoch);
        assert!(buf[HEADER_SIZE..].iter().all(|&b| b == 0), "slot table and rings must be zero");
        // SAFETY: buf is 8-aligned and at least HEADER_SIZE bytes long.
        let hb = unsafe { heartbeat(buf.as_ptr()) };
        hb.fetch_add(5, core::sync::atomic::Ordering::Relaxed);
        assert_eq!(Header::decode(&buf).unwrap().heartbeat, 5);
    }

    #[test]
    fn init_region_refuses_bad_header_without_writing() {
        let mut h = good();
        h.slot_count = 3;
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        buf.fill(0xCD);
        // SAFETY: live, aligned, exclusively owned buffer of SECTION_SIZE bytes.
        let r = unsafe { init_region(buf.as_mut_ptr(), SECTION_SIZE, &h) };
        assert_eq!(r, Err(HeaderError::BadLayout));
        assert!(buf.iter().all(|&b| b == 0xCD));
    }
}
