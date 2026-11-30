//! VEXT virtual MIDI: the user-mode WinMM driver DLL (work package A3, real transport B1).
//!
//! Layers: `winmm` (ABI constants and structs), `transport` (the synchronous `Transport` trait),
//! `dispatch` (pure message logic, testable with `MockTransport`), `real` (the transport over
//! the host's shared section), `shm` (the Win32 calls and the section mapping), `worker` (the
//! input thread), `exports` (the three C entry points, the only place with raw pointers in the
//! message path).
#![deny(unsafe_op_in_unsafe_fn)]

pub mod dispatch;
pub mod exports;
pub mod real;
pub mod shm;
pub mod transport;
pub mod winmm;
mod worker;
