//! `vextmidi-setup.exe`: the elevated helper that installs, uninstalls and
//! repairs the fixed `VEXT` MIDI port. See `cli` for the commands, exit codes
//! and the `--json` output (also printed by `--help`).

#[cfg(windows)]
fn main() {
    use std::io::Write;

    use vextmidi_setup::real::{probe_child_main, production_layout, RealEnv, PROBE_ARG};
    use vextmidi_setup::cli;

    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some(PROBE_ARG) {
        std::process::exit(probe_child_main());
    }

    let code = match (RealEnv::production(), production_layout()) {
        (Ok(env), Ok(layout)) => {
            let ctx = env.context();
            let elevator = env.elevator();
            let temp = std::env::temp_dir();
            let outcome = cli::run(&args, &ctx, &layout, &elevator, &temp);
            let _ = std::io::stdout().write_all(outcome.stdout.as_bytes());
            let _ = std::io::stderr().write_all(outcome.stderr.as_bytes());
            outcome.code
        }
        (Err(err), _) | (_, Err(err)) => {
            eprintln!("vextmidi-setup: {err}");
            1
        }
    };
    std::process::exit(code);
}

#[cfg(not(windows))]
fn main() {
    eprintln!("vextmidi-setup runs only on Windows");
    std::process::exit(1);
}
