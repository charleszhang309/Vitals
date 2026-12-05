use super::*;

#[test]
fn transient_agent_enrollment_stays_pending_and_caps_at_five_minutes() {
    let mut retry = EnrollmentRetry::default();
    for (error, delay) in [
        (0, 5),
        (408, 10),
        (425, 20),
        (429, 40),
        (500, 80),
        (502, 160),
        (503, 300),
        (504, 300),
        (0, 300),
    ] {
        let before = Instant::now();
        assert_eq!(retry.after_error("agent", error.into()), Status::Starting);
        let duration = Duration::from_secs(delay);
        assert!((before + duration..=Instant::now() + duration).contains(&retry.deadline.unwrap()));
    }
    for error in [401, 403, 409, 422] {
        assert_eq!(retry.after_error("agent", error.into()), Status::Failed);
        assert!(retry.deadline.is_none());
    }
}

#[cfg(target_os = "macos")]
#[test]
fn offline_upgrade_can_stop_or_recover_and_crash_keeps_agent_token() {
    use crate::settings::Selection;
    use std::os::unix::fs::PermissionsExt;

    let temp = tempfile::tempdir().unwrap();
    let home = temp.path().to_owned();
    let (store, _) = SettingsStore::load(&home);
    // This literal cannot pass the tailnet check. No DNS or connection is needed.
    store
        .apply(Selection::Remote, "https://192.0.2.7", "shared", |_| Ok(()))
        .unwrap();
    let (store, Role::Remote(remote)) = SettingsStore::load(&home) else {
        panic!("remote")
    };
    let sidecar = home.join("sidecar");
    fs::write(&sidecar, "#!/bin/sh\nread -r payload\nexit 23\n").unwrap();
    fs::set_permissions(&sidecar, fs::Permissions::from_mode(0o700)).unwrap();
    let hub = Hub {
        home: home.clone(),
        sidecar,
        dev_project: None,
        address: hub_address(&[], None),
        port_override: None,
        child: None,
        starting: None,
    };
    let mut service = Supervisor::new(hub, Role::Remote(remote.clone()), home, store.clone());
    assert_eq!(service.start(), Status::Starting);
    service.stop();
    assert!(service.enrollment_retry.deadline.is_none());
    assert_eq!(service.poll(Status::Stopped), Status::Stopped);
    assert_eq!(service.start(), Status::Starting);
    store
        .save_device_token(&remote, "agent", "issued".into())
        .unwrap();
    assert_eq!(service.poll(Status::Starting), Status::Running);
    assert!(service.enrollment_retry.deadline.is_none());
    assert_eq!(
        service.agent.as_mut().unwrap().wait().unwrap().code(),
        Some(23)
    );
    assert_eq!(service.poll(Status::Running), Status::Failed);
    assert_eq!(
        store.device_token(&remote, "agent").unwrap().as_deref(),
        Some("issued")
    );
    assert!(store.device_token(&remote, "viewer").unwrap().is_none());
    assert_eq!(service.start(), Status::Running);
    service.stop();
}
