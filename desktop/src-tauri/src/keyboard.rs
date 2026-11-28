use serde::{Deserialize, Serialize};
use std::io;
use std::path::{Path, PathBuf};

#[derive(Deserialize, Serialize)]
pub struct Status {
    #[serde(rename(deserialize = "keyboard_control_enabled"))]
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
            serde_json::json!({"enabled": true, "post_event": false}),
        );
    }
}
