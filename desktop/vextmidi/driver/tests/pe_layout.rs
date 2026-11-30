//! Parses the PE export and import directories of vextmidi.dll (no external tools).
//! Checks that the export table is exactly DriverProc, midMessage, modMessage, undecorated,
//! and that the DLL imports no VC++ / UCRT runtime (static CRT). Set VEXTMIDI_DLL to test a
//! specific file (for example the release build); otherwise the cdylib next to this test is used.

use std::collections::BTreeSet;

struct Pe {
    bytes: Vec<u8>,
    sections: Vec<(u32, u32, u32, u32)>, // (virtual address, virtual size, raw size, raw pointer)
    dirs: Vec<(u32, u32)>,               // data directories (rva, size)
    pe32_plus: bool,
}

fn u16_at(b: &[u8], o: usize) -> u16 {
    u16::from_le_bytes([b[o], b[o + 1]])
}
fn u32_at(b: &[u8], o: usize) -> u32 {
    u32::from_le_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]])
}

impl Pe {
    fn parse(bytes: Vec<u8>) -> Pe {
        assert_eq!(&bytes[0..2], b"MZ", "not a DOS image");
        let nt = u32_at(&bytes, 0x3C) as usize;
        assert_eq!(&bytes[nt..nt + 4], b"PE\0\0", "bad PE signature");
        let coff = nt + 4;
        let nsec = u16_at(&bytes, coff + 2) as usize;
        let opt_size = u16_at(&bytes, coff + 16) as usize;
        let opt = coff + 20;
        let magic = u16_at(&bytes, opt);
        let pe32_plus = match magic {
            0x10B => false,
            0x20B => true,
            other => panic!("unknown optional header magic {other:#x}"),
        };
        let (dir_off, ndirs_off) = if pe32_plus { (opt + 112, opt + 108) } else { (opt + 96, opt + 92) };
        let ndirs = u32_at(&bytes, ndirs_off) as usize;
        let mut dirs = Vec::new();
        for i in 0..ndirs.min(16) {
            dirs.push((u32_at(&bytes, dir_off + i * 8), u32_at(&bytes, dir_off + i * 8 + 4)));
        }
        let sec0 = opt + opt_size;
        let mut sections = Vec::new();
        for i in 0..nsec {
            let s = sec0 + i * 40;
            sections.push((u32_at(&bytes, s + 12), u32_at(&bytes, s + 8), u32_at(&bytes, s + 16), u32_at(&bytes, s + 20)));
        }
        Pe { bytes, sections, dirs, pe32_plus }
    }

    fn off(&self, rva: u32) -> usize {
        for &(va, vsize, rsize, raw) in &self.sections {
            let span = vsize.max(rsize);
            if rva >= va && rva < va + span {
                return (rva - va + raw) as usize;
            }
        }
        panic!("rva {rva:#x} is not inside any section");
    }

    fn cstr(&self, rva: u32) -> String {
        let start = self.off(rva);
        let end = self.bytes[start..].iter().position(|&c| c == 0).expect("unterminated name") + start;
        String::from_utf8(self.bytes[start..end].to_vec()).expect("ascii name")
    }

    fn exports(&self) -> (u32, BTreeSet<String>) {
        let (erva, esize) = self.dirs[0];
        assert!(erva != 0 && esize != 0, "no export directory");
        let d = self.off(erva);
        let n_functions = u32_at(&self.bytes, d + 20);
        let n_names = u32_at(&self.bytes, d + 24);
        let names_rva = u32_at(&self.bytes, d + 32);
        let mut names = BTreeSet::new();
        for i in 0..n_names as usize {
            let name_rva = u32_at(&self.bytes, self.off(names_rva) + i * 4);
            names.insert(self.cstr(name_rva));
        }
        (n_functions, names)
    }

    fn imports(&self) -> BTreeSet<String> {
        let (irva, isize_) = self.dirs[1];
        assert!(irva != 0 && isize_ != 0, "no import directory");
        let mut out = BTreeSet::new();
        let mut d = self.off(irva);
        loop {
            let name_rva = u32_at(&self.bytes, d + 12);
            let first_thunk = u32_at(&self.bytes, d + 16);
            if name_rva == 0 && first_thunk == 0 {
                break;
            }
            out.insert(self.cstr(name_rva));
            d += 20;
        }
        out
    }

    fn delay_imports(&self) -> BTreeSet<String> {
        let mut out = BTreeSet::new();
        if self.dirs.len() > 13 && self.dirs[13].0 != 0 {
            let mut d = self.off(self.dirs[13].0);
            loop {
                let name_rva = u32_at(&self.bytes, d + 4);
                if name_rva == 0 {
                    break;
                }
                out.insert(self.cstr(name_rva));
                d += 32;
            }
        }
        out
    }
}

fn dll_path() -> std::path::PathBuf {
    if let Ok(p) = std::env::var("VEXTMIDI_DLL") {
        return p.into();
    }
    let exe = std::env::current_exe().expect("current_exe");
    exe.parent().expect("deps dir").join("vextmidi.dll")
}

fn load() -> Pe {
    let path = dll_path();
    let bytes = std::fs::read(&path).unwrap_or_else(|e| panic!("reading {}: {e}", path.display()));
    Pe::parse(bytes)
}

#[test]
fn export_table_is_exactly_the_three_undecorated_names() {
    let pe = load();
    let (n_functions, names) = pe.exports();
    let expected: BTreeSet<String> =
        ["DriverProc", "midMessage", "modMessage"].iter().map(|s| s.to_string()).collect();
    assert_eq!(names, expected, "export names");
    assert_eq!(n_functions, 3, "no ordinal-only or extra exports");
    eprintln!("exports ({}-bit): {:?}", if pe.pe32_plus { 64 } else { 32 }, names);
}

#[test]
fn imports_contain_no_vc_runtime_or_ucrt() {
    let pe = load();
    let imports = pe.imports();
    let delay = pe.delay_imports();
    eprintln!("imports: {:?}", imports);
    eprintln!("delay imports: {:?}", delay);
    let forbidden = |n: &str| {
        let l = n.to_ascii_lowercase();
        l.starts_with("vcruntime")
            || l.starts_with("msvcp")
            || l.starts_with("msvcr")
            || l.starts_with("api-ms-win-crt")
            || l.starts_with("ucrtbase")
    };
    let bad: Vec<&String> = imports.iter().chain(delay.iter()).filter(|n| forbidden(n)).collect();
    assert!(bad.is_empty(), "runtime DLLs imported: {bad:?}");
    assert!(imports.contains("winmm.dll") || imports.contains("WINMM.dll"), "DriverCallback import expected");
}
