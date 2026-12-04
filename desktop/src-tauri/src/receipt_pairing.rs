use crate::service::Status;
use crate::settings::{Remote, Role};
use serde::{Deserialize, Serialize};
use std::io::Write;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::Url;

#[derive(Default)]
pub struct Pairing {
    agent: Option<Remote>,
    attempts: u8,
    in_flight: bool,
    retry_at: Option<Instant>,
}

impl Pairing {
    pub fn service_changed(&mut self, role: &Role, status: Status) {
        self.agent = match role {
            Role::Remote(remote) if cfg!(target_os = "macos") && status == Status::Running => {
                Some(remote.clone())
            }
            _ => None,
        };
    }

    pub fn has_agent_for(&self, page: &Url) -> bool {
        self.agent
            .as_ref()
            .is_some_and(|agent| agent.address().origin() == page.origin())
    }

    pub fn new_load(&mut self) {
        self.attempts = 0;
        self.retry_at = None;
        // A worker from the previous document still owns its in-flight slot.
    }
}

pub struct Attempt {
    pairing: Arc<Mutex<Pairing>>,
    pub remote: Remote,
}

impl Attempt {
    pub fn try_begin(pairing: &Arc<Mutex<Pairing>>, now: Instant) -> Option<Self> {
        let mut state = pairing.try_lock().ok()?;
        if state.in_flight || state.attempts >= 3 || state.retry_at.is_some_and(|at| now < at) {
            return None;
        }
        let remote = state.agent.clone()?;
        state.attempts += 1;
        state.in_flight = true;
        Some(Self {
            pairing: Arc::clone(pairing),
            remote,
        })
    }

    pub fn issue(self) -> Result<Grant, ()> {
        issue(&self.remote)
    }
}

impl Drop for Attempt {
    fn drop(&mut self) {
        let mut state = self.pairing.lock().unwrap();
        state.in_flight = false;
        state.retry_at = match state.attempts {
            1 => Some(Instant::now() + Duration::from_secs(1)),
            2 => Some(Instant::now() + Duration::from_secs(2)),
            _ => None,
        };
    }
}

#[derive(Serialize)]
pub struct Grant {
    target: String,
    code: String,
}

fn request_parts(remote: &Remote) -> (Url, String) {
    let mut url = remote.address();
    url.path_segments_mut()
        .expect("validated HTTPS hub")
        .clear()
        .extend(["api", "agents", &remote.device_id, "receipt-code"]);
    (url, format!("Authorization: Bearer {}\n", remote.token))
}

fn issue(remote: &Remote) -> Result<Grant, ()> {
    #[derive(Deserialize)]
    struct Reply {
        code: String,
    }
    let (url, authorization) = request_parts(remote);
    // Disable curlrc and redirects. Credentials go through stdin, never argv.
    let mut child = Command::new("/usr/bin/curl")
        .args([
            "--disable",
            "--silent",
            "--fail",
            "--proto",
            "=https",
            "--max-time",
            "5",
            "--max-filesize",
            "1024",
            "--header",
            "@-",
            "--data",
            "",
            "--",
        ])
        .arg(url.as_str())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| ())?;
    let written = child
        .stdin
        .take()
        .ok_or(())?
        .write_all(authorization.as_bytes());
    let reply = child.wait_with_output().map_err(|_| ())?;
    if written.is_err() || !reply.status.success() {
        return Err(());
    }
    let Reply { code } = serde_json::from_slice(&reply.stdout).map_err(|_| ())?;
    if code.len() != 16 || !code.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(());
    }
    Ok(Grant {
        target: remote.device_id.clone(),
        code,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn remote() -> Remote {
        Remote {
            url: "https://hub.test:8443/".into(),
            token: "private-token".into(),
            device_id: "mac-123".into(),
            mac_agent: Default::default(),
        }
    }

    fn running_agent() -> Arc<Mutex<Pairing>> {
        Arc::new(Mutex::new(Pairing {
            agent: Some(remote()),
            ..Pairing::default()
        }))
    }

    #[test]
    fn reload_preserves_the_in_flight_slot_until_the_worker_finishes() {
        let pairing = running_agent();
        let now = Instant::now();
        let worker = Attempt::try_begin(&pairing, now).unwrap();
        assert!(Attempt::try_begin(&pairing, now).is_none());
        pairing.lock().unwrap().new_load();
        assert!(Attempt::try_begin(&pairing, now).is_none());
        drop(worker);
        assert!(Attempt::try_begin(&pairing, now).is_some());
    }

    #[test]
    fn three_attempts_per_load_with_backoff_after_completion() {
        let pairing = running_agent();
        let mut now = Instant::now();
        for delay in [Duration::from_secs(1), Duration::from_secs(2)] {
            let worker = Attempt::try_begin(&pairing, now).unwrap();
            let before_finish = Instant::now();
            drop(worker);
            let after_finish = Instant::now();
            let deadline = pairing.lock().unwrap().retry_at.unwrap();
            assert!((before_finish + delay..=after_finish + delay).contains(&deadline));
            assert!(Attempt::try_begin(&pairing, deadline - Duration::from_nanos(1)).is_none());
            now = deadline;
        }
        drop(Attempt::try_begin(&pairing, now).unwrap());
        assert!(Attempt::try_begin(&pairing, now + Duration::from_secs(60)).is_none());
        pairing.lock().unwrap().new_load();
        assert!(Attempt::try_begin(&pairing, now).is_some());
    }

    #[test]
    fn remote_pairing_requires_a_running_packaged_agent() {
        let pairing = Arc::new(Mutex::new(Pairing::default()));
        let page = remote().address();
        let role = Role::Remote(remote());
        for status in [Status::Starting, Status::Running, Status::Failed] {
            let eligible = cfg!(target_os = "macos") && status == Status::Running;
            pairing.lock().unwrap().service_changed(&role, status);
            assert_eq!(pairing.lock().unwrap().has_agent_for(&page), eligible);
            assert_eq!(Attempt::try_begin(&pairing, Instant::now()).is_some(), eligible);
        }
    }

    #[test]
    fn receipt_request_uses_saved_origin_device_and_private_header() {
        let (url, authorization) = request_parts(&remote());
        assert_eq!(
            url.as_str(),
            "https://hub.test:8443/api/agents/mac-123/receipt-code"
        );
        assert_eq!(authorization, "Authorization: Bearer private-token\n");
    }
}
