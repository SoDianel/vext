// Embeds vextmidi-setup.manifest (requestedExecutionLevel = asInvoker, plus the
// Windows 10/11 supportedOS list) into the binary through a resource script.
// The program requests administrator rights itself, only for the write commands
// that need them (see elevate.rs), so the executable must start without UAC.
// embed-resource was chosen over embed-manifest because it works with the MSVC
// resource compiler that the Windows SDK provides, and it links the resource into
// the bin target only (`cargo:rustc-link-arg-bins`), so the library is unaffected.
fn main() {
    println!("cargo:rerun-if-changed=vextmidi-setup.rc");
    println!("cargo:rerun-if-changed=vextmidi-setup.manifest");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        embed_resource::compile("vextmidi-setup.rc", embed_resource::NONE)
            .manifest_required()
            .expect("embedding vextmidi-setup.manifest failed");
    }
}
