// Exports DriverProc, midMessage and modMessage undecorated on both x86_64 and i686.
// On i686 these are stdcall, so the compiler emits `_name@20`; the DEF file lists the plain
// names and the MSVC linker resolves them to the decorated stdcall symbols.
fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=driver.def");
    let os = std::env::var("CARGO_CFG_TARGET_OS").unwrap_or_default();
    let env = std::env::var("CARGO_CFG_TARGET_ENV").unwrap_or_default();
    if os == "windows" && env == "msvc" {
        let dir = std::env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR");
        println!("cargo:rustc-cdylib-link-arg=/DEF:{}/driver.def", dir);
    }
}
