use crate::settings::{Remote, SettingsStore};
use serde_json::{json, Value};
use std::io::Write;
use std::net::{IpAddr, ToSocketAddrs};
use std::process::{Command, Stdio};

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

fn tailnet(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => u32::from(ip) >> 22 == u32::from_be_bytes([100, 64, 0, 0]) >> 22,
        IpAddr::V6(ip) => ip.segments()[..3] == [0xfd7a, 0x115c, 0xa1e0],
    }
}

// The bearer enters the OS curl process over stdin. No redirects, proxies or curlrc.
pub fn post(remote: &Remote, action: &str, token: &str, body: Option<Value>) -> Result<Value, u16> {
    let url = endpoint(remote, action);
    let host = url.host_str().ok_or(0u16)?.trim_matches(['[', ']']);
    let port = url.port_or_known_default().ok_or(0u16)?;
    let destination = (host, port)
        .to_socket_addrs()
        .map_err(|_| 0u16)?
        .find(|addr| tailnet(addr.ip()))
        .ok_or(0u16)?;
    #[cfg(windows)]
    let mut command = {
        use std::os::windows::process::CommandExt;
        let root = std::env::var_os("SystemRoot").ok_or(0u16)?;
        let mut curl = Command::new(std::path::PathBuf::from(root).join("System32/curl.exe"));
        curl.creation_flags(0x08000000);
        curl
    };
    #[cfg(not(windows))]
    let mut command = Command::new("/usr/bin/curl");
    command.arg("--disable");
    if host.parse::<IpAddr>().is_err() {
        let ip = match destination.ip() {
            IpAddr::V4(ip) => ip.to_string(),
            IpAddr::V6(ip) => format!("[{ip}]"),
        };
        command.arg("--resolve").arg(format!("{host}:{port}:{ip}"));
    }
    let mut child = command
        .args([
            "--silent",
            "--noproxy",
            "*",
            "--proto",
            "=https",
            "--max-time",
            "5",
            "--max-filesize",
            "4096",
            "--header",
            "@-",
            "--header",
            "Content-Type: application/json",
            "--write-out",
            "\n%{http_code}",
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
    let output = child.wait_with_output().map_err(|_| 0u16)?;
    if sent.is_err() || !output.status.success() {
        return Err(0);
    }
    let reply = std::str::from_utf8(&output.stdout).map_err(|_| 0u16)?;
    let (body, status) = reply.rsplit_once('\n').ok_or(0u16)?;
    let status = status.parse::<u16>().map_err(|_| 0u16)?;
    if status != 200 {
        return Err(status);
    }
    serde_json::from_str(body).map_err(|_| 0)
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
            0 | 408 | 425 | 429 | 500..=599 => Self::Transient,
            _ => Self::Permanent,
        }
    }
}

pub fn enroll_device(
    store: &SettingsStore,
    remote: &Remote,
    kind: &str,
    rejected: Option<&str>,
) -> Result<String, EnrollmentError> {
    device_token_with(store, remote, kind, rejected, |body| {
        post(remote, "enroll", &remote.token, Some(body))
    })
}

fn device_token_with(
    store: &SettingsStore,
    remote: &Remote,
    kind: &str,
    rejected: Option<&str>,
    enroll: impl FnOnce(Value) -> Result<Value, u16>,
) -> Result<String, EnrollmentError> {
    let _guard = store.enrollment_lock.lock().unwrap();
    if let Some(token) = store
        .device_token(remote, kind)
        .map_err(|_| EnrollmentError::Permanent)?
    {
        if Some(token.as_str()) != rejected {
            return Ok(token);
        }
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
        let first = device_token_with(&store, &remote, "viewer", None, |body| {
            assert_eq!(body["kind"], "viewer");
            assert!(!body["name"].as_str().unwrap().is_empty());
            Ok(json!({"device_token": "first"}))
        })
        .unwrap();
        assert!(device_token_with(&store, &remote, "viewer", Some(&first), |_| Err(503)).is_err());
        assert_eq!(
            store.device_token(&remote, "viewer").unwrap().as_deref(),
            Some("first")
        );
        let next = device_token_with(&store, &remote, "viewer", Some(&first), |_| {
            Ok(json!({"device_token": "rotated"}))
        })
        .unwrap();
        assert_eq!(next, "rotated");
        assert_eq!(
            device_token_with(&store, &remote, "viewer", Some(&first), |_| panic!(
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
