//! VEXT virtual MIDI: host side. Owns the shared section, the policy (rate limits, request
//! authorization, counters) and the C ABI used from Python via ctypes.

#![deny(unsafe_op_in_unsafe_fn)]
#![deny(clippy::undocumented_unsafe_blocks)]

pub mod policy;

#[cfg(windows)]
pub mod win;
#[cfg(windows)]
pub use win::{Host, HostError, Received, RING_DATA_CAPACITY};
#[cfg(windows)]
pub mod ffi;
