use crate::enrollment;
use crate::service::Status;
use crate::settings::{Remote, Role, SettingsStore};
use serde::Serialize;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::Url;

#[derive(Default)]
pub struct Pairing {
    agent: Option<Remote>,
    viewer: bool,
    attempts: u8,
    in_flight: bool,
    retry_at: Option<Instant>,
}

impl Pairing {
    pub fn service_changed(&mut self, role: &Role, status: Status) {
        self.agent = match role {
            Role::Remote(remote) if matches!(status, Status::Running | Status::AgentRestarting) => {
                self.viewer = enrollment::service_kind() == "viewer";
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
    viewer: bool,
}

impl Attempt {
    #[cfg(test)]
    pub fn try_begin(pairing: &Arc<Mutex<Pairing>>, now: Instant) -> Option<Self> {
        Self::begin_episode(pairing, now, false)
    }

    pub fn begin_episode(pairing: &Arc<Mutex<Pairing>>, now: Instant, fresh: bool) -> Option<Self> {
        let mut state = pairing.try_lock().ok()?;
        if state.in_flight || state.retry_at.is_some_and(|at| now < at) {
            return None;
        }
        if fresh || state.attempts >= 3 { state.attempts = 0; }
        let remote = state.agent.clone()?;
        state.attempts += 1;
        state.in_flight = true;
        Some(Self {
            pairing: Arc::clone(pairing),
            remote,
            viewer: state.viewer,
        })
    }

    pub fn issue(self, store: &SettingsStore) -> Result<Grant, ()> {
        let remote = &self.remote;
        let kind = if self.viewer { "viewer" } else { "agent" };
        let token = enrollment::device_token(store, remote, kind, None)?;
        let issue = |token: &str| enrollment::post(remote, "receipt-code", token, None);
        let reply = match issue(&token) {
            Err(enrollment::DEVICE_NOT_ENROLLED) => issue(&enrollment::device_token(
                store,
                remote,
                kind,
                Some(&token),
            )?),
            other => other,
        }
        .map_err(|_| ())?;
        let code = reply["code"].as_str().ok_or(())?;
        if code.len() != 16 || !code.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(());
        }
        Ok(Grant {
            target: remote.device_id.clone(),
            code: code.to_owned(),
        })
    }
}

impl Drop for Attempt {
    fn drop(&mut self) {
        let mut state = self.pairing.lock().unwrap();
        state.in_flight = false;
        state.retry_at = match state.attempts {
            1 => Some(Instant::now() + Duration::from_secs(1)),
            2 => Some(Instant::now() + Duration::from_secs(2)),
            3 => Some(Instant::now() + Duration::from_secs(3)),
            _ => None,
        };
    }
}

#[derive(Serialize)]
pub struct Grant {
    target: String,
    code: String,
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
        assert!(Attempt::try_begin(&pairing, now + Duration::from_secs(60)).is_some());
        pairing.lock().unwrap().new_load();
        assert!(Attempt::try_begin(&pairing, now).is_some());
    }

    #[test]
    fn remote_pairing_includes_receipt_only_desktops() {
        let page = remote().address();
        let role = Role::Remote(remote());
        for status in [Status::Starting, Status::Running, Status::AgentRestarting, Status::Failed] {
            let pairing = Arc::new(Mutex::new(Pairing::default()));
            let eligible = matches!(status, Status::Running | Status::AgentRestarting);
            pairing.lock().unwrap().service_changed(&role, status);
            assert_eq!(pairing.lock().unwrap().has_agent_for(&page), eligible);
            let attempt = Attempt::try_begin(&pairing, Instant::now());
            assert_eq!(attempt.is_some(), eligible);
            if let Some(attempt) = attempt {
                assert_eq!(attempt.viewer, !cfg!(target_os = "macos"));
            }
        }
    }

    #[test]
    fn receipt_request_uses_saved_origin_and_device() {
        let url = enrollment::endpoint(&remote(), "receipt-code");
        assert_eq!(
            url.as_str(),
            "https://hub.test:8443/api/agents/mac-123/receipt-code"
        );
    }
}
