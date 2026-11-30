//! WinMM driver ABI: message ids, return codes and structures, declared by hand from the
//! Windows SDK headers (mmsystem.h, mmddk.h). Values were cross-checked against the
//! `windows` crate metadata (windows-0.62, Win32::Media); layouts are documented in the tests.
#![allow(dead_code)]

// ---- MMRESULT codes (mmsystem.h) ----
pub const MMSYSERR_NOERROR: u32 = 0;
pub const MMSYSERR_ERROR: u32 = 1;
pub const MMSYSERR_BADDEVICEID: u32 = 2;
pub const MMSYSERR_NOTENABLED: u32 = 3;
pub const MMSYSERR_ALLOCATED: u32 = 4;
pub const MMSYSERR_INVALHANDLE: u32 = 5;
pub const MMSYSERR_NODRIVER: u32 = 6;
pub const MMSYSERR_NOMEM: u32 = 7;
pub const MMSYSERR_NOTSUPPORTED: u32 = 8;
pub const MMSYSERR_BADERRNUM: u32 = 9;
pub const MMSYSERR_INVALFLAG: u32 = 10;
pub const MMSYSERR_INVALPARAM: u32 = 11;
pub const MIDIERR_UNPREPARED: u32 = 64;
pub const MIDIERR_STILLPLAYING: u32 = 65;
pub const MIDIERR_NODEVICE: u32 = 68;
pub const MIDIERR_BADOPENMODE: u32 = 70;

// ---- DriverProc messages (mmddk.h) ----
pub const DRV_LOAD: u32 = 1;
pub const DRV_ENABLE: u32 = 2;
pub const DRV_OPEN: u32 = 3;
pub const DRV_CLOSE: u32 = 4;
pub const DRV_DISABLE: u32 = 5;
pub const DRV_FREE: u32 = 6;
pub const DRV_CONFIGURE: u32 = 7;
pub const DRV_QUERYCONFIGURE: u32 = 8;
pub const DRV_INSTALL: u32 = 9;
pub const DRV_REMOVE: u32 = 10;
pub const DRV_EXITSESSION: u32 = 11;
pub const DRV_RESERVED: u32 = 0x0800;
pub const DRV_USER: u32 = 0x4000;

// DRVCNF_* results of DRV_CONFIGURE / DRV_INSTALL / DRV_REMOVE.
pub const DRVCNF_CANCEL: isize = 0;
pub const DRVCNF_OK: isize = 1;

// ---- midMessage / modMessage messages (mmddk.h) ----
pub const MODM_GETNUMDEVS: u32 = 1;
pub const MODM_GETDEVCAPS: u32 = 2;
pub const MODM_OPEN: u32 = 3;
pub const MODM_CLOSE: u32 = 4;
pub const MODM_PREPARE: u32 = 5;
pub const MODM_UNPREPARE: u32 = 6;
pub const MODM_DATA: u32 = 7;
pub const MODM_LONGDATA: u32 = 8;
pub const MODM_RESET: u32 = 9;

pub const MIDM_GETNUMDEVS: u32 = 53;
pub const MIDM_GETDEVCAPS: u32 = 54;
pub const MIDM_OPEN: u32 = 55;
pub const MIDM_CLOSE: u32 = 56;
pub const MIDM_PREPARE: u32 = 57;
pub const MIDM_UNPREPARE: u32 = 58;
pub const MIDM_ADDBUFFER: u32 = 59;
pub const MIDM_START: u32 = 60;
pub const MIDM_STOP: u32 = 61;
pub const MIDM_RESET: u32 = 62;

// ---- Callback messages delivered through DriverCallback (mmsystem.h) ----
pub const MIM_OPEN: u32 = 961;
pub const MIM_CLOSE: u32 = 962;
pub const MIM_DATA: u32 = 963;
pub const MIM_LONGDATA: u32 = 964;
pub const MIM_ERROR: u32 = 965;
pub const MIM_LONGERROR: u32 = 966;
pub const MOM_OPEN: u32 = 967;
pub const MOM_CLOSE: u32 = 968;
pub const MOM_DONE: u32 = 969;

// ---- MIDIHDR flags ----
pub const MHDR_DONE: u32 = 0x1;
pub const MHDR_PREPARED: u32 = 0x2;
pub const MHDR_INQUEUE: u32 = 0x4;

// ---- CALLBACK_* (fdwOpen) and DCB_* (DriverCallback dwFlags) ----
pub const CALLBACK_NULL: u32 = 0x0000_0000;
pub const CALLBACK_WINDOW: u32 = 0x0001_0000;
pub const CALLBACK_TASK: u32 = 0x0002_0000;
pub const CALLBACK_FUNCTION: u32 = 0x0003_0000;
pub const CALLBACK_EVENT: u32 = 0x0005_0000;
pub const CALLBACK_TYPEMASK: u32 = 0x0007_0000;

pub const DCB_NULL: u32 = 0;
pub const DCB_WINDOW: u32 = 1;
pub const DCB_TASK: u32 = 2;
pub const DCB_FUNCTION: u32 = 3;
pub const DCB_EVENT: u32 = 5;

/// Maps a CALLBACK_* type in fdwOpen to the DCB_* flags for DriverCallback.
/// Returns None for an unknown callback type.
pub fn dcb_flags_for_callback(fdw_open: u32) -> Option<u32> {
    match fdw_open & CALLBACK_TYPEMASK {
        CALLBACK_NULL => Some(DCB_NULL),
        CALLBACK_WINDOW => Some(DCB_WINDOW),
        CALLBACK_TASK => Some(DCB_TASK),
        CALLBACK_FUNCTION => Some(DCB_FUNCTION),
        CALLBACK_EVENT => Some(DCB_EVENT),
        _ => None,
    }
}

// ---- Structures ----

/// MIDIOUTCAPSW (mmsystem.h), natural alignment. 84 bytes on both x86 and x64.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct MidiOutCapsW {
    pub w_mid: u16,
    pub w_pid: u16,
    pub v_driver_version: u32,
    pub sz_pname: [u16; 32],
    pub w_technology: u16,
    pub w_voices: u16,
    pub w_notes: u16,
    pub w_channel_mask: u16,
    pub dw_support: u32,
}

/// MIDIINCAPSW (mmsystem.h), natural alignment. 76 bytes on both x86 and x64.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct MidiInCapsW {
    pub w_mid: u16,
    pub w_pid: u16,
    pub v_driver_version: u32,
    pub sz_pname: [u16; 32],
    pub dw_support: u32,
}

/// MIDIHDR (mmsystem.h). DWORD_PTR fields are pointer-sized, so the struct is 64 bytes on
/// x86 and 120 bytes on x64. `lp_data` is a pointer in client memory: never dereferenced
/// without bounds checks in the exports layer.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct MidiHdr {
    pub lp_data: *mut u8,
    pub dw_buffer_length: u32,
    pub dw_bytes_recorded: u32,
    pub dw_user: usize,
    pub dw_flags: u32,
    pub lp_next: *mut MidiHdr,
    pub reserved: usize,
    pub dw_offset: u32,
    pub dw_reserved: [usize; 8],
}

/// MIDIOPENDESC (mmddk.h), first fields only; the stream-id tail is not used by this driver.
/// Passed as dwParam1 of MODM_OPEN / MIDM_OPEN.
// ASSUMPTION: field order hMidi, dwCallback, dwInstance is taken from the DDK header as
// remembered and matches the windows-rs MIDIOPENDESC metadata; not verified against a live header.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct MidiOpenDesc {
    pub h_midi: usize,
    pub dw_callback: usize,
    pub dw_instance: usize,
    pub dn_dev_node: usize,
    pub c_ids: u32,
}

#[cfg(test)]
mod tests {
    use super::*;
    use core::mem::{offset_of, size_of};

    #[test]
    fn message_ids_match_the_sdk() {
        assert_eq!(MODM_GETNUMDEVS, 1);
        assert_eq!(MODM_GETDEVCAPS, 2);
        assert_eq!(MODM_OPEN, 3);
        assert_eq!(MODM_CLOSE, 4);
        assert_eq!(MODM_LONGDATA, 8);
        assert_eq!(MODM_RESET, 9);
        assert_eq!(MIDM_GETNUMDEVS, 53);
        assert_eq!(MIDM_RESET, 62);
        assert_eq!(MIM_DATA, 0x3C3);
        assert_eq!(MOM_DONE, 0x3C9);
        assert_eq!(MMSYSERR_NODRIVER, 6);
        assert_eq!(MHDR_DONE, 1);
    }

    #[test]
    fn caps_structs_have_documented_size() {
        // pname: 32 UTF-16 units at offset 8 in both caps structs.
        assert_eq!(offset_of!(MidiOutCapsW, sz_pname), 8);
        assert_eq!(offset_of!(MidiOutCapsW, dw_support), 80);
        assert_eq!(size_of::<MidiOutCapsW>(), 84);
        assert_eq!(offset_of!(MidiInCapsW, sz_pname), 8);
        assert_eq!(offset_of!(MidiInCapsW, dw_support), 72);
        assert_eq!(size_of::<MidiInCapsW>(), 76);
    }

    #[test]
    #[cfg(target_pointer_width = "64")]
    fn midihdr_layout_x64() {
        assert_eq!(offset_of!(MidiHdr, dw_buffer_length), 8);
        assert_eq!(offset_of!(MidiHdr, dw_user), 16);
        assert_eq!(offset_of!(MidiHdr, dw_flags), 24);
        assert_eq!(offset_of!(MidiHdr, lp_next), 32);
        assert_eq!(offset_of!(MidiHdr, reserved), 40);
        assert_eq!(offset_of!(MidiHdr, dw_offset), 48);
        assert_eq!(offset_of!(MidiHdr, dw_reserved), 56);
        assert_eq!(size_of::<MidiHdr>(), 120);
        assert_eq!(core::mem::align_of::<MidiHdr>(), 8);
    }

    #[test]
    #[cfg(target_pointer_width = "32")]
    fn midihdr_layout_x86() {
        assert_eq!(offset_of!(MidiHdr, dw_buffer_length), 4);
        assert_eq!(offset_of!(MidiHdr, dw_user), 12);
        assert_eq!(offset_of!(MidiHdr, dw_flags), 16);
        assert_eq!(offset_of!(MidiHdr, lp_next), 20);
        assert_eq!(offset_of!(MidiHdr, reserved), 24);
        assert_eq!(offset_of!(MidiHdr, dw_offset), 28);
        assert_eq!(offset_of!(MidiHdr, dw_reserved), 32);
        assert_eq!(size_of::<MidiHdr>(), 64);
    }

    #[test]
    #[cfg(target_pointer_width = "64")]
    fn midiopendesc_layout_x64() {
        assert_eq!(offset_of!(MidiOpenDesc, dw_callback), 8);
        assert_eq!(offset_of!(MidiOpenDesc, dw_instance), 16);
        assert_eq!(offset_of!(MidiOpenDesc, c_ids), 32);
    }

    #[test]
    #[cfg(target_pointer_width = "32")]
    fn midiopendesc_layout_x86() {
        assert_eq!(offset_of!(MidiOpenDesc, dw_callback), 4);
        assert_eq!(offset_of!(MidiOpenDesc, dw_instance), 8);
        assert_eq!(offset_of!(MidiOpenDesc, c_ids), 16);
    }

    #[test]
    fn callback_type_maps_to_dcb_flags() {
        assert_eq!(dcb_flags_for_callback(CALLBACK_FUNCTION), Some(DCB_FUNCTION));
        assert_eq!(dcb_flags_for_callback(CALLBACK_WINDOW), Some(DCB_WINDOW));
        assert_eq!(dcb_flags_for_callback(CALLBACK_EVENT), Some(DCB_EVENT));
        assert_eq!(dcb_flags_for_callback(CALLBACK_NULL), Some(DCB_NULL));
        assert_eq!(dcb_flags_for_callback(0x0006_0000), None);
    }
}
