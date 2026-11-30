//! Typed view of a mapped section: the slot table and the per-slot rings.
//!
//! Pure: only atomics and raw memory of the mapping, no OS calls, so both the host and the
//! driver can use it and it can be tested on plain buffers.
//!
//! Ownership rules:
//! - A slot is claimed with [`Section::claim`] (CAS free -> claimed). Its pid and creation time
//!   are stored so the host can detect a dead owner.
//! - Only the claim holder may set its flags or use its rings ([`Section::validate_claim`]
//!   checks epoch, state and generation on every call).
//! - Every release (explicit, or a forced free by the host) bumps the slot generation with a
//!   compare-and-swap, so a stale holder cannot free a newer claim.
//! - Records carry the generation of the claim that wrote them (`tag_sequence`). Readers discard
//!   records whose generation is not the current one, so a released slot never needs its rings
//!   reset: leftovers from an older claim are simply ignored when they are read.
//! - Each ring has exactly one producer and one consumer: `h2d` (host writes, client reads),
//!   `d2h` (client writes, host reads).

use crate::header::*;
use crate::ring::{PopError, PushError, Record, Ring};
use core::sync::atomic::{
    AtomicU32, AtomicU64,
    Ordering::{AcqRel, Acquire, Release},
};

/// A claim on one slot. Valid only while the section's epoch and the slot's generation still match.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SlotId {
    pub index: usize,
    pub generation: u32,
    pub epoch: u64,
}

/// Snapshot of one slot entry.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SlotInfo {
    pub state: u32,
    pub flags: u32,
    pub pid: u32,
    pub created: u64,
    pub generation: u32,
}

impl SlotInfo {
    pub fn claimed(&self) -> bool {
        self.state == SLOT_STATE_CLAIMED
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SlotError {
    /// Index outside `0..MAX_SLOTS`.
    BadIndex,
    /// The slot is free.
    NotClaimed,
    /// Epoch changed (host restarted or stopped), or the slot was released and claimed again.
    StaleClaim,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ClientError {
    Slot(SlotError),
    Push(PushError),
    Pop(PopError),
}

/// Sequence value for a record written under `generation` (high 32 bits) with counter `seq`.
pub const fn tag_sequence(generation: u32, seq: u32) -> u64 {
    ((generation as u64) << 32) | seq as u64
}

/// Generation a record was written under.
pub const fn sequence_generation(sequence: u64) -> u32 {
    (sequence >> 32) as u32
}

/// Handle to a mapped section. Copies share the same memory.
#[derive(Clone, Copy, Debug)]
pub struct Section {
    base: *mut u8,
    len: usize,
}

// SAFETY: all shared fields are atomics; ring cursors follow the single-producer/single-consumer
// protocol documented on `Ring`. The raw pointer only refers to the mapping, which the owner keeps
// alive for as long as any copy is used.
unsafe impl Send for Section {}
// SAFETY: as for `Send`.
unsafe impl Sync for Section {}

impl Section {
    /// Wraps a mapping after checking its header layout (not the epoch).
    ///
    /// # Safety
    /// `base` must be valid for reads and writes of `len` bytes for as long as any copy of the
    /// returned `Section` is used, and must be 8-byte aligned.
    pub unsafe fn from_raw(base: *mut u8, len: usize) -> Result<Section, HeaderError> {
        if base.is_null() || (base as usize) % 8 != 0 || len < HEADER_SIZE {
            return Err(HeaderError::BadLayout);
        }
        // SAFETY: `len >= HEADER_SIZE` and `base` is valid for `len` bytes (caller contract).
        let bytes = unsafe { core::slice::from_raw_parts(base as *const u8, HEADER_SIZE) };
        let header = Header::decode(bytes)?;
        header.validate_layout(len)?;
        Ok(Section { base, len })
    }

    /// Size of the mapping this view was created with.
    pub fn len(&self) -> usize {
        self.len
    }

    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    fn atomic_u32(&self, off: usize) -> &AtomicU32 {
        debug_assert!(off % 4 == 0 && off + 4 <= self.len);
        // SAFETY: `off` is a constant, 4-aligned offset inside SECTION_SIZE <= len (checked by
        // `from_raw`); `base` is 8-aligned; the memory outlives `self` by the `from_raw` contract.
        unsafe { &*(self.base.add(off) as *const AtomicU32) }
    }

    fn atomic_u64(&self, off: usize) -> &AtomicU64 {
        debug_assert!(off % 8 == 0 && off + 8 <= self.len);
        // SAFETY: as for `atomic_u32`, with an 8-aligned offset.
        unsafe { &*(self.base.add(off) as *const AtomicU64) }
    }

    /// Decodes the header as it is now in the mapping.
    pub fn header(&self) -> Result<Header, HeaderError> {
        // SAFETY: `len >= SECTION_SIZE >= HEADER_SIZE` (checked by `from_raw`).
        let bytes = unsafe { core::slice::from_raw_parts(self.base as *const u8, HEADER_SIZE) };
        Header::decode(bytes)
    }

    pub fn heartbeat(&self) -> &AtomicU64 {
        self.atomic_u64(OFF_HEARTBEAT)
    }

    /// Current epoch (0 once the host has stopped).
    pub fn epoch(&self) -> u64 {
        self.atomic_u64(OFF_EPOCH).load(Acquire)
    }

    /// Host only: keeps the epoch in `last_epoch` and zeroes it, so re-validating clients fail
    /// closed and the next start can pick a greater epoch.
    pub fn retire_epoch(&self) {
        let e = self.epoch();
        self.atomic_u64(OFF_LAST_EPOCH).store(e, Release);
        self.atomic_u64(OFF_EPOCH).store(0, Release);
    }

    /// Snapshot of slot `index`, or `None` if out of range.
    pub fn slot_info(&self, index: usize) -> Option<SlotInfo> {
        let off = slot_entry_off(index)?;
        Some(SlotInfo {
            state: self.atomic_u32(off + SLOT_STATE).load(Acquire),
            flags: self.atomic_u32(off + SLOT_FLAGS).load(Acquire),
            pid: self.atomic_u32(off + SLOT_PID).load(Acquire),
            created: self.atomic_u64(off + SLOT_CREATED).load(Acquire),
            generation: self.atomic_u32(off + SLOT_GEN).load(Acquire),
        })
    }

    /// Claims the first free slot for process `pid` (creation time `created`). Returns `None` if
    /// every slot is taken, if `pid` is 0, or if the section has no live epoch.
    pub fn claim(&self, pid: u32, created: u64) -> Option<SlotId> {
        if pid == 0 {
            return None;
        }
        let epoch = self.epoch();
        if epoch == 0 {
            return None;
        }
        for index in 0..MAX_SLOTS {
            let off = slot_entry_off(index)?;
            let state = self.atomic_u32(off + SLOT_STATE);
            if state.compare_exchange(SLOT_STATE_FREE, SLOT_STATE_CLAIMED, AcqRel, Acquire).is_ok() {
                // Until pid is published the janitor sees pid 0 and leaves the slot alone.
                self.atomic_u32(off + SLOT_PID).store(pid, Release);
                self.atomic_u64(off + SLOT_CREATED).store(created, Release);
                self.atomic_u32(off + SLOT_FLAGS).store(0, Release);
                let generation = self.atomic_u32(off + SLOT_GEN).load(Acquire);
                return Some(SlotId { index, generation, epoch });
            }
        }
        None
    }

    /// Checks that `id` is still the live claim: same epoch, slot claimed, same generation.
    pub fn validate_claim(&self, id: &SlotId) -> Result<(), SlotError> {
        let off = slot_entry_off(id.index).ok_or(SlotError::BadIndex)?;
        let epoch = self.epoch();
        if epoch == 0 || id.epoch != epoch {
            return Err(SlotError::StaleClaim);
        }
        if self.atomic_u32(off + SLOT_STATE).load(Acquire) != SLOT_STATE_CLAIMED {
            return Err(SlotError::NotClaimed);
        }
        if self.atomic_u32(off + SLOT_GEN).load(Acquire) != id.generation {
            return Err(SlotError::StaleClaim);
        }
        Ok(())
    }

    /// Sets the INPUT_OPEN / OUTPUT_OPEN flags of a claim.
    pub fn set_flags(&self, id: &SlotId, flags: u32) -> Result<(), SlotError> {
        self.validate_claim(id)?;
        let off = slot_entry_off(id.index).ok_or(SlotError::BadIndex)?;
        self.atomic_u32(off + SLOT_FLAGS).store(flags & (FLAG_INPUT_OPEN | FLAG_OUTPUT_OPEN), Release);
        Ok(())
    }

    /// Releases a claim. Returns `false` if it was already stale.
    pub fn release(&self, id: &SlotId) -> bool {
        let epoch = self.epoch();
        if epoch == 0 || id.epoch != epoch {
            return false;
        }
        self.free_slot(id.index, id.generation)
    }

    /// Frees slot `index` if it is claimed under generation `expected_generation`. The generation
    /// is advanced with a compare-and-swap, so of two racing releasers exactly one succeeds.
    /// Used by a janitor (dead owner) and by the host (protocol violation). Returns `true` if this
    /// call freed the slot.
    pub fn free_slot(&self, index: usize, expected_generation: u32) -> bool {
        let Some(off) = slot_entry_off(index) else {
            return false;
        };
        let state = self.atomic_u32(off + SLOT_STATE);
        if state.load(Acquire) != SLOT_STATE_CLAIMED {
            return false;
        }
        let gen = self.atomic_u32(off + SLOT_GEN);
        if gen
            .compare_exchange(expected_generation, expected_generation.wrapping_add(1), AcqRel, Acquire)
            .is_err()
        {
            return false;
        }
        // The generation has moved on, so no holder of the old claim can change this entry.
        self.atomic_u32(off + SLOT_PID).store(0, Release);
        self.atomic_u64(off + SLOT_CREATED).store(0, Release);
        self.atomic_u32(off + SLOT_FLAGS).store(0, Release);
        state.store(SLOT_STATE_FREE, Release);
        true
    }

    /// Host -> client ring of slot `index` (host is the producer, the claim holder the consumer).
    pub fn ring_h2d(&self, index: usize) -> Option<Ring> {
        let off = h2d_ring_off(index)?;
        // SAFETY: `off + RING_LEN <= SECTION_SIZE <= self.len` (layout checked by `from_raw`), and
        // `off` is a multiple of 8, so the region is 8-aligned and inside the mapping.
        unsafe { Ring::from_raw(self.base.add(off), RING_LEN) }
    }

    /// Client -> host ring of slot `index` (claim holder is the producer, host the consumer).
    pub fn ring_d2h(&self, index: usize) -> Option<Ring> {
        let off = d2h_ring_off(index)?;
        // SAFETY: as for `ring_h2d`.
        unsafe { Ring::from_raw(self.base.add(off), RING_LEN) }
    }

    /// Client: writes one record into the claim's d2h ring, tagged with the claim's generation.
    pub fn client_push(
        &self,
        id: &SlotId,
        kind: u16,
        flags: u16,
        seq: u32,
        payload: &[u8],
    ) -> Result<(), ClientError> {
        self.validate_claim(id).map_err(ClientError::Slot)?;
        let ring = self.ring_d2h(id.index).ok_or(ClientError::Slot(SlotError::BadIndex))?;
        ring.push(kind, flags, tag_sequence(id.generation, seq), payload).map_err(ClientError::Push)
    }

    /// Client: takes the next record of the claim's h2d ring. Records written under another
    /// generation are discarded. Returns `Ok(None)` when the ring is empty.
    pub fn client_pop(&self, id: &SlotId, buf: &mut [u8]) -> Result<Option<Record>, ClientError> {
        let ring = self.ring_h2d(id.index).ok_or(ClientError::Slot(SlotError::BadIndex))?;
        loop {
            self.validate_claim(id).map_err(ClientError::Slot)?;
            match ring.pop(buf) {
                Ok(None) => return Ok(None),
                Ok(Some(rec)) => {
                    self.validate_claim(id).map_err(ClientError::Slot)?;
                    if sequence_generation(rec.sequence) == id.generation {
                        return Ok(Some(rec));
                    }
                    // Left over from an earlier claim of this slot: drop it and keep reading.
                }
                Err(e) => return Err(ClientError::Pop(e)),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testutil::Aligned;
    use std::sync::Arc;
    use std::vec::Vec;

    const EPOCH: u64 = 7;

    fn fresh(buf: &mut Aligned) -> Section {
        let h = Header::new(EPOCH, 0);
        // SAFETY: `buf` is a live 8-aligned buffer of SECTION_SIZE bytes, exclusively ours here.
        unsafe { init_region(buf.as_mut_ptr(), SECTION_SIZE, &h) }.unwrap();
        // SAFETY: `buf` outlives every use of the returned view inside each test.
        unsafe { Section::from_raw(buf.as_mut_ptr(), SECTION_SIZE) }.unwrap()
    }

    #[test]
    fn fresh_section_has_eight_free_slots() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        for i in 0..MAX_SLOTS {
            let info = s.slot_info(i).unwrap();
            assert_eq!(info, SlotInfo::default());
        }
        assert!(s.slot_info(MAX_SLOTS).is_none());
        assert!(s.ring_h2d(MAX_SLOTS).is_none());
        assert!(s.ring_d2h(MAX_SLOTS).is_none());
    }

    #[test]
    fn claim_gives_eight_distinct_slots_and_the_ninth_fails() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let ids: Vec<SlotId> = (0..MAX_SLOTS).map(|n| s.claim(100 + n as u32, 9).unwrap()).collect();
        let mut idx: Vec<usize> = ids.iter().map(|i| i.index).collect();
        idx.sort_unstable();
        assert_eq!(idx, (0..MAX_SLOTS).collect::<Vec<_>>());
        assert!(s.claim(999, 9).is_none(), "9th claim must fail");
        for id in &ids {
            let pid = s.slot_info(id.index).unwrap().pid;
            assert_eq!(pid, 100 + (ids.iter().position(|x| x == id).unwrap() as u32));
        }
    }

    #[test]
    fn claim_rejects_pid_zero_and_dead_epoch() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        assert!(s.claim(0, 1).is_none());
        s.retire_epoch();
        assert!(s.claim(5, 1).is_none());
    }

    #[test]
    fn release_frees_bumps_generation_and_reclaim_gets_the_same_slot() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let a = s.claim(42, 1).unwrap();
        assert_eq!(a.generation, 0);
        assert!(s.release(&a));
        let info = s.slot_info(a.index).unwrap();
        assert_eq!((info.state, info.pid, info.generation), (SLOT_STATE_FREE, 0, 1));
        // The old claim is now stale and cannot release again or set flags.
        assert!(!s.release(&a));
        assert!(s.set_flags(&a, FLAG_INPUT_OPEN).is_err());
        let b = s.claim(43, 2).unwrap();
        assert_eq!((b.index, b.generation), (a.index, 1));
        assert!(s.validate_claim(&a).is_err());
        assert!(s.validate_claim(&b).is_ok());
    }

    #[test]
    fn flags_are_per_claim_and_masked() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let id = s.claim(9, 1).unwrap();
        s.set_flags(&id, FLAG_INPUT_OPEN | FLAG_OUTPUT_OPEN | 0x80).unwrap();
        assert_eq!(s.slot_info(id.index).unwrap().flags, FLAG_INPUT_OPEN | FLAG_OUTPUT_OPEN);
    }

    #[test]
    fn epoch_change_makes_every_old_claim_stale() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let id = s.claim(9, 1).unwrap();
        s.retire_epoch();
        assert_eq!(s.validate_claim(&id), Err(SlotError::StaleClaim));
        assert!(!s.release(&id));
        // Re-initialise with a new epoch (what a restart does): old claim still stale.
        let h = Header::new(EPOCH + 1, s.header().unwrap().last_epoch);
        // SAFETY: buf is live and exclusively ours in this test.
        unsafe { init_region(buf.as_mut_ptr(), SECTION_SIZE, &h) }.unwrap();
        let s2 = unsafe { Section::from_raw(buf.as_mut_ptr(), SECTION_SIZE) }.unwrap();
        assert_eq!(s2.validate_claim(&id), Err(SlotError::StaleClaim));
        assert!(s2.claim(9, 1).is_some(), "re-claim after restart works");
    }

    #[test]
    fn free_slot_with_wrong_generation_does_nothing() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let id = s.claim(9, 1).unwrap();
        assert!(!s.free_slot(id.index, id.generation + 1));
        assert!(s.slot_info(id.index).unwrap().claimed());
        assert!(s.free_slot(id.index, id.generation));
        assert!(!s.free_slot(id.index, id.generation), "already free");
    }

    #[test]
    fn rings_are_independent_per_slot() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let a = s.claim(1, 1).unwrap();
        let b = s.claim(2, 1).unwrap();
        // Host writes only into a's h2d ring.
        s.ring_h2d(a.index).unwrap().push(KIND_SHORT, 0, tag_sequence(a.generation, 1), &[1, 2, 3]).unwrap();
        let mut out = [0u8; 16];
        assert_eq!(s.client_pop(&b, &mut out), Ok(None));
        let r = s.client_pop(&a, &mut out).unwrap().unwrap();
        assert_eq!((r.len, &out[..3]), (3, &[1u8, 2, 3][..]));
        // Client b writes into its own d2h ring only.
        s.client_push(&b, KIND_SHORT, 0, 5, &[9]).unwrap();
        assert!(s.ring_d2h(a.index).unwrap().pop(&mut out).unwrap().is_none());
        assert!(s.ring_d2h(b.index).unwrap().pop(&mut out).unwrap().is_some());
    }

    #[test]
    fn stale_generation_records_are_discarded_not_delivered() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let old = s.claim(1, 1).unwrap();
        // Host wrote a record for the old claim and nobody read it.
        s.ring_h2d(old.index).unwrap().push(KIND_SHORT, 0, tag_sequence(old.generation, 1), &[0xAA]).unwrap();
        assert!(s.release(&old));
        let new = s.claim(2, 1).unwrap();
        s.ring_h2d(new.index).unwrap().push(KIND_SHORT, 0, tag_sequence(new.generation, 2), &[0xBB]).unwrap();
        let mut out = [0u8; 4];
        let r = s.client_pop(&new, &mut out).unwrap().unwrap();
        assert_eq!((r.sequence, out[0]), (tag_sequence(new.generation, 2), 0xBB));
        assert_eq!(s.client_pop(&new, &mut out), Ok(None));
    }

    #[test]
    fn full_size_record_round_trip_per_slot_both_directions() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let id = s.claim(1, 1).unwrap();
        let payload: Vec<u8> = (0..MAX_MESSAGE).map(|i| (i * 13 % 251) as u8).collect();
        s.ring_h2d(id.index).unwrap().push(KIND_SYSEX, 0, tag_sequence(id.generation, 1), &payload).unwrap();
        let mut out = std::vec![0u8; MAX_MESSAGE];
        let r = s.client_pop(&id, &mut out).unwrap().unwrap();
        assert_eq!(r.len, MAX_MESSAGE);
        assert_eq!(out, payload);
        s.client_push(&id, KIND_SYSEX, 0, 2, &payload).unwrap();
        let r = s.ring_d2h(id.index).unwrap().pop(&mut out).unwrap().unwrap();
        assert_eq!((r.len, r.sequence), (MAX_MESSAGE, tag_sequence(id.generation, 2)));
        assert_eq!(out, payload);
    }

    #[test]
    fn client_ops_refuse_stale_claims() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = fresh(&mut buf);
        let id = s.claim(1, 1).unwrap();
        s.retire_epoch();
        assert_eq!(s.client_push(&id, KIND_SHORT, 0, 1, &[1]), Err(ClientError::Slot(SlotError::StaleClaim)));
        let mut out = [0u8; 4];
        assert_eq!(s.client_pop(&id, &mut out), Err(ClientError::Slot(SlotError::StaleClaim)));
    }

    #[test]
    fn from_raw_rejects_bad_sections() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        fresh(&mut buf);
        // SAFETY: only the checks run; no view is used.
        unsafe {
            assert!(Section::from_raw(buf.as_mut_ptr().add(4), SECTION_SIZE - 4).is_err(), "unaligned");
            assert!(Section::from_raw(buf.as_mut_ptr(), SECTION_SIZE - 8).is_err(), "too small");
            assert!(Section::from_raw(buf.as_mut_ptr(), 10).is_err());
        }
        buf[OFF_SLOT_COUNT] = 9;
        // SAFETY: as above.
        assert!(unsafe { Section::from_raw(buf.as_mut_ptr(), SECTION_SIZE) }.is_err(), "bad slot table");
    }

    #[test]
    fn concurrent_claims_never_hand_out_the_same_slot() {
        let mut buf = Aligned::zeroed(SECTION_SIZE);
        let s = Arc::new(fresh(&mut buf));
        let mut handles = Vec::new();
        for n in 0..16u32 {
            let s = Arc::clone(&s);
            handles.push(std::thread::spawn(move || s.claim(1000 + n, 1)));
        }
        let got: Vec<SlotId> = handles.into_iter().filter_map(|h| h.join().unwrap()).collect();
        assert_eq!(got.len(), MAX_SLOTS);
        let mut idx: Vec<usize> = got.iter().map(|i| i.index).collect();
        idx.sort_unstable();
        idx.dedup();
        assert_eq!(idx.len(), MAX_SLOTS);
    }
}
