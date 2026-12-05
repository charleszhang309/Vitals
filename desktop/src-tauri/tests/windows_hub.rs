#![cfg(windows)]

// Exercise the same supervisor that receives native tray menu operations.
#[path = "../src/enrollment.rs"]
mod enrollment;
#[path = "../src/settings.rs"]
mod settings;

// The supervisor passes a fresh secret to the sidecar. This harness has no webview to pair.
mod host_session {
    pub fn poll_external(_: &tauri::Url) -> Option<bool> { None }
    pub fn sidecar_secret(_: std::net::SocketAddr) -> String {
        uuid::Uuid::new_v4().simple().to_string()
    }
}

include!("../src/service.rs");
use settings::Selection;

#[test]
fn version_mismatch_restarts_at_most_once() {
    let desktop = "3.5.0-beta.1";
    let old_hub = Some("3.4.0");
    assert_eq!(
        version_decision(desktop, old_hub, false),
        VersionDecision::Restart
    );
    assert_eq!(
        version_decision(desktop, old_hub, true),
        VersionDecision::Reinstall
    );
    for retried in [false, true] {
        assert_eq!(
            version_decision(desktop, Some(desktop), retried),
            VersionDecision::Ready
        );
        assert_eq!(
            version_decision(desktop, None, retried),
            VersionDecision::Pending
        );
    }
}

#[test]
fn desktop_log_rotates_while_running_and_on_startup() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("desktop-hub.log");
    let old = dir.path().join("desktop-hub.log.old");
    fs::write(&path, b"older01234567").unwrap();
    append_log(&path, &[], 8).unwrap();
    assert_eq!(fs::read(&old).unwrap(), b"01234567");
    append_log(&path, b"abcdefghijklmno", 8).unwrap();
    assert_eq!(fs::read(&old).unwrap(), b"abcdefgh");
    assert_eq!(fs::read(&path).unwrap(), b"ijklmno");
    append_log(&path, b"pqr", 8).unwrap();
    assert_eq!(fs::read(&old).unwrap(), b"ijklmnop");
    assert_eq!(fs::read(&path).unwrap(), b"qr");
}

fn remote_role(store: &SettingsStore) -> Role {
    let (send, receive) = std::sync::mpsc::channel();
    store
        .apply(
            Selection::Remote,
            "https://100.64.0.7/",
            "test-only-token",
            |role| send.send(role).map_err(|_| "Supervisor stopped"),
        )
        .unwrap();
    assert!(!serde_json::to_string(&store.view())
        .unwrap()
        .contains("test-only-token"));
    let active = receive.recv().unwrap();
    let Role::Remote(remote) = &active else {
        panic!("configured remote role")
    };
    assert_eq!(remote.address().host_str(), Some("100.64.0.7"));
    store
        .save_device_token(remote, "viewer", "issued-viewer-token".to_owned())
        .unwrap();
    active
}

#[test]
#[ignore = "requires the packaged sidecar from build_windows.ps1"]
fn tray_owned_hub_lifecycle() {
    let desktop = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..");
    let sidecar = desktop.join(".build/frozen/vitals-hub/vitals-hub.exe");
    assert!(sidecar.is_file(), "build the Windows sidecar first");
    let home = desktop
        .join(".build/smoke")
        .join(uuid::Uuid::new_v4().to_string());
    fs::create_dir_all(&home).unwrap();
    let config = home.join("config.json");
    let socket = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    let port = socket.local_addr().unwrap().port();
    let second_socket = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    let second_port = second_socket.local_addr().unwrap().port();
    drop(socket);
    let save_port = |port| {
        fs::write(
            &config,
            serde_json::json!({"host": "127.0.0.1", "port": port}).to_string(),
        )
        .unwrap();
    };
    save_port(port);

    let hub = Hub {
        home: home.clone(),
        sidecar,
        dev_project: None,
        address: hub_address(&[], None),
        port_override: None,
        child: None,
        starting: None,
        job: Some(HubJob::new().unwrap()),
    };
    let (send, receive) = std::sync::mpsc::channel();
    let (report, statuses) = std::sync::mpsc::channel();
    let (settings, role) = SettingsStore::load(&home);
    assert!(role == Role::Hub);
    let supervisor = Supervisor::new(hub, role, home.clone(), settings.clone());
    let worker = std::thread::spawn(move || {
        supervisor.run(receive, |_, status, url| {
            let _ = report.send((status, url.clone()));
        })
    });
    let wait = |expected: Status| {
        let (actual, url) = statuses.recv_timeout(Duration::from_secs(35)).unwrap();
        assert_eq!(actual, expected);
        url
    };
    let probe = |port| {
        let mut stream = TcpStream::connect((Ipv4Addr::LOCALHOST, port)).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(4)))
            .unwrap();
        write!(
            stream,
            "GET /api/setup/status HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
        )
        .unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).unwrap();
        let (_, body) = reply.split_once("\r\n\r\n").unwrap();
        serde_json::from_str::<Value>(body).unwrap()["instance"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    wait(Status::Starting);
    assert_eq!(wait(Status::Running).port(), Some(port));
    let first = probe(port);
    save_port(second_port);
    drop(second_socket);
    send.send(Operation::Restart).unwrap();
    wait(Status::Starting);
    assert_eq!(wait(Status::Running).port(), Some(second_port));
    assert!(TcpStream::connect((Ipv4Addr::LOCALHOST, port)).is_err());
    assert_ne!(probe(second_port), first);
    send.send(Operation::Stop).unwrap();
    wait(Status::Stopped);
    assert!(TcpStream::connect((Ipv4Addr::LOCALHOST, second_port)).is_err());
    fs::write(&config, b"{invalid").unwrap();
    for _ in 0..2 {
        send.send(Operation::Start).unwrap();
        wait(Status::Starting);
        wait(Status::Failed);
    }
    save_port(second_port);
    send.send(Operation::Start).unwrap();
    wait(Status::Starting);
    wait(Status::Running);
    let remote = remote_role(&settings);
    send.send(Operation::Configure(remote)).unwrap();
    wait(Status::Starting);
    wait(Status::Running);
    assert!(TcpStream::connect((Ipv4Addr::LOCALHOST, second_port)).is_err());
    send.send(Operation::Restart).unwrap();
    wait(Status::Starting);
    wait(Status::Running);
    assert!(TcpStream::connect((Ipv4Addr::LOCALHOST, second_port)).is_err());
    send.send(Operation::Configure(Role::Hub)).unwrap();
    wait(Status::Starting);
    wait(Status::Running);
    probe(second_port);
    send.send(Operation::Quit).unwrap();
    worker.join().unwrap();
    assert!(TcpStream::connect((Ipv4Addr::LOCALHOST, second_port)).is_err());
}

#[test]
fn remote_start_never_creates_hub_home() {
    let directory = tempfile::tempdir().unwrap();
    let home = directory.path().join("hub");
    let hub = Hub {
        home: home.clone(),
        sidecar: directory.path().join("missing.exe"),
        dev_project: None,
        address: hub_address(&[], None),
        port_override: None,
        child: None,
        starting: None,
        job: None,
    };
    let (settings, default) = SettingsStore::load(directory.path());
    assert!(default == Role::Hub);
    let remote = remote_role(&settings);
    let (send, receive) = std::sync::mpsc::channel();
    let mut running = false;
    Supervisor::new(hub, remote.clone(), directory.path().to_owned(), settings).run(
        receive,
        |role, status, _| {
            assert!(role == &remote);
            if status != Status::Starting {
                running = status == Status::Running;
                send.send(Operation::Quit).unwrap();
            }
        },
    );
    assert!(running);
    assert!(!home.exists());
}
