#[path = "../src/enrollment.rs"]
mod enrollment;
#[path = "../src/settings.rs"]
mod settings;

use settings::{Role, Selection, SettingsStore};
use std::sync::mpsc;

#[test]
fn remote_url_requires_an_https_origin_and_keeps_token_private() {
    let home = tempfile::tempdir().unwrap();
    let (store, active) = SettingsStore::load(home.path());
    assert!(matches!(active, Role::Hub));
    let (send, receive) = mpsc::channel();
    let apply = |url: &str, token: &str| {
        store.apply(Selection::Remote, url, token, |role| {
            send.send(role).map_err(|_| "Service stopped")
        })
    };

    for invalid in [
        "http://example.test",
        "https:///example.test",
        "https://example.test:0",
        "https://*.example.test",
        "https://user@example.test",
        "https://@example.test",
        "https://example.test?",
        "https://example.test#",
        "https://example.test/a/..",
        "https://example.test\\",
    ] {
        assert!(apply(invalid, "private-test-token").is_err(), "{invalid}");
    }
    assert!(apply("https://example.test", " ").is_err());
    assert!(receive.try_recv().is_err());
    apply("https://EXAMPLE.test:443/", "private-test-token").unwrap();
    let Role::Remote(remote) = receive.recv().unwrap() else {
        panic!("remote role")
    };
    assert_eq!(remote.address().as_str(), "https://example.test/");
    assert!(!serde_json::to_string(&store.view())
        .unwrap()
        .contains("private-test-token"));
    let mut view = serde_json::to_value(store.mode_view()).unwrap();
    // The agent's device ID is generated per install; it is not a secret.
    assert!(view["device_id"]
        .as_str()
        .is_some_and(|id| id.starts_with("mac-")));
    view.as_object_mut().unwrap().remove("device_id");
    assert_eq!(
        view,
        serde_json::json!({
            "mode": "remote", "remote_url": "https://example.test/", "has_token": true,
        })
    );
    assert!(apply("https://new.test", "").is_err());
    apply("https://example.test", "").unwrap();
    let (_, reloaded) = SettingsStore::load(home.path());
    assert!(reloaded == Role::Remote(remote));
}

#[test]
#[cfg(windows)]
fn shared_home_migrates_and_seals_legacy_tokens() {
    let home = tempfile::tempdir().unwrap();
    let path = home.path().join("desktop-settings.json");
    let legacy = serde_json::json!({"role":"remote", "remote":{
        "url":"https://host.test", "token":"private-test-token", "device_id":"mac-12345678-1234-1234-1234-123456789012"
    }, "device_credential":{"kind":"viewer","device_token":"private-device-bearer"}});
    std::fs::write(&path, legacy.to_string()).unwrap();
    let (settings, Role::Remote(remote)) = SettingsStore::load(home.path()) else { panic!("migration failed") };
    assert_eq!(settings.device_token(&remote, "viewer").unwrap().as_deref(), Some("private-device-bearer"));
    let saved = std::fs::read_to_string(&path).unwrap();
    assert!(!saved.contains("private-"));
    assert!(saved.contains("dpapi"));
    assert!(matches!(SettingsStore::load(home.path()).1, Role::Remote(_)));
}

#[test]
fn corrupted_settings_require_reconfiguration() {
    let home = tempfile::tempdir().unwrap();
    std::fs::write(home.path().join("desktop-settings.json"), "invalid").unwrap();
    let (_, active) = SettingsStore::load(home.path());
    assert!(matches!(active, Role::Unconfigured));
}

#[test]
fn local_mac_preferences_restart_the_agent_and_survive_reloading() {
    let home = tempfile::tempdir().unwrap();
    let (store, _) = SettingsStore::load(home.path());
    store
        .apply(
            Selection::Remote,
            "https://example.test",
            "fixture-token",
            |_| Ok(()),
        )
        .unwrap();
    let preference = || {
        serde_json::from_value(serde_json::json!({
            "device_name": " Studio ", "reminders_list": "Work"
        }))
        .unwrap()
    };
    let mut activated = None;
    store
        .apply_mac_agent_preferences(preference(), |role| {
            activated = Some(role);
            Ok(())
        })
        .unwrap();
    let Role::Remote(remote) = activated.unwrap() else {
        panic!("remote role")
    };
    let payload = remote.agent_payload();
    assert_eq!(payload["device_name"], "Studio");
    assert_eq!(payload["reminders_list"], "Work");
    assert_eq!(payload["token"], "fixture-token");
    let (_, reloaded) = SettingsStore::load(home.path());
    assert!(reloaded == Role::Remote(remote));
    store
        .apply_mac_agent_preferences(preference(), |_| {
            panic!("unchanged preferences should not restart")
        })
        .unwrap();
}
