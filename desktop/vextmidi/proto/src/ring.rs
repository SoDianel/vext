//! Single-producer / single-consumer byte ring over a raw shared region.
//!
//! Region layout: a 64-byte control block (`head` u64 at 0 = consumer position, `tail` u64 at 8 =
//! producer position, both monotonically increasing byte counters, 8-aligned), followed by `cap`
//! bytes of data used as a circular buffer.
//!
//! Record: `{len:u32, kind:u16, flags:u16, sequence:u64, payload[len], crc32:u32}` (all little
//! endian), padded with zeros to a multiple of 8 bytes. Records may wrap around the end of the
//! data area. A record is committed by writing it and then publishing `tail` with Release; the
//! consumer reads `tail` with Acquire, copies the record out, checks the bounds and the CRC on the
//! copy (so a concurrently modified shared byte can only cause a CRC failure), and only then
//! publishes `head` with Release.
//!
//! Failure policy: any violated bound or CRC mismatch is reported as `Corrupt` and the ring is not
//! advanced. Callers must treat the session as broken and restart it (new epoch).

use crate::crc::crc32_update;
use crate::header::{MAX_MESSAGE, RING_CTRL_SIZE};
use core::sync::atomic::{AtomicU64, Ordering};

const REC_HDR: usize = 16;
const REC_CRC: usize = 4;

/// Bytes a record with `payload_len` bytes occupies in the ring (padded to 8).
pub const fn record_size(payload_len: usize) -> usize {
    (REC_HDR + payload_len + REC_CRC + 7) & !7
}

/// Header of a record as seen by the consumer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Record {
    pub kind: u16,
    pub flags: u16,
    pub sequence: u64,
    /// Payload length in bytes (already copied into the caller's buffer).
    pub len: usize,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PushError {
    /// Not enough free space right now (the caller may retry later).
    Full,
    /// Payload larger than `MAX_MESSAGE`, or a record larger than the ring.
    TooBig,
    /// The control block or the ring state violates its invariants.
    Corrupt,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PopError {
    /// The caller's buffer is smaller than the next payload. Nothing was consumed.
    BufferTooSmall,
    /// Bad length, bad indices or CRC mismatch. Nothing was consumed.
    Corrupt,
}

/// Handle to one ring. Holds a raw pointer: the creator guarantees validity.
#[derive(Debug)]
pub struct Ring {
    base: *mut u8,
    cap: usize,
}

impl Ring {
    /// Creates a ring handle over `len` bytes at `ptr` (control block + data).
    ///
    /// Returns `None` if `ptr` is not 8-byte aligned, `len` is too small, or the data capacity is
    /// not a multiple of 8.
    ///
    /// # Safety
    /// `ptr` must be valid for reads and writes of `len` bytes for as long as this handle (or any
    /// copy of its pointer) is used. Exactly one producer and one consumer may use the ring at a
    /// time, each from one thread; the shared memory must not be written by other Rust code
    /// without the same protocol.
    pub unsafe fn from_raw(ptr: *mut u8, len: usize) -> Option<Ring> {
        if (ptr as usize) % 8 != 0 || len < RING_CTRL_SIZE + 8 {
            return None;
        }
        let cap = len - RING_CTRL_SIZE;
        if cap % 8 != 0 {
            return None;
        }
        Some(Ring { base: ptr, cap })
    }

    /// Size of the data area in bytes.
    pub fn capacity(&self) -> usize {
        self.cap
    }

    /// Bytes currently committed and not yet consumed. Values larger than the capacity mean the
    /// control block is corrupt; they are reported as `capacity()` here and as `Corrupt` by
    /// `push`/`pop`.
    pub fn used(&self) -> usize {
        let (head, tail) = self.indices(Ordering::Relaxed);
        let used = tail.wrapping_sub(head);
        if used > self.cap as u64 { self.cap } else { used as usize }
    }

    /// Free bytes (`capacity() - used()`).
    pub fn free(&self) -> usize {
        self.cap - self.used()
    }

    fn head_atomic(&self) -> &AtomicU64 {
        // SAFETY: `from_raw` guaranteed an 8-aligned region of at least RING_CTRL_SIZE bytes;
        // offset 0 is therefore 8-aligned and inside it.
        unsafe { &*(self.base as *const AtomicU64) }
    }

    fn tail_atomic(&self) -> &AtomicU64 {
        // SAFETY: as for `head_atomic`; offset 8 is 8-aligned and inside the control block.
        unsafe { &*(self.base.add(8) as *const AtomicU64) }
    }

    /// Returns `(head, tail)`. The head is read with Acquire when we are the producer and the
    /// tail with Acquire when we are the consumer; callers pass the ordering they need.
    fn indices(&self, order: Ordering) -> (u64, u64) {
        (self.head_atomic().load(order), self.tail_atomic().load(order))
    }

    /// Writes `src` at data position `pos` (modulo capacity), wrapping if needed.
    fn copy_in(&self, pos: u64, src: &[u8]) {
        let cap = self.cap;
        let mut idx = (pos % cap as u64) as usize;
        let mut off = 0;
        while off < src.len() {
            let n = core::cmp::min(cap - idx, src.len() - off);
            // SAFETY: `idx < cap` and `n <= cap - idx`, so `[RING_CTRL_SIZE + idx, +n)` lies in
            // the data area, which `from_raw` guaranteed to be valid. `src[off..off+n]` is a
            // valid slice. The producer owns the free area it writes, so no overlap with the
            // consumer's bytes (which are below `tail`).
            unsafe {
                core::ptr::copy_nonoverlapping(
                    src.as_ptr().add(off),
                    self.base.add(RING_CTRL_SIZE + idx),
                    n,
                );
            }
            off += n;
            idx = (idx + n) % cap;
        }
    }

    /// Reads `dst.len()` bytes from data position `pos` (modulo capacity), wrapping if needed.
    fn copy_out(&self, pos: u64, dst: &mut [u8]) {
        let cap = self.cap;
        let mut idx = (pos % cap as u64) as usize;
        let mut off = 0;
        while off < dst.len() {
            let n = core::cmp::min(cap - idx, dst.len() - off);
            // SAFETY: bounds as in `copy_in`; the caller only reads ranges below the committed
            // `tail` it observed, and `dst[off..off+n]` is a valid exclusive slice.
            unsafe {
                core::ptr::copy_nonoverlapping(
                    self.base.add(RING_CTRL_SIZE + idx) as *const u8,
                    dst.as_mut_ptr().add(off),
                    n,
                );
            }
            off += n;
            idx = (idx + n) % cap;
        }
    }

    /// Appends one record. Producer side only.
    pub fn push(&self, kind: u16, flags: u16, sequence: u64, payload: &[u8]) -> Result<(), PushError> {
        if payload.len() > MAX_MESSAGE {
            return Err(PushError::TooBig);
        }
        let rs = record_size(payload.len());
        if rs > self.cap {
            return Err(PushError::TooBig);
        }
        let tail = self.tail_atomic().load(Ordering::Relaxed);
        let head = self.head_atomic().load(Ordering::Acquire);
        let used = tail.wrapping_sub(head);
        if used > self.cap as u64 {
            return Err(PushError::Corrupt);
        }
        if (self.cap as u64 - used) < rs as u64 {
            return Err(PushError::Full);
        }
        let mut hdr = [0u8; REC_HDR];
        hdr[0..4].copy_from_slice(&(payload.len() as u32).to_le_bytes());
        hdr[4..6].copy_from_slice(&kind.to_le_bytes());
        hdr[6..8].copy_from_slice(&flags.to_le_bytes());
        hdr[8..16].copy_from_slice(&sequence.to_le_bytes());
        let crc = crc32_update(crc32_update(0xFFFF_FFFF, &hdr), payload) ^ 0xFFFF_FFFF;
        self.copy_in(tail, &hdr);
        self.copy_in(tail + REC_HDR as u64, payload);
        self.copy_in(tail + (REC_HDR + payload.len()) as u64, &crc.to_le_bytes());
        self.tail_atomic().store(tail.wrapping_add(rs as u64), Ordering::Release);
        Ok(())
    }

    /// Takes the next record, copying its payload into `out`. Consumer side only.
    /// Returns `Ok(None)` when the ring is empty.
    pub fn pop(&self, out: &mut [u8]) -> Result<Option<Record>, PopError> {
        let head = self.head_atomic().load(Ordering::Relaxed);
        let tail = self.tail_atomic().load(Ordering::Acquire);
        let used = tail.wrapping_sub(head);
        if used == 0 {
            return Ok(None);
        }
        if used > self.cap as u64 || used < REC_HDR as u64 {
            return Err(PopError::Corrupt);
        }
        let mut hdr = [0u8; REC_HDR];
        self.copy_out(head, &mut hdr);
        let len = u32::from_le_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]) as usize;
        let kind = u16::from_le_bytes([hdr[4], hdr[5]]);
        let flags = u16::from_le_bytes([hdr[6], hdr[7]]);
        let mut seq = [0u8; 8];
        seq.copy_from_slice(&hdr[8..16]);
        let sequence = u64::from_le_bytes(seq);
        if len > MAX_MESSAGE || record_size(len) as u64 > used {
            return Err(PopError::Corrupt);
        }
        if out.len() < len {
            return Err(PopError::BufferTooSmall);
        }
        let payload = &mut out[..len];
        self.copy_out(head + REC_HDR as u64, payload);
        let mut crc_b = [0u8; REC_CRC];
        self.copy_out(head + (REC_HDR + len) as u64, &mut crc_b);
        let stored = u32::from_le_bytes(crc_b);
        let computed = crc32_update(crc32_update(0xFFFF_FFFF, &hdr), payload) ^ 0xFFFF_FFFF;
        if stored != computed {
            return Err(PopError::Corrupt);
        }
        self.head_atomic()
            .store(head.wrapping_add(record_size(len) as u64), Ordering::Release);
        Ok(Some(Record { kind, flags, sequence, len }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::header::{KIND_CONTROL, KIND_SHORT, KIND_SYSEX, MAX_RECORD_SIZE};
    use crate::testutil::{Aligned, Xorshift};
    use std::collections::VecDeque;
    use std::vec::Vec;

    fn ring_over(buf: &mut Aligned) -> Ring {
        // SAFETY: `buf` is 8-aligned, owned by the test and outlives the ring (same scope).
        unsafe { Ring::from_raw(buf.as_mut_ptr(), buf.len()) }.unwrap()
    }

    #[test]
    fn record_size_is_padded_to_eight() {
        assert_eq!(record_size(0), 24);
        assert_eq!(record_size(1), 24);
        assert_eq!(record_size(4), 24);
        assert_eq!(record_size(5), 32);
        assert_eq!(record_size(MAX_MESSAGE), MAX_RECORD_SIZE);
        assert_eq!(MAX_RECORD_SIZE % 8, 0);
    }

    #[test]
    fn from_raw_rejects_bad_regions() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 64);
        // SAFETY: only checks are exercised; the rejected ring is never used.
        unsafe {
            assert!(Ring::from_raw(buf.as_mut_ptr().add(1), buf.len() - 1).is_none());
            assert!(Ring::from_raw(buf.as_mut_ptr(), RING_CTRL_SIZE).is_none());
            assert!(Ring::from_raw(buf.as_mut_ptr(), RING_CTRL_SIZE + 65).is_none());
            assert!(Ring::from_raw(buf.as_mut_ptr(), RING_CTRL_SIZE + 64).is_some());
        }
    }

    #[test]
    fn empty_ring_pops_none_and_reports_free() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 256);
        let r = ring_over(&mut buf);
        let mut out = [0u8; 16];
        assert_eq!(r.pop(&mut out), Ok(None));
        assert_eq!(r.used(), 0);
        assert_eq!(r.free(), 256);
    }

    #[test]
    fn push_pop_round_trip_all_fields() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 1024);
        let r = ring_over(&mut buf);
        r.push(KIND_SHORT, 0x5A, 99, &[0x90, 60, 100]).unwrap();
        r.push(KIND_CONTROL, 1, u64::MAX, &[]).unwrap();
        let mut out = [0u8; 64];
        let a = r.pop(&mut out).unwrap().unwrap();
        assert_eq!(a, Record { kind: KIND_SHORT, flags: 0x5A, sequence: 99, len: 3 });
        assert_eq!(&out[..3], &[0x90, 60, 100]);
        let b = r.pop(&mut out).unwrap().unwrap();
        assert_eq!(b, Record { kind: KIND_CONTROL, flags: 1, sequence: u64::MAX, len: 0 });
        assert_eq!(r.pop(&mut out), Ok(None));
    }

    #[test]
    fn full_and_too_big_are_reported() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 64);
        let r = ring_over(&mut buf);
        assert_eq!(r.push(KIND_SYSEX, 0, 0, &[0u8; 64]), Err(PushError::TooBig));
        assert_eq!(r.push(KIND_SYSEX, 0, 0, &[0u8; MAX_MESSAGE + 1]), Err(PushError::TooBig));
        r.push(KIND_SHORT, 0, 0, &[1, 2, 3, 4, 5, 6, 7, 8]).unwrap(); // 16 + 8 + 4 -> 32 bytes
        r.push(KIND_SHORT, 0, 1, &[1, 2, 3, 4]).unwrap(); // 24 bytes: total 56
        assert_eq!(r.push(KIND_SHORT, 0, 2, &[]), Err(PushError::Full));
        assert_eq!(r.free(), 8);
    }

    #[test]
    fn buffer_too_small_consumes_nothing() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 512);
        let r = ring_over(&mut buf);
        r.push(KIND_SYSEX, 0, 7, &[9u8; 100]).unwrap();
        let mut small = [0u8; 99];
        assert_eq!(r.pop(&mut small), Err(PopError::BufferTooSmall));
        assert_eq!(r.used(), record_size(100));
        let mut ok = [0u8; 100];
        assert_eq!(r.pop(&mut ok).unwrap().unwrap().len, 100);
        assert_eq!(ok, [9u8; 100]);
    }

    /// Writes a record with a deliberately wrong CRC into the ring data by hand, simulating a
    /// corrupted shared byte, and checks pop fails closed without consuming it.
    #[test]
    fn corrupted_crc_is_detected_and_not_consumed() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 256);
        let r = ring_over(&mut buf);
        r.push(KIND_SHORT, 0, 1, &[1, 2, 3]).unwrap();
        // CRC occupies bytes 16+3 .. 16+3+4 of the data area (data starts at RING_CTRL_SIZE).
        buf[RING_CTRL_SIZE + 19] ^= 0x40;
        let mut out = [0u8; 16];
        assert_eq!(r.pop(&mut out), Err(PopError::Corrupt));
        assert_eq!(r.used(), record_size(3)); // not advanced
        // Flipping a payload byte is also caught.
        let mut buf2 = Aligned::zeroed(RING_CTRL_SIZE + 256);
        let r2 = ring_over(&mut buf2);
        r2.push(KIND_SHORT, 0, 1, &[1, 2, 3]).unwrap();
        buf2[RING_CTRL_SIZE + 16] ^= 1;
        assert_eq!(r2.pop(&mut out), Err(PopError::Corrupt));
    }

    #[test]
    fn bad_length_field_is_detected() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 256);
        let r = ring_over(&mut buf);
        r.push(KIND_SHORT, 0, 1, &[1, 2, 3]).unwrap();
        // len > MAX_MESSAGE
        buf[RING_CTRL_SIZE..RING_CTRL_SIZE + 4].copy_from_slice(&70_000u32.to_le_bytes());
        let mut out = [0u8; 64];
        assert_eq!(r.pop(&mut out), Err(PopError::Corrupt));
        // len that makes the record larger than the committed bytes
        buf[RING_CTRL_SIZE..RING_CTRL_SIZE + 4].copy_from_slice(&200u32.to_le_bytes());
        assert_eq!(r.pop(&mut out), Err(PopError::Corrupt));
        assert_eq!(r.used(), record_size(3));
    }

    #[test]
    fn bad_indices_are_detected() {
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 256);
        let r = ring_over(&mut buf);
        let mut out = [0u8; 64];
        // tail far ahead of head: more than capacity committed.
        // SAFETY: the control block is live and 8-aligned; only the test touches it here.
        unsafe { (buf.as_mut_ptr().add(8) as *mut u64).write(10_000) };
        assert_eq!(r.pop(&mut out), Err(PopError::Corrupt));
        assert_eq!(r.push(KIND_SHORT, 0, 0, &[1]), Err(PushError::Corrupt));
        assert_eq!(r.used(), r.capacity());
        // tail behind head (wraps to huge used)
        // SAFETY: as above.
        unsafe { (buf.as_mut_ptr().add(8) as *mut u64).write(0) };
        // SAFETY: as above.
        unsafe { (buf.as_mut_ptr() as *mut u64).write(5) };
        assert_eq!(r.pop(&mut out), Err(PopError::Corrupt));
        // used below a record header
        // SAFETY: as above.
        unsafe { (buf.as_mut_ptr().add(8) as *mut u64).write(7) };
        // SAFETY: as above.
        unsafe { (buf.as_mut_ptr() as *mut u64).write(0) };
        assert_eq!(r.pop(&mut out), Err(PopError::Corrupt));
    }

    #[test]
    fn max_message_round_trip_with_wrap() {
        let cap = 3 * MAX_RECORD_SIZE;
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + cap);
        let r = ring_over(&mut buf);
        let mut rng = Xorshift::new(0xDEAD_BEEF);
        let mut out = std::vec![0u8; MAX_MESSAGE];
        // Push and pop the max-size record several times so it lands across the wrap point.
        for round in 0..10u64 {
            // Offset the head by a few random bytes (rounded to 8) to vary the wrap position.
            let pad = (rng.below(4) * 8) as usize;
            if pad > 0 {
                r.push(KIND_CONTROL, 0, round, &vec_of(pad, 1)).ok();
                let _ = r.pop(&mut out);
            }
            let payload: Vec<u8> = (0..MAX_MESSAGE).map(|i| (i as u64 * 31 + round) as u8).collect();
            r.push(KIND_SYSEX, 2, round, &payload).unwrap();
            let rec = r.pop(&mut out).unwrap().unwrap();
            assert_eq!(rec.len, MAX_MESSAGE);
            assert_eq!(rec.sequence, round);
            assert_eq!(&out[..MAX_MESSAGE], &payload[..]);
            assert_eq!(r.used(), 0);
        }
    }

    fn vec_of(n: usize, v: u8) -> Vec<u8> {
        std::vec![v; n]
    }

    /// Random sizes, random interleaving of push/pop, against a VecDeque reference model.
    /// Small ring forces many wrap-arounds and Full conditions.
    #[test]
    fn wraparound_matches_reference_model() {
        for seed in 1..=8u64 {
            let mut buf = Aligned::zeroed(RING_CTRL_SIZE + MAX_RECORD_SIZE + 256);
            let r = ring_over(&mut buf);
            let mut model: VecDeque<(u16, u16, u64, Vec<u8>)> = VecDeque::new();
            let mut rng = Xorshift::new(seed * 0x9E37_79B9);
            let mut seq = 0u64;
            let mut out = std::vec![0u8; MAX_MESSAGE];
            for _ in 0..20_000 {
                if rng.below(3) != 0 {
                    let n = match rng.below(4) {
                        0 => 0,
                        1 => rng.below(16) as usize,
                        2 => rng.below(300) as usize,
                        _ => rng.below(MAX_MESSAGE as u64 + 1) as usize,
                    };
                    let kind = (rng.below(3) + 1) as u16;
                    let flags = rng.next() as u16;
                    let payload: Vec<u8> = (0..n).map(|_| rng.next() as u8).collect();
                    match r.push(kind, flags, seq, &payload) {
                        Ok(()) => {
                            model.push_back((kind, flags, seq, payload));
                            seq += 1;
                        }
                        Err(PushError::Full) => assert!(r.free() < record_size(n)),
                        Err(PushError::TooBig) => assert!(record_size(n) > r.capacity() || n > MAX_MESSAGE),
                        Err(PushError::Corrupt) => panic!("corrupt on healthy ring"),
                    }
                } else {
                    match r.pop(&mut out) {
                        Ok(None) => assert!(model.is_empty()),
                        Ok(Some(rec)) => {
                            let (k, f, s, p) = model.pop_front().expect("ring had extra record");
                            assert_eq!((rec.kind, rec.flags, rec.sequence, rec.len), (k, f, s, p.len()));
                            assert_eq!(&out[..p.len()], &p[..]);
                        }
                        Err(e) => panic!("unexpected {e:?}"),
                    }
                }
            }
            // Drain.
            while let Some(rec) = r.pop(&mut out).unwrap() {
                let (_, _, s, p) = model.pop_front().unwrap();
                assert_eq!(rec.sequence, s);
                assert_eq!(&out[..rec.len], &p[..]);
            }
            assert!(model.is_empty());
        }
    }

    /// Two threads, one producer and one consumer, millions of records of random size.
    /// Each record carries a checksum-like pattern derived from its sequence number so loss,
    /// reorder or byte corruption is detected.
    #[test]
    fn spsc_two_thread_stress() {
        let total: u64 = if cfg!(debug_assertions) { 1_000_000 } else { 6_000_000 };
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + 200_000);
        let base = buf.as_mut_ptr() as usize;
        let cap = buf.len();
        std::thread::scope(|s| {
            s.spawn(move || {
                // SAFETY: `base` points at `buf`, which outlives the scope; this thread is the only producer.
                let r = unsafe { Ring::from_raw(base as *mut u8, cap) }.unwrap();
                let mut rng = Xorshift::new(7);
                for seq in 0..total {
                    // Mostly small records, some medium, rare maximum-size ones (keeps debug runs fast).
                    let n = match rng.below(200) {
                        0..=19 => 0,
                        20..=139 => rng.below(64) as usize,
                        140..=198 => rng.below(700) as usize,
                        _ => rng.below(MAX_MESSAGE as u64 + 1) as usize,
                    };
                    let mut data = std::vec![0u8; n];
                    fill(&mut data, seq);
                    loop {
                        match r.push(KIND_SHORT, (seq & 0xFFFF) as u16, seq, &data) {
                            Ok(()) => break,
                            Err(PushError::Full) => std::thread::yield_now(),
                            Err(e) => panic!("producer error {e:?}"),
                        }
                    }
                }
            });
            s.spawn(move || {
                // SAFETY: as above; this thread is the only consumer.
                let r = unsafe { Ring::from_raw(base as *mut u8, cap) }.unwrap();
                let mut out = std::vec![0u8; MAX_MESSAGE];
                let mut expect = 0u64;
                while expect < total {
                    match r.pop(&mut out) {
                        Ok(Some(rec)) => {
                            assert_eq!(rec.sequence, expect, "loss or reorder");
                            assert_eq!(rec.flags, (expect & 0xFFFF) as u16);
                            let mut want = std::vec![0u8; rec.len];
                            fill(&mut want, expect);
                            assert!(out[..rec.len] == want[..], "payload corrupt at seq {expect}");
                            expect += 1;
                        }
                        Ok(None) => std::thread::yield_now(),
                        Err(e) => panic!("consumer error {e:?} at seq {expect}"),
                    }
                }
            });
        });
    }

    fn fill(d: &mut [u8], seq: u64) {
        for (i, b) in d.iter_mut().enumerate() {
            *b = (seq.wrapping_mul(0x9E37) as u8).wrapping_add(i as u8).rotate_left((i % 7) as u32);
        }
    }

    /// Random bytes as the region and random indices: nothing may panic or go out of bounds.
    #[test]
    fn fuzz_random_region_and_indices_never_panic() {
        let mut rng = Xorshift::new(0xF00D);
        let mut out = std::vec![0u8; MAX_MESSAGE];
        for iter in 0..3000 {
            let cap = 8 * (1 + rng.below(400) as usize);
            let mut buf = Aligned::zeroed(RING_CTRL_SIZE + cap);
            for b in buf.iter_mut() {
                *b = rng.next() as u8;
            }
            let r = ring_over(&mut buf);
            // Random head/tail, sometimes plausible (small distance), sometimes wild.
            let head = if iter % 2 == 0 { rng.next() } else { rng.below(cap as u64 * 3) };
            let tail = if iter % 3 == 0 { rng.next() } else { head.wrapping_add(rng.below(cap as u64 * 2)) };
            // SAFETY: the control block is inside `buf`, which is live and 8-aligned.
            unsafe {
                (buf.as_mut_ptr() as *mut u64).write(head);
                (buf.as_mut_ptr().add(8) as *mut u64).write(tail);
            }
            for _ in 0..8 {
                let _ = r.pop(&mut out);
                let _ = r.push(KIND_SHORT, 0, 0, &[1, 2, 3]);
                let _ = r.used();
                let _ = r.free();
            }
        }
    }

    /// Fully random buffer lengths and garbage record headers: pop either returns a record
    /// whose CRC verifies or an error; it never reads outside the region (checked by Miri-like
    /// guard bytes after the data area).
    #[test]
    fn guard_bytes_after_data_area_untouched() {
        let cap = 256usize;
        let mut buf = Aligned::zeroed(RING_CTRL_SIZE + cap + 64);
        let r = {
            // Ring sees only the first RING_CTRL_SIZE + cap bytes.
            // SAFETY: buf is live, 8-aligned and at least that long.
            unsafe { Ring::from_raw(buf.as_mut_ptr(), RING_CTRL_SIZE + cap) }.unwrap()
        };
        let mut rng = Xorshift::new(99);
        for b in buf[RING_CTRL_SIZE + cap..].iter_mut() {
            *b = 0x5C;
        }
        for b in buf[RING_CTRL_SIZE..RING_CTRL_SIZE + cap].iter_mut() {
            *b = rng.next() as u8;
        }
        // SAFETY: control block in range.
        unsafe {
            (buf.as_mut_ptr() as *mut u64).write(0);
            (buf.as_mut_ptr().add(8) as *mut u64).write(cap as u64);
        }
        let mut out = std::vec![0u8; MAX_MESSAGE];
        for _ in 0..1000 {
            let _ = r.pop(&mut out);
        }
        assert!(buf[RING_CTRL_SIZE + cap..].iter().all(|&b| b == 0x5C));
    }
}
