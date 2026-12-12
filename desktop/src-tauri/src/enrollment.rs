use crate::settings::{Remote, SettingsStore};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::{IpAddr, ToSocketAddrs};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};
use std::process::{Command, Stdio};

pub const DEVICE_NOT_ENROLLED: u16 = 1001;

pub fn service_kind() -> &'static str {
    if cfg!(target_os = "macos") {
        "agent"
    } else {
        "viewer"
    }
}

fn device_name(remote: &Remote) -> String {
    if !remote.mac_agent.device_name.is_empty() {
        return remote.mac_agent.device_name.clone();
    }
    ["COMPUTERNAME", "HOSTNAME"]
        .iter()
        .find_map(|key| {
            std::env::var(key)
                .ok()
                .filter(|name| !name.trim().is_empty())
        })
        .unwrap_or_else(|| remote.device_id.clone())
        .chars()
        .take(200)
        .collect()
}

pub fn endpoint(remote: &Remote, action: &str) -> tauri::Url {
    let mut url = remote.address();
    url.path_segments_mut()
        .expect("validated HTTPS origin")
        .clear()
        .extend(["api", "agents", &remote.device_id, action]);
    url
}

pub fn tailnet(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => u32::from(ip) >> 22 == u32::from_be_bytes([100, 64, 0, 0]) >> 22,
        IpAddr::V6(ip) => ip.segments()[..3] == [0xfd7a, 0x115c, 0xa1e0],
    }
}

const TIMEOUT: Duration = Duration::from_secs(5);

fn destinations(url: &tauri::Url, deadline: Instant) -> Result<Vec<IpAddr>, u16> {
    let host = url.host_str().ok_or(0u16)?.trim_matches(['[', ']']);
    let port = url.port_or_known_default().ok_or(0u16)?;
    if url.scheme() != "https" { return Err(0); }
    if let Ok(ip) = host.parse::<IpAddr>() {
        return if tailnet(ip) { Ok(vec![ip]) } else { Err(0) };
    }
    // Bound outstanding system resolvers, even when the OS doesn't return.
    static ACTIVE: AtomicUsize = AtomicUsize::new(0);
    if ACTIVE.fetch_add(1, Ordering::AcqRel) >= 4 {
        ACTIVE.fetch_sub(1, Ordering::Release);
        return Err(0);
    }
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    let name = host.to_owned();
    std::thread::spawn(move || {
        let result = (name.as_str(), port).to_socket_addrs().map(|rows| {
            let mut ips = Vec::new();
            for ip in rows.map(|a| a.ip()).filter(|ip| tailnet(*ip)) {
                if !ips.contains(&ip) { ips.push(ip); }
            }
            ips
        });
        ACTIVE.fetch_sub(1, Ordering::Release);
        let _ = tx.send(result);
    });
    rx.recv_timeout(deadline.saturating_duration_since(Instant::now())).ok()
        .and_then(Result::ok).filter(|ips| !ips.is_empty()).ok_or(0)
}

fn pin(command: &mut Command, url: &tauri::Url, ips: &[IpAddr]) {
    let host = url.host_str().unwrap();
    let port = url.port_or_known_default().unwrap();
    command.args(["--disable", "--noproxy", "*"]);
    if host.trim_matches(['[', ']']).parse::<IpAddr>().is_err() {
        let addrs = ips.iter().map(|ip| match ip {
            IpAddr::V4(v) => v.to_string(), IpAddr::V6(v) => format!("[{v}]"),
        }).collect::<Vec<_>>().join(",");
        command.arg("--resolve").arg(format!("{host}:{port}:{addrs}"));
    }
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
pub fn pin_destination(command: &mut Command, url: &tauri::Url, allow_local: bool) -> Result<(), u16> {
    if allow_local && url.scheme() == "http" && url.host_str().is_some_and(|s| s.trim_matches(['[', ']']).parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback())) {
        command.args(["--disable", "--noproxy", "*"]);
        return Ok(());
    }
    pin(command, url, &destinations(url, Instant::now() + TIMEOUT)?);
    Ok(())
}

// The bearer enters the OS curl process over stdin. No redirects, proxies or curlrc.
pub fn post(remote: &Remote, action: &str, token: &str, body: Option<Value>) -> Result<Value, u16> {
    let url = endpoint(remote, action);
    let deadline = Instant::now() + TIMEOUT;
    let ips = destinations(&url, deadline)?;
    post_addresses(&url, action, token, body, &ips, deadline, &AtomicBool::new(false)).map(|(body, _)| body)
}

fn post_addresses(url: &tauri::Url, action: &str, token: &str, body: Option<Value>, ips: &[IpAddr], deadline: Instant, cancelled: &AtomicBool) -> Result<(Value, IpAddr), u16> {
    try_destinations(ips, deadline, cancelled, |ip, left, connect| {
        post_address(url, action, token, body.as_ref(), ip, left, connect)
    })
}

fn try_destinations<T>(
    ips: &[IpAddr], deadline: Instant, cancelled: &AtomicBool,
    mut attempt: impl FnMut(IpAddr, Duration, Duration) -> Result<T, u16>,
) -> Result<(T, IpAddr), u16> {
    for (index, ip) in ips.iter().enumerate() {
        let left = deadline.saturating_duration_since(Instant::now());
        if left < Duration::from_millis(1) || cancelled.load(Ordering::Acquire) { return Err(0); }
        let connect = left / (ips.len() - index) as u32;
        match attempt(*ip, left, connect) {
            Err(CONNECT_FAILED) => continue,
            result => return result.map(|v| (v, *ip)),
        }
    }
    Err(0)
}

const CONNECT_FAILED: u16 = 1002;

fn before_tls_failure(code: Option<i32>, handshake_time: &str) -> bool {
    matches!(code, Some(7 | 28 | 35 | 60)) && handshake_time.parse::<f64>() == Ok(0.0)
}

fn system_curl() -> Result<Command, u16> {
    #[cfg(windows)]
    let command = {
        use std::os::windows::process::CommandExt;
        let root = std::env::var_os("SystemRoot").ok_or(0u16)?;
        let mut curl = Command::new(std::path::PathBuf::from(root).join("System32/curl.exe"));
        curl.creation_flags(0x08000000);
        curl
    };
    #[cfg(not(windows))]
    let command = Command::new("/usr/bin/curl");
    Ok(command)
}

fn post_address(url: &tauri::Url, action: &str, token: &str, body: Option<&Value>, ip: IpAddr, left: Duration, connect: Duration) -> Result<Value, u16> {
    let mut command = system_curl()?;
    pin(&mut command, url, &[ip]);
    command.arg("--connect-timeout").arg(format!("{:.3}", connect.as_secs_f64().max(0.001)));
    let mut child = command
        .args([
            "--silent",
            "--proto",
            "=https",
            "--max-time",
            &format!("{:.3}", left.as_secs_f64()),
            "--max-filesize",
            "4096",
            "--header",
            "@-",
            "--header",
            "Content-Type: application/json",
            "--write-out",
            "\n%{time_appconnect} %{http_code}",
            "--data-binary",
        ])
        .arg(body.map(|value| value.to_string()).unwrap_or_default())
        .arg("--")
        .arg(url.as_str())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| 0u16)?;
    let sent = writeln!(
        child.stdin.take().ok_or(0u16)?,
        "Authorization: Bearer {token}"
    );
    // Older system curl versions only enforce --max-filesize for known lengths.
    let output = bounded_reply(child.stdout.take().ok_or(0u16)?);
    if output.is_err() || sent.is_err() {
        let _ = child.kill();
    }
    let exit = child.wait().map_err(|_| 0u16)?;
    if sent.is_err() { return Err(0); }
    let output = output?;
    let reply = std::str::from_utf8(&output).map_err(|_| 0u16)?;
    let (body, status) = reply.rsplit_once('\n').ok_or(0u16)?;
    let (connected, status) = status.split_once(' ').ok_or(0u16)?;
    if !exit.success() {
        return Err(if before_tls_failure(exit.code(), connected) { CONNECT_FAILED } else { 0 });
    }
    if body.len() > 4096 { return Err(0); }
    let status = status.parse::<u16>().map_err(|_| 0u16)?;
    if status != 200 {
        // Only a missing identity on a stable Hub permits automatic recovery.
        // Ordinary 401s from older Hubs cannot distinguish rotation from revocation.
        if status == 401 && action == "receipt-code"
            && serde_json::from_str::<Value>(body).ok().is_some_and(|v| v["code"] == "device_not_enrolled") {
            return Err(DEVICE_NOT_ENROLLED);
        }
        return Err(status);
    }
    serde_json::from_str(body).map_err(|_| 0)
}

fn bounded_reply(reader: impl Read) -> Result<Vec<u8>, u16> {
    // Allow a bounded curl timing/status trailer. post_address also checks the body limit.
    let mut output = Vec::new();
    reader.take(4161).read_to_end(&mut output).map_err(|_| 0u16)?;
    if output.len() > 4160 { Err(0) } else { Ok(output) }
}

pub fn device_token(
    store: &SettingsStore,
    remote: &Remote,
    kind: &str,
    rejected: Option<&str>,
) -> Result<String, ()> {
    enroll_device(store, remote, kind, rejected).map_err(|_| ())
}

#[derive(Debug, PartialEq, Eq)]
pub enum EnrollmentError {
    Transient,
    Permanent,
}

impl From<u16> for EnrollmentError {
    fn from(status: u16) -> Self {
        match status {
            0 | 404 | 405 | 408 | 409 | 425 | 429 | 500..=599 => Self::Transient,
            _ => Self::Permanent,
        }
    }
}

#[cfg(test)]
std::thread_local! { pub(super) static ENROLL_REQUESTS: std::cell::Cell<u32> = const { std::cell::Cell::new(0) }; }

pub fn enroll_device(
    store: &SettingsStore,
    remote: &Remote,
    kind: &str,
    rejected: Option<&str>,
) -> Result<String, EnrollmentError> {
    device_token_with(store, remote, kind, rejected, None, |body| {
        #[cfg(test)]
        ENROLL_REQUESTS.set(ENROLL_REQUESTS.get() + 1);
        post(remote, "enroll", &remote.token, Some(body))
    })
}

// Dropping the supervisor may abandon DNS, but must let a submitted enrollment
// finish saving its one-time reply. The network request has a single deadline.
#[derive(Default)]
pub struct EnrollmentWork {
    pub cancelled: AtomicBool,
    commit: std::sync::Mutex<()>,
}

impl EnrollmentWork {
    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::Release);
        drop(self.commit.lock().unwrap());
    }
}

fn probe_tls(url: &tauri::Url, ip: IpAddr, budget: Duration) -> Result<(), u16> {
    let mut curl = system_curl()?;
    pin(&mut curl, url, &[ip]);
    // No credentials or state changes. Any HTTP status proves the TLS handshake
    // succeeded for this hostname, including the enrollment route's HEAD 405.
    let result = curl.args(["--silent", "--head", "--proto", "=https", "--output",
        if cfg!(windows) { "NUL" } else { "/dev/null" }, "--write-out", "%{time_appconnect}",
        "--max-time", &format!("{:.3}", budget.as_secs_f64().max(0.001)), "--", url.as_str()])
        .stdin(Stdio::null()).stderr(Stdio::null()).output().map_err(|_| 0u16)?;
    if result.status.success() || std::str::from_utf8(&result.stdout).ok()
        .and_then(|s| s.parse::<f64>().ok()).is_some_and(|s| s > 0.0) { Ok(()) } else { Err(CONNECT_FAILED) }
}

pub fn prepare_remote(store: &SettingsStore, remote: &Remote, rejected: Option<&str>, work: &EnrollmentWork) -> Result<(String, IpAddr), EnrollmentError> {
    let deadline = Instant::now() + TIMEOUT;
    let url = endpoint(remote, "enroll");
    let ips = destinations(&url, deadline)?;
    let cancelled = &work.cancelled;
    let mut selected = None;
    let token = device_token_with(store, remote, service_kind(), rejected, Some(work), |body| {
        let (reply, ip) = post_addresses(&url, "enroll", &remote.token, Some(body), &ips, deadline, cancelled)?;
        selected = Some(ip);
        Ok(reply)
    })?;
    // A cached credential skips enrollment. When DNS returns several candidates,
    // verify the TLS handshake before binding the browser to one numeric address.
    let selected = match selected {
        Some(ip) => ip,
        None if ips.len() == 1 => ips[0],
        None => try_destinations(&ips, deadline, cancelled, |ip, _, budget| probe_tls(&url, ip, budget))?.1,
    };
    Ok((token, selected))
}

fn device_token_with(
    store: &SettingsStore,
    remote: &Remote,
    kind: &str,
    rejected: Option<&str>,
    work: Option<&EnrollmentWork>,
    enroll: impl FnOnce(Value) -> Result<Value, u16>,
) -> Result<String, EnrollmentError> {
    let closed = store.enrollment_closed.lock().unwrap();
    if *closed {
        return Err(EnrollmentError::Transient);
    }
    if let Some(token) = store
        .device_token(remote, kind)
        .map_err(|_| EnrollmentError::Permanent)?
    {
        if Some(token.as_str()) != rejected {
            return Ok(token);
        }
    }
    let _commit = work.map(|work| work.commit.lock().unwrap());
    if work.is_some_and(|work| work.cancelled.load(Ordering::Acquire)) {
        return Err(EnrollmentError::Transient);
    }
    let reply = enroll(json!({"kind": kind, "name": device_name(remote)}))?;
    let token = reply["device_token"]
        .as_str()
        .ok_or(EnrollmentError::Permanent)?
        .to_owned();
    store.save_device_token(remote, kind, token.clone())
        .map_err(|_| EnrollmentError::Permanent)?;
    Ok(token)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::{Role, Selection};

    #[test]
    fn f6_shared_token_change_preserves_only_the_same_device_credential() {
        let home = tempfile::tempdir().unwrap();
        let (store, _) = SettingsStore::load(home.path());
        store.apply(Selection::Remote, "https://hub.test", "old", |_| Ok(())).unwrap();
        let (store, Role::Remote(first)) = SettingsStore::load(home.path()) else { panic!("remote") };
        store.save_device_token(&first, "viewer", "issued".into()).unwrap();

        store.apply(Selection::Remote, "https://HUB.test:443/", "new", |_| Ok(())).unwrap();
        let (store, Role::Remote(remote)) = SettingsStore::load(home.path()) else { panic!("remote") };
        assert_eq!(remote.token, "new");
        assert_eq!(remote.device_id, first.device_id);
        let cached = device_token_with(&store, &remote, "viewer", None, None, |_| {
            panic!("shared-token changes must not trigger enrollment")
        });
        assert_eq!(cached.as_deref(), Ok("issued"));
        assert_eq!(store.device_token(&remote, "agent"), Ok(None));
        let mut other = remote.clone();
        other.device_id = format!("mac-{}", uuid::Uuid::new_v4().simple());
        assert!(store.device_token(&other, "viewer").is_err());
        assert!(store.save_device_token(&other, "viewer", "wrong".into()).is_err());

        store.apply(Selection::Remote, "https://hub.test:8443", "new", |_| Ok(())).unwrap();
        let (store, Role::Remote(next)) = SettingsStore::load(home.path()) else { panic!("remote") };
        assert_eq!(store.device_token(&next, "viewer"), Ok(None));
        assert!(store.device_token(&remote, "viewer").is_err());
        assert!(store.save_device_token(&remote, "viewer", "late".into()).is_err());
    }

    #[test]
    fn f6_shared_token_change_during_enrollment_keeps_the_one_time_reply() {
        let home = tempfile::tempdir().unwrap();
        let (store, _) = SettingsStore::load(home.path());
        store.apply(Selection::Remote, "https://hub.test", "old", |_| Ok(())).unwrap();
        let (store, Role::Remote(remote)) = SettingsStore::load(home.path()) else { panic!("remote") };
        device_token_with(&store, &remote, "agent", None, None, |_| {
            store.apply(Selection::Remote, "https://hub.test", "new", |_| Ok(())).unwrap();
            Ok(json!({"device_token": "one-time"}))
        }).unwrap();
        let (store, Role::Remote(saved)) = SettingsStore::load(home.path()) else { panic!("remote") };
        assert_eq!(saved.token, "new");
        assert_eq!(store.device_token(&saved, "agent").unwrap().as_deref(), Some("one-time"));
    }

    #[test]
    fn quit_waits_until_a_submitted_enrollment_is_saved() {
        let home = tempfile::tempdir().unwrap();
        let (store, _) = SettingsStore::load(home.path());
        store.apply(Selection::Remote, "https://hub.test", "shared", |_| Ok(())).unwrap();
        let (store, Role::Remote(remote)) = SettingsStore::load(home.path()) else { panic!("remote") };
        let work = EnrollmentWork::default();
        let (started, submitted) = std::sync::mpsc::channel();
        std::thread::scope(|scope| {
            scope.spawn(|| device_token_with(&store, &remote, "viewer", None, Some(&work), |_| {
                started.send(()).unwrap();
                while !work.cancelled.load(Ordering::Acquire) { std::thread::yield_now(); }
                Ok(json!({"device_token": "durable-token"}))
            }).unwrap());
            submitted.recv_timeout(Duration::from_secs(2)).unwrap();
            work.cancel();
            assert_eq!(store.device_token(&remote, "viewer").unwrap().as_deref(), Some("durable-token"));
        });
    }

    #[test]
    fn catalog_allows_only_explicit_local_http_or_tailnet_https() {
        for (url, local, allowed) in [
            ("http://127.0.0.1:3993", true, true),
            ("http://127.0.0.1:3993", false, false),
            ("http://100.64.0.7", true, false),
            ("https://100.64.0.7", false, true),
            ("https://192.0.2.1", true, false),
        ] {
            let url = tauri::Url::parse(url).unwrap();
            assert_eq!(pin_destination(&mut Command::new("curl"), &url, local).is_ok(), allowed);
        }
    }

    #[test]
    fn retries_only_pre_tls_failures_inside_one_deadline() {
        for code in [7, 28, 35, 60] {
            assert!(before_tls_failure(Some(code), "0.000000"));
            assert!(!before_tls_failure(Some(code), "0.010000"));
        }
        let ips = ["100.64.0.1".parse().unwrap(), "100.64.0.2".parse().unwrap()];
        let deadline = Instant::now() + TIMEOUT;
        let cancel = AtomicBool::new(false);
        let result = try_destinations(&ips, deadline, &cancel, |ip, left, connect| {
            if ip == ips[0] { assert!(connect < left); Err(CONNECT_FAILED) } else { Ok(()) }
        });
        assert_eq!(result, Ok(((), ips[1])));
        let failed: Result<((), _), _> = try_destinations(&ips, deadline, &cancel, |ip, _, _| {
            assert_eq!(ip, ips[0]);
            Err(403)
        });
        assert_eq!(failed, Err(403));
        cancel.store(true, Ordering::Release);
        let stopped: Result<((), _), _> = try_destinations(&ips, deadline, &cancel, |_, _, _| panic!("cancelled"));
        assert_eq!(stopped, Err(0));
    }

    #[test]
    fn bounds_unknown_length_responses_before_buffering() {
        assert!(bounded_reply(&[0u8; 4160][..]).is_ok());
        assert_eq!(bounded_reply(std::io::repeat(0)), Err(0));
    }

    #[test]
    fn enrollment_accepts_only_tailnet_destinations() {
        for address in ["100.64.0.1", "100.127.255.254", "fd7a:115c:a1e0::1"] {
            assert!(tailnet(address.parse().unwrap()));
        }
        for address in [
            "100.128.0.1",
            "192.168.1.1",
            "127.0.0.1",
            "::1",
            "2001:db8::1",
        ] {
            assert!(!tailnet(address.parse().unwrap()));
        }
    }

    #[test]
    fn enroll_once_and_rotate_only_the_rejected_credential() {
        let home = tempfile::tempdir().unwrap();
        let (store, _) = SettingsStore::load(home.path());
        store
            .apply(Selection::Remote, "https://hub.test", "shared", |_| Ok(()))
            .unwrap();
        let (store, Role::Remote(remote)) = SettingsStore::load(home.path()) else {
            panic!("remote")
        };
        let first = device_token_with(&store, &remote, "viewer", None, None, |body| {
            assert_eq!(body["kind"], "viewer");
            assert!(!body["name"].as_str().unwrap().is_empty());
            Ok(json!({"device_token": "first"}))
        })
        .unwrap();
        assert!(device_token_with(&store, &remote, "viewer", Some(&first), None, |_| Err(503)).is_err());
        assert_eq!(
            store.device_token(&remote, "viewer").unwrap().as_deref(),
            Some("first")
        );
        let next = device_token_with(&store, &remote, "viewer", Some(&first), None, |_| {
            Ok(json!({"device_token": "rotated"}))
        })
        .unwrap();
        assert_eq!(next, "rotated");
        assert_eq!(
            device_token_with(&store, &remote, "viewer", Some(&first), None, |_| panic!(
                "double rotation"
            ))
            .unwrap(),
            next
        );
    }

    #[test]
    fn cached_bearer_survives_restart_and_is_scoped_to_the_saved_remote() {
        let home = tempfile::tempdir().unwrap();
        let (store, _) = SettingsStore::load(home.path());
        store
            .apply(Selection::Remote, "https://hub.test", "shared", |_| Ok(()))
            .unwrap();
        let (store, Role::Remote(remote)) = SettingsStore::load(home.path()) else {
            panic!("remote")
        };
        store
            .save_device_token(&remote, "viewer", "issued-private".to_owned())
            .unwrap();
        let (store, _) = SettingsStore::load(home.path());
        assert_eq!(
            device_token(&store, &remote, "viewer", Some("old")).unwrap(),
            "issued-private"
        );
        *store.enrollment_closed.lock().unwrap() = true;
        let calls = ENROLL_REQUESTS.get();
        assert!(device_token(&store, &remote, "viewer", Some("issued-private")).is_err());
        assert_eq!(ENROLL_REQUESTS.get(), calls);
        assert!(store.device_token(&remote, "agent").unwrap().is_none());
        assert!(!serde_json::to_string(&store.mode_view())
            .unwrap()
            .contains("issued-private"));
        assert!(!serde_json::to_string(&store.view())
            .unwrap()
            .contains("issued-private"));
        store
            .apply(Selection::Remote, "https://another.test", "shared", |_| {
                Ok(())
            })
            .unwrap();
        assert!(store
            .save_device_token(&remote, "viewer", "stale".to_owned())
            .is_err());
        let (store, Role::Remote(next)) = SettingsStore::load(home.path()) else {
            panic!("remote")
        };
        assert!(store.device_token(&next, "viewer").unwrap().is_none());
    }
}
