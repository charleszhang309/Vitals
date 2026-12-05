use crate::{is_local_hub_page, permits_dashboard_page, DashboardOrigin, HubSession};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, Instant};
use tauri::ipc::CommandScope;
use tauri::webview::{PageLoadEvent, PageLoadPayload};
use tauri::{Manager, State, Url, WebviewWindow};

#[derive(Clone)]
enum Credential {
    Managed(String),
    External(PathBuf),
}

impl Credential {
    fn read(self) -> Result<String, ()> {
        match self {
            Self::Managed(secret) => Ok(secret),
            Self::External(path) => {
                let mut secret = String::new();
                std::fs::File::open(path)
                    .map_err(|_| ())?
                    .take(257)
                    .read_to_string(&mut secret)
                    .map_err(|_| ())?;
                if secret.is_empty()
                    || secret.len() > 256
                    || !secret.bytes().all(|b| b.is_ascii_graphic())
                {
                    return Err(());
                }
                Ok(secret)
            }
        }
    }
}

struct Target {
    address: SocketAddr,
    credential: Credential,
    attempts: u8,
}

impl Target {
    fn external(url: &Url, path: &Path) -> Option<Self> {
        if !is_local_hub_page(url) {
            return None;
        }
        let address = url.socket_addrs(|| None).ok()?.into_iter().next()?;
        Some(Self {
            address,
            credential: Credential::External(path.to_owned()),
            attempts: 0,
        })
    }
}

#[derive(Default)]
struct Pairing {
    target: Option<Target>,
    in_flight: bool,
}

static PAIRING: Mutex<Pairing> = Mutex::new(Pairing {
    target: None,
    in_flight: false,
});

pub fn sidecar_secret(address: SocketAddr) -> String {
    let secret = uuid::Uuid::new_v4().simple().to_string();
    PAIRING.lock().unwrap().target = Some(Target {
        address,
        credential: Credential::Managed(secret.clone()),
        attempts: 0,
    });
    secret
}

// Reuse the proven connection for the existing status poll. A new listener cannot
// answer on that connection even if it serves the same label and URL.
enum ExternalConnection {
    Unverified,
    Verified(TcpStream),
    Retry,
}

static EXTERNAL_SOCKET: Mutex<ExternalConnection> = Mutex::new(ExternalConnection::Unverified);

pub fn invalidate_external_connection() {
    *EXTERNAL_SOCKET.lock().unwrap() = ExternalConnection::Retry;
}

pub fn poll_external(url: &Url) -> Option<bool> {
    poll_connection(&mut EXTERNAL_SOCKET.lock().unwrap(), url)
}

fn poll_connection(socket: &mut ExternalConnection, url: &Url) -> Option<bool> {
    let stream = match socket {
        ExternalConnection::Unverified => return None,
        ExternalConnection::Retry => {
            *socket = ExternalConnection::Unverified;
            return Some(false);
        }
        ExternalConnection::Verified(stream) => stream,
    };
    let result = (|| {
        let address = stream.peer_addr().map_err(|_| ())?;
        if !url.socket_addrs(|| None).map_err(|_| ())?.contains(&address) { return Err(()); }
        let request = format!("GET /api/setup/status HTTP/1.1\r\nHost: {address}\r\n\r\n");
        let reply = request_json(stream, &request, Instant::now() + Duration::from_millis(350))?;
        if reply["service"] == "Vitals" { Ok(()) } else { Err(()) }
    })();
    if result.is_err() { *socket = ExternalConnection::Unverified; }
    Some(result.is_ok())
}

pub fn attach_external(url: &Url, pairing_root: &Path) -> bool {
    let target = url.port_or_known_default().and_then(|port| {
        Target::external(url, &pairing_root.join(port.to_string()).join("host.secret"))
    }).filter(|target| {
        let verified = target.credential.clone().read().and_then(|secret| issue_connection(target.address, secret));
        let ok = verified.is_ok();
        *EXTERNAL_SOCKET.lock().unwrap() = match verified {
            Ok((_, stream)) => ExternalConnection::Verified(stream),
            Err(_) => ExternalConnection::Unverified,
        };
        ok
    });
    let verified = target.is_some();
    PAIRING.lock().unwrap().target = target;
    verified
}

pub fn verify_external_navigation(url: &Url) -> bool {
    let candidate = PAIRING.lock().unwrap().target.as_ref().and_then(|target| {
        let Credential::External(path) = &target.credential else { return None };
        Target::external(url, path).filter(|next| next.address == target.address)
    });
    candidate.is_some_and(|target| target.credential.read().and_then(|secret| issue(target.address, secret)).is_ok())
}

impl Pairing {
    fn begin(&mut self, page: &Url, hub: HubSession) -> Option<(SocketAddr, Credential)> {
        let target = self.target.as_mut()?;
        let origin = Url::parse(&format!("http://{}", target.address))
            .ok()?
            .origin();
        if self.in_flight
            || target.attempts >= 3
            || !matches!(
                (&target.credential, hub),
                (Credential::External(_), HubSession::External)
                    | (Credential::Managed(_), HubSession::Managed)
            )
            || !is_local_hub_page(page)
            || page.origin() != origin
        {
            return None;
        }
        self.in_flight = true;
        target.attempts += 1;
        Some((target.address, target.credential.clone()))
    }
}

pub fn on_load(window: &WebviewWindow, load: &PageLoadPayload<'_>) {
    let url = load.url();
    if !is_local_hub_page(url)
        || !matches!(url.path(), "/" | "/index.html")
        || *window.state::<Mutex<HubSession>>().lock().unwrap() == HubSession::Inactive
    {
        return;
    }
    if matches!(load.event(), PageLoadEvent::Started) {
        if let Some(target) = &mut PAIRING.lock().unwrap().target {
            target.attempts = 0;
        }
        return;
    }
    let origin = serde_json::json!(url.origin().ascii_serialization());
    let script = include_str!("host_session.js");
    let _ = window.eval(format!("if (location.origin === {origin}) {{ {script} }}"));
}

#[cfg(windows)]
fn hmac_sha256(key: &[u8], message: &[u8]) -> Result<[u8; 32], ()> {
    #[link(name = "bcrypt")]
    extern "system" {
        fn BCryptHash(
            algorithm: *mut std::ffi::c_void,
            key: *const u8,
            key_len: u32,
            data: *const u8,
            data_len: u32,
            digest: *mut u8,
            digest_len: u32,
        ) -> i32;
    }
    // Windows 10+ CNG pseudo-handle BCRYPT_HMAC_SHA256_ALG_HANDLE.
    let mut digest = [0; 32];
    let status = unsafe {
        BCryptHash(
            0xb1usize as _,
            key.as_ptr(),
            key.len() as u32,
            message.as_ptr(),
            message.len() as u32,
            digest.as_mut_ptr(),
            32,
        )
    };
    if status < 0 {
        Err(())
    } else {
        Ok(digest)
    }
}

#[cfg(target_os = "macos")]
fn hmac_sha256(key: &[u8], message: &[u8]) -> Result<[u8; 32], ()> {
    #[link(name = "System")]
    extern "C" {
        fn CCHmac(
            algorithm: u32,
            key: *const u8,
            key_len: usize,
            data: *const u8,
            data_len: usize,
            digest: *mut u8,
        );
    }
    let mut digest = [0; 32];
    // CommonCrypto kCCHmacAlgSHA256.
    unsafe {
        CCHmac(
            2,
            key.as_ptr(),
            key.len(),
            message.as_ptr(),
            message.len(),
            digest.as_mut_ptr(),
        )
    };
    Ok(digest)
}

#[cfg(not(any(windows, target_os = "macos")))]
fn hmac_sha256(_: &[u8], _: &[u8]) -> Result<[u8; 32], ()> {
    Err(())
}

fn proof(secret: &str, role: &str, first: &str, second: &str) -> Result<String, ()> {
    use std::fmt::Write;
    let digest = hmac_sha256(
        secret.as_bytes(),
        format!("{role}|{first}|{second}").as_bytes(),
    )?;
    let mut hex = String::with_capacity(64);
    for byte in digest {
        write!(hex, "{byte:02x}").unwrap();
    }
    Ok(hex)
}

#[derive(serde::Deserialize)]
pub struct RestartTicket {
    expires: u64,
    signature: String,
}

pub fn allows_restart(page: &Url, ticket: &RestartTicket) -> bool {
    let pairing = PAIRING.lock().unwrap();
    let Some(Target { credential: Credential::Managed(secret), address, .. }) = &pairing.target else { return false };
    let Ok(elapsed) = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH) else { return false };
    valid_restart(page, ticket, *address, secret, elapsed.as_secs())
}

fn valid_restart(page: &Url, ticket: &RestartTicket, address: SocketAddr, secret: &str, now: u64) -> bool {
    page.port_or_known_default() == Some(address.port()) && ticket.expires >= now && ticket.expires <= now + 20
        && proof(secret, "restart", &address.port().to_string(), &ticket.expires.to_string())
            .is_ok_and(|expected| matches_proof(&expected, &ticket.signature))
}

fn matches_proof(expected: &str, supplied: &str) -> bool {
    if expected.len() != supplied.len() {
        return false;
    }
    let mut difference = 0;
    for (a, b) in expected.bytes().zip(supplied.bytes()) {
        difference |= std::hint::black_box(a ^ b);
    }
    difference == 0
}

fn hex64(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|b| b.is_ascii_hexdigit())
}

fn exchange(
    secret: &str,
    client_nonce: &str,
    channel: &str,
    mut post: impl FnMut(&str, Value) -> Result<Value, ()>,
) -> Result<String, ()> {
    let challenge = post("challenge", json!({ "client_nonce": client_nonce }))?;
    let server_nonce = challenge["server_nonce"].as_str().ok_or(())?;
    let (random, observed) = server_nonce.split_once('@').ok_or(())?;
    // Both sides derive this from the same open TCP connection. A challenge
    // forwarded from a different listener authenticates a different socket.
    if observed != channel || !hex64(random) {
        return Err(());
    }
    let expected = proof(secret, "hub", client_nonce, server_nonce)?;
    if !matches_proof(&expected, challenge["hub_proof"].as_str().ok_or(())?) {
        return Err(());
    }
    let reply = post(
        "code",
        json!({
            "client_nonce": client_nonce,
            "server_nonce": server_nonce,
            "desktop_proof": proof(secret, "desktop", server_nonce, client_nonce)?,
        }),
    )?;
    let code = reply["code"]
        .as_str()
        .filter(|value| hex64(value))
        .ok_or(())?;
    Ok(code.to_owned())
}

fn body_length(headers: &[u8]) -> Result<usize, ()> {
    let mut lines = std::str::from_utf8(headers).map_err(|_| ())?.split("\r\n");
    if !lines.next().is_some_and(|s| s.starts_with("HTTP/1.1 200 ")) {
        return Err(());
    }
    let mut length = None;
    for line in lines {
        let (name, value) = line.split_once(':').ok_or(())?;
        if name.eq_ignore_ascii_case("transfer-encoding") {
            return Err(());
        }
        if name.eq_ignore_ascii_case("content-length") {
            if length.is_some() {
                return Err(());
            }
            length = Some(value.trim().parse().map_err(|_| ())?);
        }
    }
    length.ok_or(())
}

fn post(
    stream: &mut TcpStream,
    address: SocketAddr,
    path: &str,
    body: Value,
    deadline: Instant,
) -> Result<Value, ()> {
    let body = body.to_string();
    let request = format!("POST /api/host/{path} HTTP/1.1\r\nHost: {address}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}", body.len());
    request_json(stream, &request, deadline)
}

fn request_json(stream: &mut TcpStream, request: &str, deadline: Instant) -> Result<Value, ()> {
    stream
        .set_write_timeout(Some(deadline.saturating_duration_since(Instant::now())))
        .map_err(|_| ())?;
    stream.write_all(request.as_bytes()).map_err(|_| ())?;
    // Starlette JSONResponse always supplies Content-Length. Read exactly one
    // bounded reply so the second POST stays on the authenticated connection.
    let mut reply = Vec::new();
    let mut frame = None;
    let mut chunk = [0; 1024];
    loop {
        stream
            .set_read_timeout(Some(deadline.saturating_duration_since(Instant::now())))
            .map_err(|_| ())?;
        let read = stream.read(&mut chunk).map_err(|_| ())?;
        if read == 0 || reply.len() + read > 4096 {
            return Err(());
        }
        reply.extend_from_slice(&chunk[..read]);
        if frame.is_none() {
            if let Some(end) = reply.windows(4).position(|s| s == b"\r\n\r\n") {
                let start = end + 4;
                let size = body_length(&reply[..end])?;
                if size > 4096 - start {
                    return Err(());
                }
                frame = Some((start, start + size));
            }
        }
        if let Some((start, end)) = frame {
            if reply.len() >= end {
                if reply.len() != end {
                    return Err(());
                }
                return serde_json::from_slice(&reply[start..end]).map_err(|_| ());
            }
        }
    }
}

fn issue(address: SocketAddr, secret: String) -> Result<String, ()> {
    issue_connection(address, secret).map(|(code, _)| code)
}

fn issue_connection(address: SocketAddr, secret: String) -> Result<(String, TcpStream), ()> {
    let timeout = Duration::from_secs(3);
    let deadline = Instant::now() + timeout;
    let mut stream = TcpStream::connect_timeout(&address, timeout).map_err(|_| ())?;
    let local = stream.local_addr().map_err(|_| ())?;
    let channel = format!(
        "{},{}/{},{}",
        local.ip(),
        local.port(),
        address.ip(),
        address.port()
    );
    let nonce = uuid::Uuid::new_v4().simple().to_string();
    let code = exchange(&secret, &nonce, &channel, |path, body| {
        post(&mut stream, address, path, body, deadline)
    })?;
    Ok((code, stream))
}

#[tauri::command]
pub async fn request_host_code(
    window: WebviewWindow,
    active: State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    hub: State<'_, Mutex<HubSession>>,
) -> Result<String, ()> {
    let page = window.url().map_err(|_| ())?;
    if !permits_dashboard_page(window.label(), &page, &active, scope.allows()) {
        return Err(());
    }
    let session = *hub.lock().unwrap();
    let (address, credential) = PAIRING.lock().unwrap().begin(&page, session).ok_or(())?;
    tauri::async_runtime::spawn_blocking(move || {
        let result = credential.read().and_then(|secret| issue(address, secret));
        PAIRING.lock().unwrap().in_flight = false;
        result
    })
    .await
    .map_err(|_| ())?
}

#[cfg(test)]
mod tests {
    #[test]
    fn navigation_failure_triggers_the_existing_reattach_transition_once() {
        let url = Url::parse("http://127.0.0.1:3993/").unwrap();
        let mut connection = ExternalConnection::Retry;
        assert_eq!(poll_connection(&mut connection, &url), Some(false));
        assert_eq!(poll_connection(&mut connection, &url), None);
    }

    use super::*;

    #[test]
    fn attempts_are_serial_bounded_and_address_bound() {
        let mut state = Pairing::default();
        let page = Url::parse("http://[::1]:3993/").unwrap();
        assert!(state.begin(&page, HubSession::Managed).is_none());
        state.target = Some(Target {
            address: "[::1]:3993".parse().unwrap(),
            credential: Credential::Managed("secret".into()),
            attempts: 0,
        });
        for other in [
            "http://127.0.0.1:3993/",
            "http://[::1]:3994/",
            "https://hub.test/",
        ] {
            assert!(state
                .begin(&Url::parse(other).unwrap(), HubSession::Managed)
                .is_none());
        }
        for _ in 0..3 {
            assert!(state.begin(&page, HubSession::Managed).is_some());
            assert!(state.begin(&page, HubSession::Managed).is_none());
            state.in_flight = false;
        }
        assert!(state.begin(&page, HubSession::Managed).is_none());
    }

    #[test]
    fn external_dashboard_requires_a_readable_pairing_credential() {
        let temp = tempfile::tempdir().unwrap();
        let page = Url::parse("http://127.0.0.1:3993/").unwrap();
        assert!(!attach_external(&page, temp.path()));
    }

    #[test]
    fn external_pairing_reads_current_file_only_for_its_loopback_origin() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("host.secret");
        let page = Url::parse("http://127.0.0.1/").unwrap();
        let other = Url::parse("http://127.0.0.1:3993/").unwrap();
        let remote = Url::parse("https://hub.test/").unwrap();
        assert!(Target::external(&remote, &path).is_none());
        let mut state = Pairing {
            target: Target::external(&page, &path),
            in_flight: false,
        };
        assert!(state.begin(&page, HubSession::Inactive).is_none());
        assert!(state.begin(&page, HubSession::Managed).is_none());
        assert!(state.begin(&other, HubSession::External).is_none());
        let (address, credential) = state.begin(&page, HubSession::External).unwrap();
        assert_eq!(address, "127.0.0.1:80".parse().unwrap());
        assert!(credential.clone().read().is_err());
        for value in ["first", "rotated"] {
            std::fs::write(&path, value).unwrap();
            assert_eq!(credential.clone().read().unwrap(), value);
        }
        for invalid in ["", "bad\r\nheader", &"a".repeat(257)] {
            std::fs::write(&path, invalid).unwrap();
            assert!(credential.clone().read().is_err());
        }
    }

    #[test]
    fn restart_tickets_check_port_signature_and_expiration() {
        let page = Url::parse("http://127.0.0.1:19874/").unwrap();
        let address = "127.0.0.1:19874".parse().unwrap();
        let secret = "fixture";
        let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_secs();
        for (expires, valid) in [(now + 10, true), (now - 1, false), (now + 90, false)] {
            let signature = proof(&secret, "restart", "19874", &expires.to_string()).unwrap();
            let ticket = RestartTicket { expires, signature };
            assert_eq!(valid_restart(&page, &ticket, address, secret, now), valid);
            assert!(!valid_restart(&Url::parse("http://127.0.0.1:19875").unwrap(), &ticket, address, secret, now));
        }
        assert!(!valid_restart(&page, &RestartTicket { expires: now + 10, signature: String::new() }, address, secret, now));
    }

    #[test]
    fn external_navigation_and_status_require_an_attached_listener() {
        let page = Url::parse("http://127.0.0.1:1/").unwrap();
        assert_ne!(poll_external(&page), Some(true));
        assert!(!verify_external_navigation(&page));
    }

    #[test]
    fn validates_fixed_length_success_reply() {
        assert_eq!(
            body_length(b"HTTP/1.1 200 OK\r\ncontent-length: 72"),
            Ok(72)
        );
        for invalid in [
            "HTTP/1.1 302 Found\r\nContent-Length: 72",
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked",
            "HTTP/1.1 200 OK\r\nContent-Length: 1\r\ncontent-length: 2",
            "HTTP/1.1 200 OK\r\nContent-Length: -1",
        ] {
            assert!(body_length(invalid.as_bytes()).is_err());
        }
    }

    #[test]
    fn desktop_sends_only_the_nonce_until_the_socket_and_hub_proof_match() {
        let client = "01".repeat(16);
        let real = "127.0.0.1,50000/127.0.0.1,3993";
        let other = "127.0.0.1,50000/127.0.0.1,3994";
        let nonce = format!("{}@{real}", "ab".repeat(32));
        let hub = "86817c09542c819502a193d03bc174e60e18f1bc4dfc5febc25bd45b4b76d26d";
        let desktop = "166420cd8beae014a865db7294742720183f812d148f01882e3e7edb630a6b57";
        // The wrong listener can return a made-up MAC, a reflected MAC, or a
        // genuine challenge from the real hub. None elicits a second POST.
        for (channel, supplied) in [(real, &"0".repeat(64)[..]), (real, desktop), (other, hub)] {
            let mut requests = Vec::new();
            assert!(exchange("fixture", &client, channel, |path, payload| {
                requests.push((path.to_owned(), payload));
                Ok(json!({"server_nonce": nonce, "hub_proof": supplied}))
            })
            .is_err());
            assert_eq!(
                requests,
                vec![("challenge".to_owned(), json!({"client_nonce": client}))]
            );
        }
        for code in ["wrong".to_owned(), "cd".repeat(32)] {
            let mut calls = 0;
            let result = exchange("fixture", &client, real, |path, payload| {
                calls += 1;
                match path {
                    "challenge" => {
                        assert_eq!(payload, json!({"client_nonce": client}));
                        Ok(json!({"server_nonce": nonce, "hub_proof": hub}))
                    }
                    "code" => {
                        assert_eq!(
                            payload,
                            json!({"client_nonce": client, "server_nonce": nonce,
                                                  "desktop_proof": desktop})
                        );
                        Ok(json!({"code": code}))
                    }
                    _ => panic!("unexpected request"),
                }
            });
            assert_eq!(calls, 2);
            assert_eq!(result.ok(), hex64(&code).then_some(code));
        }
    }
}
