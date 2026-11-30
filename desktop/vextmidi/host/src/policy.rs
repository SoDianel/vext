//! Host policy: rate limiting, request authorization and fault/mute counters.
//!
//! Pure Rust with no OS calls. Every time-dependent method takes `now_ms` explicitly (monotonic
//! milliseconds from a [`Clock`]), so tests drive time with [`FakeClock`].

use core::cell::Cell;
use vextmidi_proto::MAX_SYSEX_LOGICAL;

/// Messages per second allowed by the rate limiter.
pub const MAX_MESSAGES_PER_SEC: u64 = 2000;
/// Bytes per second allowed by the rate limiter.
pub const MAX_BYTES_PER_SEC: u64 = 262_144;
/// Lifetime of an authorization, in milliseconds.
pub const AUTH_TTL_MS: u64 = 30_000;
/// Maximum number of authorizations pending at once.
pub const MAX_PENDING_AUTH: usize = 32;
/// Length of a request identifier (lowercase hex characters).
pub const REQUEST_ID_LEN: usize = 32;

/// Monotonic millisecond clock. Implemented by the host with `Instant`, by tests with [`FakeClock`].
pub trait Clock {
    fn now_ms(&self) -> u64;
}

/// Test clock whose time only moves when told to.
#[derive(Debug, Default)]
pub struct FakeClock {
    now: Cell<u64>,
}

impl FakeClock {
    pub fn new(start_ms: u64) -> FakeClock {
        FakeClock { now: Cell::new(start_ms) }
    }
    pub fn advance(&self, ms: u64) {
        self.now.set(self.now.get() + ms);
    }
    pub fn set(&self, ms: u64) {
        self.now.set(ms);
    }
}

impl Clock for FakeClock {
    fn now_ms(&self) -> u64 {
        self.now.get()
    }
}

/// Units: one message costs `UNITS_PER_MESSAGE` units, one byte costs `UNITS_PER_BYTE` units.
/// A bucket refills `rate_per_sec` units per millisecond, so a full second at the rate refills
/// exactly `rate_per_sec * 1000` units, i.e. `rate_per_sec` items. Integer arithmetic only.
const UNITS_PER_ITEM: u64 = 1000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RateLimited;

#[derive(Debug)]
struct Bucket {
    rate_per_sec: u64,
    capacity: u64,
    level: u64,
    last_ms: u64,
}

impl Bucket {
    fn new(rate_per_sec: u64, now_ms: u64) -> Bucket {
        let capacity = rate_per_sec * UNITS_PER_ITEM;
        Bucket { rate_per_sec, capacity, level: capacity, last_ms: now_ms }
    }

    fn refill(&mut self, now_ms: u64) {
        // A clock that does not advance (or goes backwards) refills nothing and never panics;
        // the reference point stays at the latest time seen.
        if now_ms <= self.last_ms {
            return;
        }
        let elapsed = now_ms - self.last_ms;
        self.last_ms = now_ms;
        self.level = core::cmp::min(self.capacity, self.level.saturating_add(elapsed.saturating_mul(self.rate_per_sec)));
    }
}

/// Token buckets for messages/s and bytes/s. Both must allow a message for it to pass; a refused
/// message consumes nothing.
#[derive(Debug)]
pub struct RateLimiter {
    messages: Bucket,
    bytes: Bucket,
}

impl RateLimiter {
    pub fn new(now_ms: u64) -> RateLimiter {
        RateLimiter {
            messages: Bucket::new(MAX_MESSAGES_PER_SEC, now_ms),
            bytes: Bucket::new(MAX_BYTES_PER_SEC, now_ms),
        }
    }

    /// Charges one message of `bytes` bytes at time `now_ms`.
    pub fn charge(&mut self, now_ms: u64, bytes: usize) -> Result<(), RateLimited> {
        self.messages.refill(now_ms);
        self.bytes.refill(now_ms);
        let msg_cost = UNITS_PER_ITEM;
        let byte_cost = (bytes as u64).saturating_mul(UNITS_PER_ITEM);
        if self.messages.level < msg_cost || self.bytes.level < byte_cost {
            return Err(RateLimited);
        }
        self.messages.level -= msg_cost;
        self.bytes.level -= byte_cost;
        Ok(())
    }

    /// Current whole-message allowance (for diagnostics).
    pub fn available_messages(&mut self, now_ms: u64) -> u64 {
        self.messages.refill(now_ms);
        self.messages.level / UNITS_PER_ITEM
    }
}

/// Logical SysEx length check (the host's limit, not the transport's).
pub fn sysex_len_ok(len: usize) -> bool {
    len <= MAX_SYSEX_LOGICAL
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AuthError {
    /// The id is not exactly 32 lowercase hex characters.
    Malformed,
    /// Too many pending authorizations (after expired ones are dropped).
    Full,
    /// Unknown, already consumed, revoked or expired.
    NotAuthorized,
}

#[derive(Clone, Copy, Debug)]
struct Pending {
    id: [u8; REQUEST_ID_LEN],
    expires_ms: u64,
}

/// One-shot authorizations keyed by an exact request id. Ids are never logged or returned.
#[derive(Debug, Default)]
pub struct Authorizations {
    pending: [Option<Pending>; MAX_PENDING_AUTH],
}

/// Validates the exact request id format: 32 bytes, each `0-9` or `a-f`.
pub fn validate_request_id(id: &[u8]) -> Result<[u8; REQUEST_ID_LEN], AuthError> {
    if id.len() != REQUEST_ID_LEN {
        return Err(AuthError::Malformed);
    }
    if !id.iter().all(|&c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c)) {
        return Err(AuthError::Malformed);
    }
    let mut out = [0u8; REQUEST_ID_LEN];
    out.copy_from_slice(id);
    Ok(out)
}

impl Authorizations {
    pub fn new() -> Authorizations {
        Authorizations::default()
    }

    fn prune(&mut self, now_ms: u64) {
        for slot in self.pending.iter_mut() {
            if let Some(p) = slot {
                if now_ms >= p.expires_ms {
                    *slot = None;
                }
            }
        }
    }

    /// Grants one request id for `AUTH_TTL_MS`. Authorizing an id that is already pending
    /// refreshes its expiry instead of consuming a second slot.
    pub fn authorize(&mut self, now_ms: u64, id: &[u8]) -> Result<(), AuthError> {
        let id = validate_request_id(id)?;
        self.prune(now_ms);
        let expires_ms = now_ms.saturating_add(AUTH_TTL_MS);
        if let Some(p) = self.pending.iter_mut().flatten().find(|p| p.id == id) {
            p.expires_ms = expires_ms;
            return Ok(());
        }
        match self.pending.iter_mut().find(|s| s.is_none()) {
            Some(slot) => {
                *slot = Some(Pending { id, expires_ms });
                Ok(())
            }
            None => Err(AuthError::Full),
        }
    }

    /// Withdraws an authorization. Returns `true` if it was pending.
    pub fn revoke(&mut self, id: &[u8]) -> bool {
        let Ok(id) = validate_request_id(id) else {
            return false;
        };
        for slot in self.pending.iter_mut() {
            if slot.as_ref().is_some_and(|p| p.id == id) {
                *slot = None;
                return true;
            }
        }
        false
    }

    /// Spends an authorization. Succeeds at most once per `authorize`.
    pub fn consume(&mut self, now_ms: u64, id: &[u8]) -> Result<(), AuthError> {
        let id = validate_request_id(id)?;
        self.prune(now_ms);
        for slot in self.pending.iter_mut() {
            if slot.as_ref().is_some_and(|p| p.id == id) {
                *slot = None;
                return Ok(());
            }
        }
        Err(AuthError::NotAuthorized)
    }

    pub fn pending_count(&mut self, now_ms: u64) -> usize {
        self.prune(now_ms);
        self.pending.iter().filter(|s| s.is_some()).count()
    }
}

/// Counters the host keeps for diagnostics and the stats JSON. Saturating, never reset by the
/// policy itself (the host resets them on `start`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Counters {
    /// Messages accepted from the driver (driver -> host).
    pub received: u64,
    /// Messages delivered to the driver (host -> driver).
    pub sent: u64,
    /// Messages dropped by the rate limiter.
    pub rate_limited: u64,
    /// Messages dropped because they were over the SysEx limit.
    pub oversize: u64,
    /// Requests refused for lack of a valid authorization.
    pub unauthorized: u64,
    /// Records dropped for CRC/bounds problems.
    pub corrupt: u64,
    /// Messages dropped while the port was muted.
    pub muted: u64,
    /// Ring-full events on send (the host could not queue the message).
    pub queue_full: u64,
    /// Driver control records (WinMM reset and similar). Not MIDI: never returned to callers and
    /// never charged to the rate limiter.
    pub control: u64,
    /// Records with a kind the host does not know. Dropped, never returned.
    pub unknown_kind: u64,
    /// Zero-length MIDI records. Dropped, never returned.
    pub empty: u64,
}

impl Counters {
    pub fn bump(field: &mut u64) {
        *field = field.saturating_add(1);
    }

    /// Writes the counters as one ASCII JSON object into `buf`. Returns the number of bytes, or
    /// `None` if `buf` is too small (nothing partial is meant to be used by the caller then).
    pub fn write_json(&self, buf: &mut [u8]) -> Option<usize> {
        let mut w = JsonWriter { buf, pos: 0, ok: true };
        w.raw("{");
        let fields = self.fields();
        for (i, (name, value)) in fields.iter().enumerate() {
            if i > 0 {
                w.raw(",");
            }
            w.raw("\"");
            w.raw(name);
            w.raw("\":");
            w.num(*value);
        }
        w.raw("}");
        if w.ok { Some(w.pos) } else { None }
    }
}

struct JsonWriter<'a> {
    buf: &'a mut [u8],
    pos: usize,
    ok: bool,
}

impl JsonWriter<'_> {
    fn raw(&mut self, s: &str) {
        for &b in s.as_bytes() {
            if self.pos < self.buf.len() {
                self.buf[self.pos] = b;
                self.pos += 1;
            } else {
                self.ok = false;
            }
        }
    }

    fn num(&mut self, mut v: u64) {
        let mut digits = [0u8; 20];
        let mut n = 0;
        loop {
            digits[n] = b'0' + (v % 10) as u8;
            n += 1;
            v /= 10;
            if v == 0 {
                break;
            }
        }
        while n > 0 {
            n -= 1;
            let d = digits[n];
            if self.pos < self.buf.len() {
                self.buf[self.pos] = d;
                self.pos += 1;
            } else {
                self.ok = false;
            }
        }
    }
}

/// Per-slot figures reported in the stats JSON.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SlotStat {
    pub slot: usize,
    pub state: u32,
    pub pid: u32,
    pub flags: u32,
    pub dropped: u64,
    pub generation: u32,
}

impl Counters {
    fn fields(&self) -> [(&'static str, u64); 11] {
        [
            ("received", self.received),
            ("sent", self.sent),
            ("rate_limited", self.rate_limited),
            ("oversize", self.oversize),
            ("unauthorized", self.unauthorized),
            ("corrupt", self.corrupt),
            ("muted", self.muted),
            ("queue_full", self.queue_full),
            ("control", self.control),
            ("unknown_kind", self.unknown_kind),
            ("empty", self.empty),
        ]
    }

    /// The counters followed by a `slots` array: `{..., "slots":[{"slot":0,...},...]}`.
    /// Returns the byte count, or `None` if `buf` is too small.
    pub fn write_json_with_slots(&self, slots: &[SlotStat], buf: &mut [u8]) -> Option<usize> {
        let mut w = JsonWriter { buf, pos: 0, ok: true };
        w.raw("{");
        for (i, (name, value)) in self.fields().iter().enumerate() {
            if i > 0 {
                w.raw(",");
            }
            w.raw("\"");
            w.raw(name);
            w.raw("\":");
            w.num(*value);
        }
        w.raw(",\"slots\":[");
        for (i, s) in slots.iter().enumerate() {
            if i > 0 {
                w.raw(",");
            }
            w.raw("{\"slot\":");
            w.num(s.slot as u64);
            w.raw(",\"state\":");
            w.num(s.state as u64);
            w.raw(",\"pid\":");
            w.num(s.pid as u64);
            w.raw(",\"flags\":");
            w.num(s.flags as u64);
            w.raw(",\"dropped\":");
            w.num(s.dropped);
            w.raw(",\"generation\":");
            w.num(s.generation as u64);
            w.raw("}");
        }
        w.raw("]}");
        if w.ok { Some(w.pos) } else { None }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID_A: &[u8] = b"0123456789abcdef0123456789abcdef";
    const ID_B: &[u8] = b"fedcba9876543210fedcba9876543210";

    fn id_n(n: usize) -> [u8; 32] {
        let mut out = [b'0'; 32];
        let s = format!("{n:032x}");
        out.copy_from_slice(s.as_bytes());
        out
    }

    #[test]
    fn bucket_allows_a_full_second_burst_then_refuses() {
        let clock = FakeClock::new(1000);
        let mut rl = RateLimiter::new(clock.now_ms());
        let mut ok = 0;
        for _ in 0..3000 {
            if rl.charge(clock.now_ms(), 0).is_ok() {
                ok += 1;
            }
        }
        assert_eq!(ok, MAX_MESSAGES_PER_SEC as usize);
    }

    #[test]
    fn message_rate_refills_at_2000_per_second() {
        let clock = FakeClock::new(0);
        let mut rl = RateLimiter::new(0);
        for _ in 0..MAX_MESSAGES_PER_SEC {
            rl.charge(0, 0).unwrap();
        }
        assert_eq!(rl.charge(0, 0), Err(RateLimited));
        // 1 ms refills 2 messages.
        clock.advance(1);
        assert!(rl.charge(clock.now_ms(), 0).is_ok());
        assert!(rl.charge(clock.now_ms(), 0).is_ok());
        assert_eq!(rl.charge(clock.now_ms(), 0), Err(RateLimited));
        // 500 ms later: 1000 more.
        clock.advance(500);
        assert_eq!(rl.available_messages(clock.now_ms()), 1000);
    }

    #[test]
    fn byte_rate_limits_independently_of_message_count() {
        let mut rl = RateLimiter::new(0);
        // 262144 bytes available at once; 4 messages of 65536 bytes exhaust it.
        for _ in 0..4 {
            rl.charge(0, 65_536).unwrap();
        }
        assert_eq!(rl.charge(0, 1), Err(RateLimited));
        // Plenty of message allowance remains.
        assert_eq!(rl.available_messages(0), MAX_MESSAGES_PER_SEC - 4);
        // 250 ms refill 65536 bytes.
        assert!(rl.charge(250, 65_536).is_ok());
        assert_eq!(rl.charge(250, 1), Err(RateLimited));
    }

    #[test]
    fn refused_message_consumes_nothing() {
        let mut rl = RateLimiter::new(0);
        assert_eq!(rl.charge(0, MAX_BYTES_PER_SEC as usize + 1), Err(RateLimited));
        // The message bucket is untouched by the refusal.
        assert_eq!(rl.available_messages(0), MAX_MESSAGES_PER_SEC);
        // Full byte bucket still usable.
        rl.charge(0, MAX_BYTES_PER_SEC as usize).unwrap();
    }

    #[test]
    fn clock_going_backwards_refills_nothing_and_does_not_panic() {
        let mut rl = RateLimiter::new(10_000);
        for _ in 0..MAX_MESSAGES_PER_SEC {
            rl.charge(10_000, 0).unwrap();
        }
        assert_eq!(rl.charge(5_000, 0), Err(RateLimited));
        // Time returns to the high-water mark: no refill happened while going back.
        assert!(rl.charge(10_000, 0).is_err());
        assert!(rl.charge(10_001, 0).is_ok());
    }

    #[test]
    fn huge_gap_saturates_at_capacity() {
        let mut rl = RateLimiter::new(0);
        rl.charge(0, 0).unwrap();
        assert_eq!(rl.available_messages(u64::MAX / 2), MAX_MESSAGES_PER_SEC);
    }

    #[test]
    fn sysex_limit_is_60000_logical_bytes() {
        assert!(sysex_len_ok(0));
        assert!(sysex_len_ok(60_000));
        assert!(!sysex_len_ok(60_001));
    }

    #[test]
    fn request_id_must_be_exact_lowercase_hex() {
        assert!(validate_request_id(ID_A).is_ok());
        assert_eq!(validate_request_id(&ID_A[..31]), Err(AuthError::Malformed));
        assert_eq!(validate_request_id(&[ID_A, &b"0"[..]].concat()), Err(AuthError::Malformed));
        assert_eq!(validate_request_id(b"0123456789ABCDEF0123456789abcdef"), Err(AuthError::Malformed));
        assert_eq!(validate_request_id(b"0123456789abcdef0123456789abcdeg"), Err(AuthError::Malformed));
        assert_eq!(validate_request_id(b"0123456789abcdef0123456789abcde "), Err(AuthError::Malformed));
        assert_eq!(validate_request_id(&[]), Err(AuthError::Malformed));
    }

    #[test]
    fn authorization_is_one_shot() {
        let mut a = Authorizations::new();
        a.authorize(0, ID_A).unwrap();
        assert_eq!(a.consume(1, ID_A), Ok(()));
        assert_eq!(a.consume(2, ID_A), Err(AuthError::NotAuthorized));
    }

    #[test]
    fn consume_unknown_id_is_refused_and_leaves_others() {
        let mut a = Authorizations::new();
        a.authorize(0, ID_A).unwrap();
        assert_eq!(a.consume(0, ID_B), Err(AuthError::NotAuthorized));
        assert_eq!(a.pending_count(0), 1);
    }

    #[test]
    fn malformed_id_is_refused_by_every_operation() {
        let mut a = Authorizations::new();
        assert_eq!(a.authorize(0, b"short"), Err(AuthError::Malformed));
        assert_eq!(a.consume(0, b"short"), Err(AuthError::Malformed));
        assert!(!a.revoke(b"short"));
        assert_eq!(a.pending_count(0), 0);
    }

    #[test]
    fn authorization_expires_after_30_seconds() {
        let mut a = Authorizations::new();
        a.authorize(1_000, ID_A).unwrap();
        // One ms before expiry it still works.
        assert_eq!(a.consume(1_000 + AUTH_TTL_MS - 1, ID_A), Ok(()));
        a.authorize(1_000, ID_A).unwrap();
        // At exactly the TTL it is gone.
        assert_eq!(a.consume(1_000 + AUTH_TTL_MS, ID_A), Err(AuthError::NotAuthorized));
        assert_eq!(a.pending_count(1_000 + AUTH_TTL_MS), 0);
    }

    #[test]
    fn revoke_removes_pending_authorization() {
        let mut a = Authorizations::new();
        a.authorize(0, ID_A).unwrap();
        assert!(a.revoke(ID_A));
        assert!(!a.revoke(ID_A));
        assert_eq!(a.consume(0, ID_A), Err(AuthError::NotAuthorized));
    }

    #[test]
    fn at_most_32_pending_and_expired_slots_are_reused() {
        let mut a = Authorizations::new();
        for n in 0..MAX_PENDING_AUTH {
            a.authorize(0, &id_n(n)).unwrap();
        }
        assert_eq!(a.pending_count(0), 32);
        assert_eq!(a.authorize(0, &id_n(100)), Err(AuthError::Full));
        // Once the earlier ones expire, room is available again.
        a.authorize(AUTH_TTL_MS, &id_n(100)).unwrap();
        assert_eq!(a.pending_count(AUTH_TTL_MS), 1);
    }

    #[test]
    fn reauthorizing_refreshes_without_taking_a_slot() {
        let mut a = Authorizations::new();
        for n in 0..MAX_PENDING_AUTH {
            a.authorize(0, &id_n(n)).unwrap();
        }
        // Same id again at t=20s: no Full error, expiry moves to t=50s.
        a.authorize(20_000, &id_n(0)).unwrap();
        assert_eq!(a.pending_count(20_000), MAX_PENDING_AUTH);
        assert_eq!(a.consume(45_000, &id_n(0)), Ok(()));
        // Other ids expired at 30 s.
        assert_eq!(a.pending_count(31_000), 0);
    }

    #[test]
    fn counters_saturate_and_serialise_to_json() {
        let mut c = Counters::default();
        c.rate_limited = u64::MAX;
        Counters::bump(&mut c.rate_limited);
        assert_eq!(c.rate_limited, u64::MAX);
        c.received = 12;
        let mut buf = [0u8; 512];
        let n = c.write_json(&mut buf).unwrap();
        let s = core::str::from_utf8(&buf[..n]).unwrap();
        assert_eq!(
            s,
            "{\"received\":12,\"sent\":0,\"rate_limited\":18446744073709551615,\"oversize\":0,\
\"unauthorized\":0,\"corrupt\":0,\"muted\":0,\"queue_full\":0,\"control\":0,\"unknown_kind\":0,\"empty\":0}"
        );
    }

    #[test]
    fn counters_json_refuses_small_buffer() {
        let c = Counters::default();
        let mut small = [0u8; 20];
        assert_eq!(c.write_json(&mut small), None);
        let mut exact = [0u8; 256];
        let n = c.write_json(&mut exact).unwrap();
        let mut just = vec![0u8; n];
        assert_eq!(c.write_json(&mut just), Some(n));
        let mut one_short = vec![0u8; n - 1];
        assert_eq!(c.write_json(&mut one_short), None);
    }
}
