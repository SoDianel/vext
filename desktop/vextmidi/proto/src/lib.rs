//! VEXT virtual MIDI: private wire format shared by the driver DLL and the host.
//!
//! Pure core: no dependencies, no OS calls. The `std` feature (default) only affects tests.
//! Shared-memory layout is described in [`header`]; slot table and per-slot rings in [`section`];
//! the SPSC record ring is [`ring::Ring`].

#![cfg_attr(not(feature = "std"), no_std)]
#![deny(unsafe_op_in_unsafe_fn)]
#![deny(clippy::undocumented_unsafe_blocks)]

#[cfg(test)]
extern crate std;

pub mod crc;
pub mod header;
pub mod ring;
pub mod section;
#[cfg(test)]
pub(crate) mod testutil;

pub use crc::{crc32, crc32_update};
pub use header::{
    h2d_event_name, heartbeat, init_region, Header, HeaderError, FLAG_INPUT_OPEN, FLAG_OUTPUT_OPEN,
    HEADER_SIZE, KIND_CONTROL, KIND_SHORT, KIND_SYSEX, MAGIC, MAX_MESSAGE, MAX_SLOTS, MAX_SYSEX_LOGICAL,
    NAME_D2H, NAME_H2D, NAME_HOST_MUTEX, NAME_SECTION, NAME_SHUTDOWN, PROTO_VERSION, RING_CTRL_SIZE,
    RING_DATA_CAPACITY, RING_LEN, SECTION_SIZE,
};
pub use ring::{record_size, PopError, PushError, Record, Ring};
pub use section::{sequence_generation, tag_sequence, ClientError, Section, SlotError, SlotId, SlotInfo};
