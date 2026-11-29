use serde::{Deserialize, Serialize};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::OnceLock;

#[derive(Deserialize, Serialize)]
pub struct Status {
    #[serde(rename(deserialize = "keyboard_control_enabled"))]
    enabled: bool,
    post_event: bool,
    #[serde(skip_deserializing)]
    regrant_hint: bool,
}

impl Status {
    pub fn with_regrant_hint(mut self, screen_capture: Option<bool>) -> Self {
        #[cfg(debug_assertions)]
        if std::env::var("VITALS_DEBUG_REGRANT_HINT").as_deref() == Ok("1") {
            self.regrant_hint = true;
            return self;
        }
        static BUILD_ID: OnceLock<Option<String>> = OnceLock::new();
        if let (Some(build_id), Ok(preference)) = (BUILD_ID.get_or_init(app_build_id), preference())
        {
            let marker = preference.with_file_name("last-granted-build.json");
            match regrant_hint_at(&marker, build_id, self.post_event, screen_capture) {
                Ok(hint) => self.regrant_hint = hint,
                Err(error) => eprintln!("Could not save Vitals permission history: {error}"),
            }
        }
        self
    }
}

fn app_build_id() -> Option<String> {
    // The CDHash distinguishes signed builds that have the same app version.
    let output = Command::new("/usr/bin/codesign")
        .args(["--display", "--verbose=4", "--"])
        .arg(std::env::current_exe().ok()?)
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    String::from_utf8_lossy(&output.stderr)
        .lines()
        .find_map(|line| line.strip_prefix("CDHash="))
        .filter(|hash| is_cdhash(hash))
        .map(str::to_ascii_lowercase)
}

fn is_cdhash(hash: &str) -> bool {
    hash.len() == 40 && hash.bytes().all(|byte| byte.is_ascii_hexdigit())
}

fn regrant_hint_at(
    marker: &Path,
    build_id: &str,
    post_event: bool,
    screen_capture: Option<bool>,
) -> io::Result<bool> {
    let previous = File::open(marker)
        .ok()
        .and_then(|file| serde_json::from_reader::<_, String>(file.take(128)).ok())
        .filter(|hash| is_cdhash(hash));
    let previous = previous.as_deref();
    if post_event && screen_capture == Some(true) {
        if previous != Some(build_id) {
            super::settings::save_json(marker, &build_id)?;
        }
        return Ok(false);
    }
    Ok(previous.is_some_and(|hash| hash != build_id)
        && (!post_event || screen_capture == Some(false)))
}

fn preference() -> io::Result<PathBuf> {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .map(|path| path.join("Library/Preferences/org.vitals.desktop/keyboard-control.json"))
        .ok_or_else(|| io::Error::other("Missing home directory"))
}

pub fn enabled() -> bool {
    preference().is_ok_and(|path| enabled_at(&path))
}

fn enabled_at(path: &Path) -> bool {
    std::fs::read(path).is_ok_and(|data| data == b"true\n")
}

pub fn set(enabled: bool) -> io::Result<()> {
    super::settings::save_json(&preference()?, &enabled)
}

#[derive(Debug, PartialEq, Eq)]
pub enum TrayAction {
    Disabled,
    OpenConsent,
}

pub fn tray_click() -> io::Result<TrayAction> {
    tray_click_at(&preference()?)
}

fn tray_click_at(path: &Path) -> io::Result<TrayAction> {
    if enabled_at(path) {
        super::settings::save_json(path, &false)?;
        Ok(TrayAction::Disabled)
    } else {
        Ok(TrayAction::OpenConsent)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tray_opens_consent_while_off_and_disables_while_on() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("keyboard-control.json");
        assert_eq!(tray_click_at(&path).unwrap(), TrayAction::OpenConsent);
        assert!(!path.exists());
        super::super::settings::save_json(&path, &true).unwrap();
        assert_eq!(tray_click_at(&path).unwrap(), TrayAction::Disabled);
        assert_eq!(std::fs::read(&path).unwrap(), b"false\n");
        assert_eq!(tray_click_at(&path).unwrap(), TrayAction::OpenConsent);
        assert_eq!(std::fs::read(&path).unwrap(), b"false\n");
    }

    #[test]
    fn sidecar_status_keeps_the_desktop_ipc_shape() {
        let status: Status =
            serde_json::from_str(r#"{"keyboard_control_enabled":true,"post_event":false}"#)
                .unwrap();
        assert_eq!(
            serde_json::to_value(status).unwrap(),
            serde_json::json!({"enabled": true, "post_event": false, "regrant_hint": false}),
        );
    }

    #[test]
    fn build_is_recorded_only_after_both_os_grants_are_observed() {
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("last-granted-build.json");
        let build = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

        assert!(!regrant_hint_at(&marker, build, false, Some(true)).unwrap());
        assert!(!regrant_hint_at(&marker, build, true, Some(false)).unwrap());
        assert!(!regrant_hint_at(&marker, build, true, None).unwrap());
        assert!(!marker.exists());

        assert!(!regrant_hint_at(&marker, build, true, Some(true)).unwrap());
        assert_eq!(
            std::fs::read_to_string(&marker).unwrap(),
            format!("\"{build}\"\n")
        );
        assert!(!regrant_hint_at(&marker, build, false, Some(false)).unwrap());
    }

    #[test]
    fn missing_permissions_on_a_new_build_show_hint_until_both_are_granted() {
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("last-granted-build.json");
        let previous = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        let updated = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
        regrant_hint_at(&marker, previous, true, Some(true)).unwrap();

        assert!(regrant_hint_at(&marker, updated, false, Some(true)).unwrap());
        assert!(regrant_hint_at(&marker, updated, true, Some(false)).unwrap());
        assert!(!regrant_hint_at(&marker, updated, true, None).unwrap());
        assert_eq!(
            std::fs::read_to_string(&marker).unwrap(),
            format!("\"{previous}\"\n")
        );

        assert!(!regrant_hint_at(&marker, updated, true, Some(true)).unwrap());
        assert_eq!(
            std::fs::read_to_string(&marker).unwrap(),
            format!("\"{updated}\"\n")
        );
        assert!(!regrant_hint_at(&marker, updated, true, Some(false)).unwrap());
    }
}
