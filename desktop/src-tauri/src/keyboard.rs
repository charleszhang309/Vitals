use serde::Serialize;
use std::io;
use std::path::PathBuf;

#[derive(Serialize)]
pub struct Status {
    enabled: bool,
    post_event: bool,
}

fn preference() -> io::Result<PathBuf> {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .map(|path| path.join("Library/Preferences/org.vitals.desktop/keyboard-control.json"))
        .ok_or_else(|| io::Error::other("Missing home directory"))
}

pub fn enabled() -> bool {
    preference()
        .and_then(std::fs::read)
        .is_ok_and(|data| data == b"true\n")
}

pub fn set(enabled: bool) -> io::Result<()> {
    super::settings::save_json(&preference()?, &enabled)
}

pub fn status() -> Status {
    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGPreflightPostEventAccess() -> bool;
    }
    Status {
        enabled: enabled(),
        post_event: unsafe { CGPreflightPostEventAccess() },
    }
}
