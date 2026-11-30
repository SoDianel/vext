//! WinMM `Drivers32` slot selection (F4).
//!
//! WinMM reads `midi`, `midi1`, ... independently from the 64-bit and the
//! 32-bit registry view. The installer chooses the first free name in each view
//! independently, never renumbers or overwrites a foreign entry, and records
//! the chosen names so uninstall removes only those.

use std::path::Path;

use crate::error::{Error, ErrorCode, Result};
use crate::traits::{Context, RegKey, RegView};

/// `midi`, `midi1` .. `midi9`.
// ASSUMPTION: WinMM honours `midi`..`midi9`; the design says "assume midi1..midi9
// until measured" in the Phase 0 test. This constant is the single place to
// extend after that measurement.
pub const SLOT_NAMES: [&str; 10] = [
    "midi", "midi1", "midi2", "midi3", "midi4", "midi5", "midi6", "midi7", "midi8", "midi9",
];

pub fn slot_name(index: usize) -> Option<&'static str> {
    SLOT_NAMES.get(index).copied()
}

pub fn slot_index(name: &str) -> Option<usize> {
    SLOT_NAMES.iter().position(|candidate| *candidate == name)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecordedSlot {
    pub index: usize,
    /// Absolute DLL path the previous install wrote into this slot.
    pub old_path: std::path::PathBuf,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SlotChoice {
    pub index: usize,
    pub name: String,
    /// Existing value, when the slot is reused.
    pub previous: Option<String>,
    /// True when the slot already pointed at VEXT (old or new path).
    pub reused: bool,
}

/// First free slot in `view`, reusing the recorded VEXT slot when it still
/// points where VEXT left it. Foreign values are skipped, never overwritten.
pub fn choose_slot(
    ctx: &Context<'_>,
    view: RegView,
    expected_path: &Path,
    recorded: Option<&RecordedSlot>,
) -> Result<SlotChoice> {
    // Pass 1: an exact match for the path we are about to register. This keeps
    // a re-install idempotent even when an earlier slot happens to be free.
    for (index, name) in SLOT_NAMES.iter().enumerate() {
        if let Some(existing) = ctx.registry.read(RegKey::Drivers32, view, name)? {
            if path_eq(&existing, expected_path) {
                return Ok(SlotChoice {
                    index,
                    name: (*name).to_string(),
                    previous: Some(existing),
                    reused: true,
                });
            }
        }
    }

    // Pass 2: the slot the previous install recorded, if it still points at
    // VEXT's old DLL. Switching the value keeps WinMM device indices stable.
    if let Some(recorded) = recorded {
        if let Some(name) = slot_name(recorded.index) {
            if let Some(existing) = ctx.registry.read(RegKey::Drivers32, view, name)? {
                if path_eq(&existing, &recorded.old_path) {
                    return Ok(SlotChoice {
                        index: recorded.index,
                        name: name.to_string(),
                        previous: Some(existing),
                        reused: true,
                    });
                }
            }
        }
    }

    // Pass 3: first free slot. Foreign values are skipped, never overwritten.
    for (index, name) in SLOT_NAMES.iter().enumerate() {
        if ctx.registry.read(RegKey::Drivers32, view, name)?.is_none() {
            return Ok(SlotChoice {
                index,
                name: (*name).to_string(),
                previous: None,
                reused: false,
            });
        }
    }
    Err(Error::new(
        ErrorCode::SlotUnavailable,
        format!(
            "no free WinMM Drivers32 slot in the {} view (checked {})",
            view.label(),
            SLOT_NAMES.join(", ")
        ),
    ))
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SlotCheck {
    Ok,
    Missing,
    Conflict(String),
}

/// Read-only check used by `status`.
pub fn check_slot(
    ctx: &Context<'_>,
    view: RegView,
    index: usize,
    expected_path: &Path,
) -> Result<SlotCheck> {
    let name = slot_name(index).ok_or_else(|| {
        Error::new(
            ErrorCode::StateConflict,
            format!("recorded slot index {index} is outside the supported range"),
        )
    })?;
    match ctx.registry.read(RegKey::Drivers32, view, name)? {
        None => Ok(SlotCheck::Missing),
        Some(value) if path_eq(&value, expected_path) => Ok(SlotCheck::Ok),
        Some(value) => Ok(SlotCheck::Conflict(value)),
    }
}

/// Windows path comparison used only for our own absolute paths.
pub fn path_eq(a: &str, b: &Path) -> bool {
    normalize_path(a) == normalize_path(&b.to_string_lossy())
}

/// True when `value` is one of our DLL paths anywhere below `install_dir`
/// (used to recognise stale entries during `--force` uninstall).
pub fn is_our_dll_path(value: &str, install_dir: &Path) -> bool {
    let value = normalize_path(value);
    let dir = normalize_path(&install_dir.to_string_lossy());
    let Some(relative) = value.strip_prefix(&dir) else {
        return false;
    };
    if !relative.starts_with('\\') {
        return false;
    }
    let file = relative.rsplit('\\').next().unwrap_or("");
    file == "vextmidi64.dll" || file == "vextmidi32.dll"
}

fn normalize_path(value: &str) -> String {
    let trimmed = value.trim().trim_matches('"');
    finished_path(trimmed)
}

fn finished_path(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    let mut last_sep = false;
    for ch in value.chars() {
        let ch = if ch == '/' { '\\' } else { ch };
        if ch == '\\' {
            if last_sep || out.is_empty() {
                continue;
            }
            last_sep = true;
        } else {
            last_sep = false;
        }
        out.push(ch.to_ascii_lowercase());
    }
    while out.ends_with('\\') {
        out.pop();
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fake::FakeEnv;
    use std::path::PathBuf;

    fn path(name: &str) -> PathBuf {
        PathBuf::from(format!(r"C:\PF\VEXT MIDI\1.0.0\{name}"))
    }

    #[test]
    fn chooses_first_free_and_skips_foreign_entries() {
        let env = FakeEnv::new();
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi", "wdmaud.drv");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi1", "wdmaud2.drv");
        env.set_value(
            RegKey::Drivers32,
            RegView::Native64,
            "midi2",
            r"C:\Other\driver.dll",
        );
        let ctx = env.context();
        let choice = choose_slot(&ctx, RegView::Native64, &path("vextmidi64.dll"), None).unwrap();
        assert_eq!(choice.name, "midi3");
        assert_eq!(choice.index, 3);
        assert!(!choice.reused);
        assert_eq!(choice.previous, None);
    }

    #[test]
    fn independent_views_choose_independently() {
        let env = FakeEnv::new();
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi", "wdmaud.drv");
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi1", "wdmaud2.drv");
        env.set_value(RegKey::Drivers32, RegView::Wow32, "midi", "wdmaud.drv");
        let ctx = env.context();
        let a = choose_slot(&ctx, RegView::Native64, &path("vextmidi64.dll"), None).unwrap();
        let b = choose_slot(&ctx, RegView::Wow32, &path("vextmidi32.dll"), None).unwrap();
        assert_eq!(a.name, "midi2");
        assert_eq!(b.name, "midi1");
    }

    #[test]
    fn reuses_our_previous_slot_and_switches_path() {
        let env = FakeEnv::new();
        env.set_value(RegKey::Drivers32, RegView::Native64, "midi", "wdmaud.drv");
        env.set_value(
            RegKey::Drivers32,
            RegView::Native64,
            "midi1",
            r"C:\PF\VEXT MIDI\0.9.0\vextmidi64.dll",
        );
        let ctx = env.context();
        let recorded = RecordedSlot {
            index: 1,
            old_path: PathBuf::from(r"C:\PF\VEXT MIDI\0.9.0\vextmidi64.dll"),
        };
        let choice = choose_slot(
            &ctx,
            RegView::Native64,
            &path("vextmidi64.dll"),
            Some(&recorded),
        )
        .unwrap();
        assert_eq!(choice.name, "midi1");
        assert!(choice.reused);
        assert_eq!(
            choice.previous.as_deref(),
            Some(r"C:\PF\VEXT MIDI\0.9.0\vextmidi64.dll")
        );
    }

    #[test]
    fn reuses_same_path_in_any_slot() {
        let env = FakeEnv::new();
        env.set_value(
            RegKey::Drivers32,
            RegView::Wow32,
            "midi4",
            r"c:/pf/vext midi/1.0.0/VEXTMIDI32.DLL",
        );
        let ctx = env.context();
        let choice = choose_slot(&ctx, RegView::Wow32, &path("vextmidi32.dll"), None).unwrap();
        assert_eq!(choice.name, "midi4");
        assert!(choice.reused);
    }

    #[test]
    fn full_table_is_an_error() {
        let env = FakeEnv::new();
        for name in SLOT_NAMES {
            env.set_value(
                RegKey::Drivers32,
                RegView::Native64,
                name,
                r"C:\Other\driver.dll",
            );
        }
        let ctx = env.context();
        let err = choose_slot(&ctx, RegView::Native64, &path("vextmidi64.dll"), None).unwrap_err();
        assert_eq!(err.code, ErrorCode::SlotUnavailable);
        assert!(err.message.contains("64-bit"));
    }

    #[test]
    fn check_slot_reports_all_three_cases() {
        let env = FakeEnv::new();
        let ctx = env.context();
        assert_eq!(
            check_slot(&ctx, RegView::Native64, 0, &path("vextmidi64.dll")).unwrap(),
            SlotCheck::Missing
        );
        env.set_value(
            RegKey::Drivers32,
            RegView::Native64,
            "midi",
            r"C:\Other\x.dll",
        );
        assert!(matches!(
            check_slot(&ctx, RegView::Native64, 0, &path("vextmidi64.dll")).unwrap(),
            SlotCheck::Conflict(_)
        ));
        env.set_value(
            RegKey::Drivers32,
            RegView::Native64,
            "midi",
            r"C:\PF\VEXT MIDI\1.0.0\vextmidi64.dll",
        );
        assert_eq!(
            check_slot(&ctx, RegView::Native64, 0, &path("vextmidi64.dll")).unwrap(),
            SlotCheck::Ok
        );
    }

    #[test]
    fn our_path_recognition_is_bounded_to_install_dir() {
        let dir = Path::new(r"C:\PF\VEXT MIDI");
        assert!(is_our_dll_path(
            r"C:\PF\VEXT MIDI\1.0.0\vextmidi64.dll",
            dir
        ));
        assert!(!is_our_dll_path(
            r"C:\PF\VEXT MIDI evil\1.0.0\vextmidi64.dll",
            dir
        ));
        assert!(!is_our_dll_path(r"C:\Other\vextmidi64.dll", dir));
        assert!(!is_our_dll_path(r"C:\PF\VEXT MIDI\1.0.0\evil.dll", dir));
    }

    #[test]
    fn slot_index_round_trips() {
        for (index, name) in SLOT_NAMES.iter().enumerate() {
            assert_eq!(slot_index(name), Some(index));
        }
        assert_eq!(slot_index("midi10"), None);
    }
}
