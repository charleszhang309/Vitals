use super::*;

#[test]
fn transient_agent_enrollment_stays_pending_and_caps_at_five_minutes() {
    let mut retry = EnrollmentRetry::default();
    for (error, delay) in [
        (0, 5),
        (404, 10),
        (405, 20),
        (429, 40),
        (500, 80),
        (502, 160),
        (503, 300),
        (504, 300),
        (0, 300),
        (409, 300),
    ] {
        let before = Instant::now();
        assert_eq!(retry.after_error("agent", error.into()), Status::Starting);
        let duration = Duration::from_secs(delay);
        assert!((before + duration..=Instant::now() + duration).contains(&retry.deadline.unwrap()));
    }
    for error in [401, 403, 422] {
        assert_eq!(retry.after_error("agent", error.into()), Status::Failed);
        assert!(retry.deadline.is_none());
    }
}

#[test]
fn crash_budget_has_five_deadlines_and_resets_only_after_stability() {
    let mut now = Instant::now();
    let mut retry = AgentRestart::default();
    for seconds in [1, 2, 4, 8, 16] {
        assert_eq!(retry.schedule(now), Status::AgentRestarting);
        now += Duration::from_secs(seconds);
        assert_eq!(retry.deadline, Some(now));
        retry.spawned(now);
        now += Duration::from_secs(59);
        retry.observe_running(now);
    }
    assert_eq!(retry.schedule(now), Status::Failed);
    assert!(retry.deadline.is_none());

    let mut retry = AgentRestart::default();
    retry.schedule(now);
    retry.spawned(now);
    now += Duration::from_secs(60);
    retry.observe_running(now);
    assert_eq!(retry.schedule(now), Status::AgentRestarting);
    assert_eq!(retry.deadline, Some(now + Duration::from_secs(1)));
}

fn remote_service(home: &Path) -> (Supervisor, crate::settings::Remote) {
    use crate::settings::Selection;
    let home = home.to_owned();
    let (store, _) = SettingsStore::load(&home);
    // This literal cannot pass the tailnet check. No DNS or connection is needed.
    store
        .apply(Selection::Remote, "https://192.0.2.7", "shared", |_| Ok(()))
        .unwrap();
    let (store, Role::Remote(remote)) = SettingsStore::load(&home) else {
        panic!("remote")
    };
    let hub = Hub {
        home: home.clone(),
        sidecar: home.join("sidecar"),
        dev_project: None,
        address: hub_address(&[], None),
        port_override: None,
        child: None,
        starting: None,
        #[cfg(windows)]
        job: None,
    };
    (
        Supervisor::new(hub, Role::Remote(remote.clone()), home, store),
        remote,
    )
}

#[cfg(target_os = "macos")]
fn write_fixture(service: &Supervisor, body: &str) {
    use std::os::unix::fs::PermissionsExt;
    // Record each launch's actual stdin, then allow Stop to close the pipe.
    let script = format!("#!/bin/sh\ntrap 'exit 0' TERM\nIFS= read -r payload || exit 1\nprintf '%s\\n' \"$payload\" >> payloads\n{body}\n");
    fs::write(&service.hub.sidecar, script).unwrap();
    fs::set_permissions(&service.hub.sidecar, fs::Permissions::from_mode(0o700)).unwrap();
}

#[cfg(target_os = "macos")]
#[test]
fn dead_leader_still_cleans_the_worker_group() {
    use std::os::unix::process::CommandExt;
    let mut leader = Command::new("/bin/sh").args(["-c", "sleep 60 & exit 0"]).process_group(0).spawn().unwrap();
    let pid = leader.id();
    leader.wait().unwrap();
    let mut slot = Some(leader);
    assert!(group_alive(pid));
    stop_child(&mut slot);
    assert!(slot.is_none() && !group_alive(pid));
}

#[cfg(target_os = "macos")]
fn payloads(home: &Path) -> Vec<Value> {
    fs::read_to_string(home.join("payloads"))
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[cfg(target_os = "macos")]
#[test]
fn offline_upgrade_can_stop_or_recover_and_crash_keeps_agent_token() {
    let temp = tempfile::tempdir().unwrap();
    let (mut service, remote) = remote_service(temp.path());
    write_fixture(
        &service,
        "if [ ! -e started ]; then touch started; exit 23; fi\nread -r stop",
    );
    assert_eq!(service.start(), Status::Starting);
    service.stop();
    assert!(service.enrollment_retry.deadline.is_none());
    assert_eq!(service.poll(Status::Stopped), Status::Stopped);
    assert_eq!(service.start(), Status::Starting);
    service
        .settings
        .save_device_token(&remote, "agent", "issued".into())
        .unwrap();
    assert_eq!(service.poll(Status::Starting), Status::Running);
    assert!(service.enrollment_retry.deadline.is_none());
    assert_eq!(
        service.agent.as_mut().unwrap().wait().unwrap().code(),
        Some(23)
    );
    let settings_file = temp.path().join("desktop-settings.json");
    let saved = fs::read(&settings_file).unwrap();
    let enrollments = crate::enrollment::ENROLL_REQUESTS.get();
    let now = Instant::now();
    assert_eq!(
        service.poll_agent(Status::Running, || now),
        Status::AgentRestarting
    );
    let deadline = now + Duration::from_secs(1);
    assert_eq!(
        service.poll_agent(Status::AgentRestarting, || deadline
            - Duration::from_nanos(1)),
        Status::AgentRestarting
    );
    assert!(service.agent.is_none());
    assert_eq!(
        service.poll_agent(Status::AgentRestarting, || deadline),
        Status::Running
    );
    assert_eq!(
        service.poll_agent(Status::Running, || deadline),
        Status::Running
    );
    service.stop();
    let launches = payloads(temp.path());
    assert_eq!(launches.len(), 2);
    assert_eq!(launches[0], launches[1]);
    assert_eq!(launches[1]["device_id"], remote.device_id);
    assert_eq!(launches[1]["token"], "issued");
    assert_eq!(fs::read(&settings_file).unwrap(), saved);
    assert_eq!(crate::enrollment::ENROLL_REQUESTS.get(), enrollments);
    assert!(service
        .settings
        .device_token(&remote, "viewer")
        .unwrap()
        .is_none());
}

#[cfg(target_os = "macos")]
#[test]
fn external_sigterm_and_sigkill_restart_with_the_current_scoped_token() {
    use std::os::unix::process::ExitStatusExt;
    for signal in [libc::SIGTERM, libc::SIGKILL] {
        let temp = tempfile::tempdir().unwrap();
        let (mut service, remote) = remote_service(temp.path());
        write_fixture(&service, "touch ready\nread -r stop");
        service
            .settings
            .save_device_token(&remote, "agent", "first".into())
            .unwrap();
        assert_eq!(service.start(), Status::Running);
        // Wait for the fixture to install its TERM handler before sending a signal.
        let limit = Instant::now() + Duration::from_secs(3);
        while !temp.path().join("ready").exists() {
            assert!(Instant::now() < limit);
            std::thread::sleep(Duration::from_millis(5));
        }
        let child = service.agent.as_mut().unwrap();
        assert_eq!(unsafe { libc::kill(child.id() as libc::pid_t, signal) }, 0);
        // Child::wait closes stdin. Keep the pipe open to isolate the external signal.
        let input = child.stdin.take();
        let exit = child.wait().unwrap();
        drop(input);
        if signal == libc::SIGTERM {
            assert_eq!(exit.code(), Some(0));
        } else {
            assert_eq!(exit.signal(), Some(signal));
        }
        assert_eq!(service.poll(Status::Running), Status::AgentRestarting);
        service
            .settings
            .save_device_token(&remote, "agent", "current".into())
            .unwrap();
        let at = service.agent_restart.deadline.unwrap();
        assert_eq!(
            service.poll_agent(Status::AgentRestarting, || at),
            Status::Running
        );
        assert_eq!(
            service.poll_agent(Status::Running, || at + Duration::from_secs(59)),
            Status::Running
        );
        assert_eq!(service.agent_restart.attempts, 1);
        assert_eq!(
            service.poll_agent(Status::Running, || at + Duration::from_secs(60)),
            Status::Running
        );
        assert_eq!(service.agent_restart.attempts, 0);
        service.stop();
        let launches = payloads(temp.path());
        assert_eq!(launches.len(), 2);
        assert_eq!(launches[0]["token"], "first");
        assert_eq!(launches[1]["token"], "current");
        assert_eq!(launches[1]["device_id"], remote.device_id);
        assert_eq!(crate::enrollment::ENROLL_REQUESTS.get(), 0);
    }
}

#[cfg(target_os = "macos")]
#[test]
fn failed_spawns_and_short_lived_replacements_share_one_budget() {
    let temp = tempfile::tempdir().unwrap();
    let (mut service, remote) = remote_service(temp.path());
    write_fixture(&service, "exit 23");
    service
        .settings
        .save_device_token(&remote, "agent", "issued".into())
        .unwrap();
    assert_eq!(service.start(), Status::Running);
    service.agent.as_mut().unwrap().wait().unwrap();
    let mut now = Instant::now();
    let mut status = service.poll_agent(Status::Running, || now);
    for (index, delay) in [1, 2, 4, 8, 16].into_iter().enumerate() {
        assert_eq!(status, Status::AgentRestarting);
        now += Duration::from_secs(delay);
        assert_eq!(service.agent_restart.deadline, Some(now));
        if index % 2 == 0 {
            fs::remove_file(&service.hub.sidecar).unwrap();
        } else {
            write_fixture(&service, "exit 23");
        }
        status = service.poll_agent(status, || now);
        if index % 2 != 0 {
            assert_eq!(status, Status::Running);
            service.agent.as_mut().unwrap().wait().unwrap();
            status = service.poll_agent(status, || now);
        }
    }
    assert_eq!(status, Status::Failed);
    assert!(service.agent_restart.deadline.is_none());
    assert_eq!(service.poll(status), Status::Failed);
    assert_eq!(payloads(temp.path()).len(), 3);
    write_fixture(&service, "exit 23");
    assert_eq!(service.manual_start(), Status::Running);
    service.agent.as_mut().unwrap().wait().unwrap();
    assert_eq!(
        service.poll_agent(Status::Running, || now),
        Status::AgentRestarting
    );
    assert_eq!(
        service.agent_restart.deadline,
        Some(now + Duration::from_secs(1))
    );
    service.stop();
    assert!(service.agent_restart.deadline.is_none());
    assert_eq!(crate::enrollment::ENROLL_REQUESTS.get(), 0);
}

#[cfg(target_os = "macos")]
#[test]
fn exit_77_uses_enrollment_backoff_and_recovers_with_a_new_bearer() {
    let temp = tempfile::tempdir().unwrap();
    let (mut service, remote) = remote_service(temp.path());
    write_fixture(&service, "exit 77");
    service
        .settings
        .save_device_token(&remote, "agent", "rejected".into())
        .unwrap();
    assert_eq!(service.start(), Status::Running);
    service.agent.as_mut().unwrap().wait().unwrap();
    assert_eq!(service.poll(Status::Running), Status::Starting);
    assert!(service.enrollment_retry.deadline.is_some());
    assert!(service.agent_restart.deadline.is_none());
    assert_eq!(crate::enrollment::ENROLL_REQUESTS.get(), 0);
    service
        .settings
        .save_device_token(&remote, "agent", "new".into())
        .unwrap();
    assert_eq!(service.poll(Status::Starting), Status::Running);
    service.stop();
    assert_eq!(payloads(temp.path())[1]["token"], "new");
    assert_eq!(crate::enrollment::ENROLL_REQUESTS.get(), 0);
}

#[cfg(target_os = "macos")]
#[test]
fn stop_quit_and_configure_interrupt_the_pending_restart() {
    for operation in [
        Operation::Stop,
        Operation::Quit,
        Operation::Configure(Role::Unconfigured),
    ] {
        let temp = tempfile::tempdir().unwrap();
        let (service, remote) = remote_service(temp.path());
        write_fixture(&service, "exit 23");
        service
            .settings
            .save_device_token(&remote, "agent", "issued".into())
            .unwrap();
        let expected = match &operation {
            Operation::Stop => Status::Stopped,
            Operation::Quit => Status::AgentRestarting,
            _ => Status::Unconfigured,
        };
        let mut operation = Some(operation);
        let (send, receive) = std::sync::mpsc::channel();
        let mut states = Vec::new();
        service.run(receive, |_, status, _| {
            states.push(status);
            if status == Status::AgentRestarting {
                send.send(operation.take().unwrap()).unwrap();
            } else if operation.is_none() && status != Status::Starting {
                send.send(Operation::Quit).unwrap();
            } else if status == Status::Failed {
                panic!("unexpected fixture failure");
            }
        });
        assert!(operation.is_none());
        assert_eq!(states.last(), Some(&expected));
        assert_eq!(payloads(temp.path()).len(), 1);
    }
}

#[test]
fn stop_abandons_pending_enrollment_before_dns_returns() {
    use std::sync::{Arc, atomic::Ordering};
    let home = tempfile::tempdir().unwrap();
    let (mut supervisor, _) = remote_service(home.path());
    let flag = Arc::new(crate::enrollment::EnrollmentWork::default());
    let (send, receive) = std::sync::mpsc::channel();
    supervisor.pending = Some(PendingEnrollment { receive, cancel: flag.clone() });
    supervisor.stop();
    assert!(flag.cancelled.load(Ordering::Acquire));
    assert!(send.send(Err(crate::enrollment::EnrollmentError::Transient)).is_err());
}

#[test]
fn restarting_menu_keeps_stop_and_exhaustion_enables_start() {
    let temp = tempfile::tempdir().unwrap();
    let (service, _) = remote_service(temp.path());
    assert!(Status::AgentRestarting.can_stop(&service.role));
    assert!(!Status::AgentRestarting.can_start());
    assert!(Status::Failed.can_start());
}

#[cfg(windows)]
#[test]
fn windows_remote_is_a_viewer_without_an_agent_worker_or_crash_retry() {
    let temp = tempfile::tempdir().unwrap();
    let (mut service, remote) = remote_service(temp.path());
    assert_eq!(service.start(), Status::Failed);
    assert!(service.enrollment_retry.deadline.is_none());
    assert_eq!(service.poll(Status::Failed), Status::Failed);
    service
        .settings
        .save_device_token(&remote, "viewer", "issued".into())
        .unwrap();
    // A previously saved bearer does not authorize a public destination.
    assert_eq!(service.manual_start(), Status::Failed);
    assert!(!temp.path().join("desktop-agent.log").exists());
}
