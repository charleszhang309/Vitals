#[cfg(target_os = "macos")]
use crate::settings::Remote;
use crate::settings::{Role, SettingsStore};
use serde_json::Value;
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::time::{Duration, Instant};
use tauri::{AppHandle, Manager, Url};

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Status {
    Starting,
    AgentRestarting,
    Running,
    External,
    Stopped,
    Occupied,
    Failed,
    #[cfg(windows)]
    VersionMismatch,
    Unconfigured,
}

impl Status {
    pub fn can_start(self) -> bool {
        matches!(self, Self::Stopped | Self::Failed | Self::Occupied)
    }

    pub fn can_stop(self, role: &Role) -> bool {
        matches!(self, Self::Starting | Self::Running | Self::AgentRestarting)
            || (self == Self::Failed && matches!(role, Role::Remote(_)))
    }
}

pub enum Operation {
    Start,
    Stop,
    Restart,
    Configure(Role),
    Quit,
}

enum Probe {
    Free,
    Busy,
    Vitals(Option<String>),
}

const PROBE_TIMEOUT: Duration = Duration::from_millis(350);

fn probe_reply(
    deadline: Instant,
    now: impl Fn() -> Instant,
    mut read: impl FnMut(Duration, &mut [u8]) -> io::Result<usize>,
) -> Option<Value> {
    let mut reply = [0; 4096];
    let mut used = 0;
    while used < reply.len() {
        let remaining = deadline.saturating_duration_since(now());
        if remaining.is_zero() {
            return None;
        }
        let count = read(remaining, &mut reply[used..]).ok()?;
        if count == 0 {
            break;
        }
        used += count;
    }
    if now() >= deadline {
        return None;
    }
    let (headers, body) = std::str::from_utf8(&reply[..used]).ok()?.split_once("\r\n\r\n")?;
    if headers.starts_with("HTTP/1.1 200 ") || headers.starts_with("HTTP/1.0 200 ") {
        return serde_json::from_str(body).ok();
    }
    None
}

struct HubStartup {
    instance: String,
    deadline: Instant,
    #[cfg(windows)]
    retried: bool,
}

#[cfg(windows)]
#[derive(Debug, PartialEq, Eq)]
enum VersionDecision {
    Pending,
    Ready,
    Restart,
    Reinstall,
}

#[cfg(windows)]
fn version_decision(desktop: &str, hub: Option<&str>, retried: bool) -> VersionDecision {
    match hub {
        None => VersionDecision::Pending,
        Some(hub) if hub == desktop => VersionDecision::Ready,
        Some(_) if !retried => VersionDecision::Restart,
        Some(_) => VersionDecision::Reinstall,
    }
}

#[cfg(windows)]
struct HubJob {
    handle: std::os::windows::io::OwnedHandle,
    assignment_warned: bool,
}

#[cfg(windows)]
impl HubJob {
    fn new() -> io::Result<Self> {
        use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
        use windows_sys::Win32::System::JobObjects::{
            CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };

        // Default security attributes give the desktop a non-inheritable handle.
        let handle = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }
        let handle = unsafe { OwnedHandle::from_raw_handle(handle) };
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | windows_sys::Win32::System::JobObjects::JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        let configured = unsafe {
            SetInformationJobObject(
                handle.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of_val(&limits) as u32,
            )
        };
        if configured == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            handle,
            assignment_warned: false,
        })
    }

    fn assign(&mut self, child: &Child, home: &Path) {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::JobObjects::AssignProcessToJobObject;

        let assigned =
            unsafe { AssignProcessToJobObject(self.handle.as_raw_handle(), child.as_raw_handle()) };
        if assigned == 0 && !self.assignment_warned {
            self.assignment_warned = true;
            log_hub_warning(
                home,
                &format!(
                    "Could not assign Vitals hub to the desktop job: {}",
                    io::Error::last_os_error()
                ),
            );
        }
    }
}

const LOG_LIMIT: u64 = 5 * 1024 * 1024;
// A final chunk from a stopping child can arrive after its successor starts.
static LOG_WRITE: std::sync::Mutex<()> = std::sync::Mutex::new(());

#[cfg(windows)]
fn log_hub_warning(home: &Path, warning: &str) {
    use windows_sys::Win32::Foundation::SYSTEMTIME;
    use windows_sys::Win32::System::SystemInformation::{GetLocalTime, GetSystemTime};
    use windows_sys::Win32::System::SystemServices::{
        TIME_ZONE_ID_DAYLIGHT, TIME_ZONE_ID_STANDARD,
    };
    use windows_sys::Win32::System::Time::{
        GetTimeZoneInformation, TIME_ZONE_ID_INVALID, TIME_ZONE_INFORMATION,
    };

    let mut time = SYSTEMTIME::default();
    let mut zone = TIME_ZONE_INFORMATION::default();
    let offset = unsafe {
        let state = GetTimeZoneInformation(&mut zone);
        if state == TIME_ZONE_ID_INVALID {
            GetSystemTime(&mut time);
            0
        } else {
            GetLocalTime(&mut time);
            -(zone.Bias
                + match state {
                    TIME_ZONE_ID_DAYLIGHT => zone.DaylightBias,
                    TIME_ZONE_ID_STANDARD => zone.StandardBias,
                    _ => 0,
                })
        }
    };
    let sign = if offset < 0 { '-' } else { '+' };
    let minutes = offset.unsigned_abs();
    let prefix = format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}{sign}{:02}:{:02} WARNING desktop.service: ",
        time.wYear,
        time.wMonth,
        time.wDay,
        time.wHour,
        time.wMinute,
        time.wSecond,
        time.wMilliseconds,
        minutes / 60,
        minutes % 60
    );
    let message = warning
        .split('\n')
        .map(|line| format!("{prefix}{line}\n"))
        .collect::<String>();
    eprint!("{message}");
    let _ = append_log(&home.join("desktop-hub.log"), message.as_bytes(), LOG_LIMIT);
}

fn append_log(path: &Path, mut bytes: &[u8], limit: u64) -> io::Result<()> {
    let _guard = LOG_WRITE.lock().unwrap_or_else(|error| error.into_inner());
    loop {
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .read(true)
            .open(path)?;
        let size = file.metadata()?.len();
        if size >= limit {
            let old = path.with_extension("log.old");
            if size > limit {
                // Older releases could leave an arbitrarily large log. Keep its recent tail.
                file.seek(SeekFrom::End(-(limit as i64)))?;
                let mut tail = tempfile::NamedTempFile::new_in(path.parent().unwrap())?;
                io::copy(&mut file.take(limit), &mut tail)?;
                tail.persist(old)?;
                fs::OpenOptions::new().write(true).open(path)?.set_len(0)?;
            } else {
                drop(file);
                fs::rename(path, old)?;
            }
            continue;
        }
        let count = bytes.len().min((limit - size) as usize);
        file.write_all(&bytes[..count])?;
        bytes = &bytes[count..];
        if bytes.is_empty() {
            return Ok(());
        }
    }
}

fn child_log(path: PathBuf) -> io::Result<io::PipeWriter> {
    append_log(&path, &[], LOG_LIMIT)?;
    let (mut reader, writer) = io::pipe()?;
    std::thread::Builder::new()
        .name("vitals-log".into())
        .spawn(move || {
            let mut buffer = [0; 8192];
            let mut failed = false;
            loop {
                match reader.read(&mut buffer) {
                    Ok(0) => break,
                    Ok(n) => {
                        let result = append_log(&path, &buffer[..n], LOG_LIMIT);
                        if !failed {
                            if let Err(error) = &result {
                                eprintln!("Could not write Vitals desktop log: {error}");
                            }
                        }
                        // Keep draining the child even when the disk is full.
                        failed = result.is_err();
                    }
                    Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                    Err(_) => break,
                }
            }
        })?;
    Ok(writer)
}

pub struct Hub {
    home: PathBuf,
    sidecar: PathBuf,
    dev_project: Option<PathBuf>,
    address: SocketAddr,
    port_override: Option<u16>,
    child: Option<Child>,
    starting: Option<HubStartup>,
    // The supervisor owns this handle through every start, stop and restart.
    #[cfg(windows)]
    job: Option<HubJob>,
}

fn hub_address(config: &[u8], port_override: Option<u16>) -> SocketAddr {
    let config: Value =
        serde_json::from_slice(config.strip_prefix(b"\xef\xbb\xbf").unwrap_or(config))
            .unwrap_or(Value::Null);
    let port = port_override
        .or_else(|| {
            config["port"]
                .as_u64()
                .and_then(|port| u16::try_from(port).ok())
                .filter(|&port| port != 0)
        })
        .unwrap_or(3993);
    let loopback = match config["host"].as_str().and_then(|s| s.parse::<IpAddr>().ok()) {
        Some(ip) if ip.is_loopback() => ip,
        Some(IpAddr::V6(_)) => IpAddr::V6(Ipv6Addr::LOCALHOST),
        _ => IpAddr::V4(Ipv4Addr::LOCALHOST),
    };
    SocketAddr::new(loopback, port)
}

#[cfg(target_os = "macos")]
#[derive(serde::Deserialize, serde::Serialize)]
pub struct ScreenCaptureStatus {
    allowed: bool,
}

impl Hub {
    pub fn new(app: &AppHandle) -> Result<Self, Box<dyn std::error::Error>> {
        let parent = std::env::current_exe()?.parent().unwrap().to_owned();
        let sidecar = parent.join(if cfg!(windows) {
            "vitals-hub.exe"
        } else {
            "vitals-hub"
        });
        let (home, dev_project) = (app.path().app_local_data_dir()?, None);
        #[cfg(debug_assertions)]
        let (home, dev_project) = if !sidecar.is_file() {
            let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../..")
                .canonicalize()?;
            (root.clone(), Some(root))
        } else {
            (home, dev_project)
        };
        let home = desktop_home(home)?;
        let port_override = match std::env::var("VITALS_DESKTOP_PORT") {
            Ok(port) => Some(port.parse::<std::num::NonZeroU16>()?.get()),
            Err(std::env::VarError::NotPresent) => None,
            Err(error) => return Err(error.into()),
        };
        #[cfg(windows)]
        let job = match HubJob::new() {
            Ok(job) => Some(job),
            Err(error) => {
                log_hub_warning(&home, &format!("Could not create Vitals hub job: {error}"));
                None
            }
        };
        Ok(Self {
            address: hub_address(&[], port_override),
            home,
            sidecar,
            dev_project,
            port_override,
            child: None,
            starting: None,
            #[cfg(windows)]
            job,
        })
    }

    fn config_path(&self) -> PathBuf {
        self.home.join("config.json")
    }

    pub fn url(&self) -> Url {
        Url::parse(&format!("http://{}/", self.address)).expect("loopback hub URL")
    }

    fn probe(&self) -> Probe {
        match self.request_json("/api/setup/status") {
            Ok(Some(payload)) if payload["service"] == "Vitals" => {
                Probe::Vitals(payload["instance"].as_str().map(str::to_owned))
            }
            Ok(_) => Probe::Busy,
            Err(()) => Probe::Free,
        }
    }

    fn request_json(&self, path: &str) -> Result<Option<Value>, ()> {
        let deadline = Instant::now() + PROBE_TIMEOUT;
        let mut stream = match TcpStream::connect_timeout(&self.address, PROBE_TIMEOUT) {
            Ok(stream) => stream,
            // Windows may time out before it reports a closed local port. The hub
            // acquires exclusive listeners and the instance ID verifies ownership.
            Err(_) => return Err(()),
        };
        let request = format!(
            "GET {path} HTTP/1.0\r\nHost: {}\r\nConnection: close\r\n\r\n",
            self.address
        );
        let mut pending = request.as_bytes();
        while !pending.is_empty() {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() || stream.set_write_timeout(Some(remaining)).is_err() {
                return Ok(None);
            }
            match stream.write(pending) {
                Ok(0) | Err(_) => return Ok(None),
                Ok(sent) => pending = &pending[sent..],
            }
        }
        Ok(probe_reply(deadline, Instant::now, |remaining, buffer| {
            stream.set_read_timeout(Some(remaining))?;
            stream.read(buffer)
        }))
    }

    fn command(
        &self,
        home: &Path,
        log_name: &str,
        module: &str,
        sidecar_args: &[&str],
    ) -> io::Result<Command> {
        fs::create_dir_all(home)?;
        let log = child_log(home.join(log_name))?;
        let mut command = if self.sidecar.is_file() {
            let mut command = Command::new(&self.sidecar);
            command.current_dir(home).args(sidecar_args);
            command
        } else if let Some(root) = &self.dev_project {
            let python = root.join(if cfg!(windows) {
                ".venv/Scripts/python.exe"
            } else {
                ".venv/bin/python"
            });
            let mut command = Command::new(python);
            command.current_dir(root).args(["-B", "-m", module]);
            command
        } else {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                "Vitals sidecar missing",
            ));
        };
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000); // CREATE_NO_WINDOW
        }
        #[cfg(target_os = "macos")]
        {
            use std::os::unix::process::CommandExt;
            // PyInstaller runs the frozen Python interpreter in a child of its bootloader.
            command.process_group(0);
        }
        command
            .stdin(Stdio::piped())
            .stdout(Stdio::from(log.try_clone()?))
            .stderr(Stdio::from(log))
            .env("PYTHONUTF8", "1");
        Ok(command)
    }

    #[cfg(target_os = "macos")]
    fn permission_status<T: serde::de::DeserializeOwned>(
        &self,
        module: &str,
        log_name: &str,
        sidecar_arg: &str,
        python_arg: &str,
    ) -> io::Result<T> {
        // Probe from the same executable and launch path as the remote Mac agent.
        let mut command = self.command(&self.home, log_name, module, &[sidecar_arg])?;
        if self.dev_project.is_some() {
            command.arg(python_arg);
        }
        let output = command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .output()?;
        if !output.status.success() {
            return Err(io::Error::other(
                "Vitals sidecar could not read macOS permissions",
            ));
        }
        Ok(serde_json::from_slice(&output.stdout)?)
    }

    #[cfg(target_os = "macos")]
    pub fn keyboard_control_status(&self) -> io::Result<crate::keyboard::Status> {
        let status: crate::keyboard::Status = self.permission_status(
            "mac_agent.keyboard_policy",
            "desktop-keyboard-permission.log",
            "--keyboard-status",
            "status",
        )?;
        let screen_capture = self
            .screen_capture_permission(false)
            .ok()
            .map(|status| status.allowed);
        Ok(status.with_regrant_hint(screen_capture))
    }

    #[cfg(target_os = "macos")]
    pub fn screen_capture_permission(&self, request: bool) -> io::Result<ScreenCaptureStatus> {
        let operation = if request {
            "--request-screen-capture"
        } else {
            "--screen-capture-status"
        };
        let status: ScreenCaptureStatus = self.permission_status(
            "mac_agent.screenshot",
            "desktop-screen-permission.log",
            operation,
            operation,
        )?;
        if request && !status.allowed {
            // On macOS versions that do not prompt, let the user grant access in System Settings.
            let open = |url| {
                Command::new("/usr/bin/open")
                    .arg(url)
                    .status()
                    .is_ok_and(|status| status.success())
            };
            if !open("x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_ScreenCapture") {
                open("x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension");
            }
        }
        Ok(status)
    }

    fn spawn(&mut self, instance: &str) -> io::Result<Child> {
        let child = self
            .command(&self.home, "desktop-hub.log", "backend.main", &[])?
            .arg("--config")
            .arg(self.config_path())
            .arg("--data-dir")
            .arg(self.home.join("data"))
            .arg("--port")
            .arg(self.address.port().to_string())
            .arg("--desktop-stdio")
            .env("VITALS_HOST_SECRET", crate::host_session::sidecar_secret(self.address))
            .env("VITALS_DESKTOP_JOB", if cfg!(windows) { "1" } else { "0" })
            .env("VITALS_DESKTOP_INSTANCE", instance)
            .spawn()?;
        #[cfg(windows)]
        if let Some(job) = &mut self.job {
            job.assign(&child, &self.home);
        }
        Ok(child)
    }

    fn start(&mut self) -> Status {
        self.address = hub_address(
            &fs::read(self.config_path()).unwrap_or_default(),
            self.port_override,
        );
        match self.probe() {
            Probe::Vitals(_) => return Status::External,
            Probe::Busy => return Status::Occupied,
            Probe::Free => {}
        }
        let instance = uuid::Uuid::new_v4().to_string();
        match self.spawn(&instance) {
            Ok(child) => self.child = Some(child),
            Err(error) => {
                eprintln!("Could not start Vitals hub: {error}");
                return Status::Failed;
            }
        }
        self.starting = Some(HubStartup {
            instance,
            deadline: Instant::now() + Duration::from_secs(30),
            #[cfg(windows)]
            retried: false,
        });
        Status::Starting
    }

    fn poll(&mut self, status: Status) -> Status {
        match status {
            Status::Starting => {
                if !child_running(&mut self.child) {
                    self.stop();
                    return if matches!(self.probe(), Probe::Vitals(_)) {
                        Status::External
                    } else {
                        Status::Failed
                    };
                }
                let startup = self.starting.as_ref().expect("hub startup");
                if matches!(self.probe(), Probe::Vitals(Some(found)) if found == startup.instance) {
                    #[cfg(windows)]
                    return self.check_version(startup.retried);
                    #[cfg(not(windows))]
                    {
                        self.starting = None;
                        return Status::Running;
                    }
                }
                self.wait_for_startup()
            }
            Status::Running if !child_running(&mut self.child) => {
                self.stop();
                Status::Failed
            }
            Status::External => match crate::host_session::poll_external(&self.url()) {
                Some(true) => Status::External,
                // Drop the origin grant before attempting to attach to a replacement.
                Some(false) => Status::Occupied,
                // Initial proof failed. The UI stays occupied until Start retries
                // the proof or the unverified listener goes away.
                None => match self.probe() {
                    Probe::Vitals(_) => Status::External,
                    Probe::Busy => Status::Occupied,
                    Probe::Free => Status::Stopped,
                },
            },
            Status::Occupied => match self.probe() {
                Probe::Vitals(_) => Status::External,
                Probe::Busy => Status::Occupied,
                Probe::Free => Status::Stopped,
            },
            _ => status,
        }
    }

    fn wait_for_startup(&mut self) -> Status {
        if Instant::now() >= self.starting.as_ref().expect("hub startup").deadline {
            self.stop();
            Status::Failed
        } else {
            Status::Starting
        }
    }

    #[cfg(windows)]
    fn check_version(&mut self, retried: bool) -> Status {
        let payload = self.request_json("/api/system/version").ok().flatten();
        let version = payload.as_ref().and_then(|body| body["version"].as_str());
        let desktop = env!("CARGO_PKG_VERSION");
        let decision = version_decision(desktop, version, retried);
        match decision {
            VersionDecision::Pending => self.wait_for_startup(),
            VersionDecision::Ready => {
                self.starting = None;
                Status::Running
            }
            VersionDecision::Restart | VersionDecision::Reinstall => {
                log_hub_warning(
                    &self.home,
                    &format!(
                        "Vitals desktop {desktop} and hub {} have different versions",
                        version.unwrap_or_default()
                    ),
                );
                self.stop();
                if decision == VersionDecision::Reinstall {
                    return Status::VersionMismatch;
                }
                let status = self.start();
                if let Some(startup) = &mut self.starting {
                    startup.retried = true;
                }
                status
            }
        }
    }

    fn stop(&mut self) {
        self.starting = None;
        stop_child(&mut self.child);
    }
}

pub fn desktop_home(default: PathBuf) -> io::Result<PathBuf> {
    match std::env::var_os("VITALS_DESKTOP_HOME") {
        Some(path) => std::path::absolute(path),
        None => Ok(default),
    }
}

fn child_running(child: &mut Option<Child>) -> bool {
    child
        .as_mut()
        .is_some_and(|child| matches!(child.try_wait(), Ok(None)))
}

fn stop_child(slot: &mut Option<Child>) {
    let Some(mut child) = slot.take() else {
        return;
    };
    drop(child.stdin.take());
    let deadline = Instant::now() + Duration::from_secs(8);
    while Instant::now() < deadline {
        match child.try_wait() {
            Ok(Some(_)) => {
                #[cfg(target_os = "macos")]
                if group_alive(child.id()) { break; }
                return;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(_) => break,
        }
    }
    #[cfg(target_os = "macos")]
    // The bootloader and its worker share this group even when the leader exits first.
    unsafe {
        libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL);
    }
    let _ = child.kill();
    let _ = child.wait();
    #[cfg(target_os = "macos")]
    {
        let deadline = Instant::now() + Duration::from_secs(2);
        while group_alive(child.id()) {
            if Instant::now() >= deadline {
                *slot = Some(child);
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}

#[cfg(target_os = "macos")]
fn group_alive(pid: u32) -> bool {
    unsafe { libc::kill(-(pid as libc::pid_t), 0) == 0 || io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH) }
}

#[derive(Default)]
struct EnrollmentRetry {
    delay: Duration,
    deadline: Option<Instant>,
}

impl EnrollmentRetry {
    fn after_error(&mut self, kind: &str, error: crate::enrollment::EnrollmentError) -> Status {
        if kind == "agent" && error == crate::enrollment::EnrollmentError::Transient {
            self.delay = (self.delay * 2).clamp(Duration::from_secs(5), Duration::from_secs(300));
            self.deadline = Some(Instant::now() + self.delay);
            Status::Starting
        } else {
            *self = Self::default();
            Status::Failed
        }
    }
}

#[cfg(any(target_os = "macos", test))]
#[derive(Default)]
struct AgentRestart {
    attempts: usize,
    deadline: Option<Instant>,
    stable_at: Option<Instant>,
}

#[cfg(any(target_os = "macos", test))]
impl AgentRestart {
    fn schedule(&mut self, now: Instant) -> Status {
        self.stable_at = None;
        let Some(&seconds) = [1, 2, 4, 8, 16].get(self.attempts) else {
            self.deadline = None;
            return Status::Failed;
        };
        self.attempts += 1;
        self.deadline = Some(now + Duration::from_secs(seconds));
        Status::AgentRestarting
    }

    fn spawned(&mut self, now: Instant) {
        self.deadline = None;
        self.stable_at = (self.attempts > 0).then(|| now + Duration::from_secs(60));
    }

    fn observe_running(&mut self, now: Instant) {
        if self.stable_at.is_some_and(|at| now >= at) {
            *self = Self::default();
        }
    }
}

struct PendingEnrollment {
    receive: Receiver<Result<(String, IpAddr), crate::enrollment::EnrollmentError>>,
    cancel: std::sync::Arc<crate::enrollment::EnrollmentWork>,
}

impl Drop for PendingEnrollment {
    fn drop(&mut self) {
        self.cancel.cancel();
    }
}

pub struct Supervisor {
    pending: Option<PendingEnrollment>,
    hub: Hub,
    role: Role,
    settings: SettingsStore,
    enrollment_retry: EnrollmentRetry,
    #[cfg(target_os = "macos")]
    agent_restart: AgentRestart,
    #[cfg(target_os = "macos")]
    agent_token: Option<String>,
    #[cfg(target_os = "macos")]
    home: PathBuf,
    #[cfg(target_os = "macos")]
    agent: Option<Child>,
}

impl Supervisor {
    pub fn new(hub: Hub, role: Role, _home: PathBuf, settings: SettingsStore) -> Self {
        Self {
            hub,
            role,
            settings,
            pending: None,
            enrollment_retry: EnrollmentRetry::default(),
            #[cfg(target_os = "macos")]
            agent_restart: AgentRestart::default(),
            #[cfg(target_os = "macos")]
            agent_token: None,
            #[cfg(target_os = "macos")]
            home: _home,
            #[cfg(target_os = "macos")]
            agent: None,
        }
    }

    #[cfg(target_os = "macos")]
    fn spawn_agent(&self, remote: &Remote, token: &str) -> io::Result<Child> {
        let enrolled = Remote { token: token.to_owned(), ..remote.clone() };
        let input = serde_json::to_vec(&enrolled.agent_payload())?;
        let mut child = Some(
            self.hub
                .command(
                    &self.home,
                    "desktop-agent.log",
                    "mac_agent.agent",
                    &["--mac-agent"],
                )?
                .arg("--desktop-stdio")
                .spawn()?,
        );
        let stdin = child
            .as_mut()
            .unwrap()
            .stdin
            .as_mut()
            .expect("agent input pipe");
        if let Err(error) = stdin
            .write_all(&input)
            .and_then(|()| stdin.write_all(b"\n"))
        {
            stop_child(&mut child);
            return Err(error);
        }
        Ok(child.unwrap())
    }

    fn start(&mut self) -> Status {
        match &self.role {
            Role::Hub => self.hub.start(),
            Role::Remote(remote) => {
                #[cfg(target_os = "macos")]
                if self.agent.is_some() { stop_child(&mut self.agent); if self.agent.is_some() { return Status::Failed; } }
                let kind = crate::enrollment::service_kind();
                #[cfg(target_os = "macos")]
                let rejected = self.agent_token.as_deref();
                #[cfg(not(target_os = "macos"))]
                let rejected = None;
                #[cfg(target_os = "macos")]
                if let Some(ip) = remote.address().host_str().and_then(|h| h.trim_matches(['[', ']']).parse::<IpAddr>().ok()) {
                    if let Ok(Some(token)) = self.settings.device_token(remote, kind) {
                        if Some(token.as_str()) != rejected {
                            *self.settings.browser_pin.lock().unwrap() = crate::enrollment::tailnet(ip).then(|| (remote.address(), ip));
                            return self.remote_ready(token);
                        }
                    }
                }
                // Reject public literals before creating a worker or trusting a cached bearer.
                if remote.address().host_str().and_then(|h| h.trim_matches(['[', ']']).parse::<IpAddr>().ok())
                    .is_some_and(|ip| !crate::enrollment::tailnet(ip)) {
                    return self.enrollment_retry.after_error(kind, crate::enrollment::EnrollmentError::Transient);
                }
                let remote = remote.clone();
                let rejected: Option<String> = rejected.map(str::to_owned);
                let store = self.settings.clone();
                let cancel = std::sync::Arc::new(crate::enrollment::EnrollmentWork::default());
                let flag = cancel.clone();
                let (send, receive) = std::sync::mpsc::channel();
                std::thread::spawn(move || {
                    let _ = send.send(crate::enrollment::prepare_remote(&store, &remote, rejected.as_deref(), &flag));
                });
                self.pending = Some(PendingEnrollment { receive, cancel });
                self.enrollment_retry.deadline = None;
                Status::Starting
            }
            Role::Unconfigured => Status::Unconfigured,
        }
    }

    fn remote_ready(&mut self, token: String) -> Status {
        #[cfg(target_os = "macos")]
        let Role::Remote(remote) = &self.role else { return Status::Failed };
        self.enrollment_retry = EnrollmentRetry::default();
        #[cfg(target_os = "macos")]
        match self.spawn_agent(remote, &token) {
            Ok(child) => {
                self.agent = Some(child);
                self.agent_token = Some(token);
                self.agent_restart.spawned(Instant::now());
            }
            Err(error) => {
                eprintln!("Could not start Vitals Mac agent: {error}");
                self.agent_token = None;
                return Status::Failed;
            }
        }
        #[cfg(not(target_os = "macos"))]
        drop(token);
        Status::Running
    }

    fn manual_start(&mut self) -> Status {
        #[cfg(target_os = "macos")]
        { self.agent_restart = AgentRestart::default(); }
        self.start()
    }

    fn stop(&mut self) {
        self.enrollment_retry = EnrollmentRetry::default();
        self.pending = None;
        self.hub.stop();
        #[cfg(target_os = "macos")]
        {
            stop_child(&mut self.agent);
            self.agent_token = None;
            self.agent_restart = AgentRestart::default();
        }
    }

    #[cfg(target_os = "macos")]
    fn poll_agent(&mut self, status: Status, now: impl Fn() -> Instant) -> Status {
        if status == Status::AgentRestarting {
            if !self.agent_restart.deadline.is_some_and(|at| now() >= at) {
                return status;
            }
            let Role::Remote(remote) = &self.role else { unreachable!() };
            // Receipt pairing may have rotated the bearer during backoff.
            // A process exit alone never authorizes enrollment or a token write.
            if let Ok(Some(token)) = self.settings.device_token(remote, "agent") {
                match self.spawn_agent(remote, &token) {
                    Ok(child) => {
                        self.agent = Some(child);
                        self.agent_token = Some(token);
                        self.agent_restart.spawned(now());
                        return Status::Running;
                    }
                    Err(error) => eprintln!("Could not restart Vitals Mac agent: {error}"),
                }
            }
            return self.agent_restart.schedule(now());
        }

        match self.agent.as_mut().map(Child::try_wait) {
            Some(Ok(None)) => {
                if self.agent_restart.stable_at.is_some() {
                    self.agent_restart.observe_running(now());
                }
                Status::Running
            }
            exit => {
                let stale = matches!(exit, Some(Ok(Some(code))) if code.code() == Some(79));
                let revoked = matches!(exit, Some(Ok(Some(code))) if code.code() == Some(78));
                let rejected = matches!(exit, Some(Ok(Some(code))) if code.code() == Some(77));
                stop_child(&mut self.agent);
                if self.agent.is_some() || revoked { return Status::Failed; }
                if stale {
                    let Role::Remote(remote) = &self.role else { return Status::Failed };
                    return match self.settings.device_token(remote, "agent") {
                        Ok(Some(saved)) if self.agent_token.as_ref() != Some(&saved) => self.remote_ready(saved),
                        _ => Status::Failed,
                    };
                }
                if rejected {
                    return self.start();
                }
                self.agent_token = None;
                self.agent_restart.schedule(now())
            }
        }
    }

    fn poll(&mut self, status: Status) -> Status {
        match self.role {
            Role::Hub => self.hub.poll(status),
            Role::Remote(ref remote) if self.pending.is_some() => {
                let result = match self.pending.as_ref().unwrap().receive.try_recv() {
                    Ok(result) => result,
                    Err(std::sync::mpsc::TryRecvError::Empty) => return Status::Starting,
                    Err(_) => Err(crate::enrollment::EnrollmentError::Transient),
                };
                self.pending = None;
                match result {
                    Ok((token, ip)) => {
                        *self.settings.browser_pin.lock().unwrap() = Some((remote.address(), ip));
                        self.remote_ready(token)
                    }
                    Err(error) => self.enrollment_retry.after_error(crate::enrollment::service_kind(), error),
                }
            }
            Role::Remote(_) if status == Status::Starting && self.enrollment_retry.deadline.is_some() => {
                self.start()
            }
            #[cfg(target_os = "macos")]
            Role::Remote(_) if matches!(status, Status::Running | Status::AgentRestarting) => {
                self.poll_agent(status, Instant::now)
            }
            _ => status,
        }
    }

    pub fn run(
        mut self,
        operations: Receiver<Operation>,
        mut report: impl FnMut(&Role, Status, &Url),
    ) {
        if self.role != Role::Unconfigured {
            report(&self.role, Status::Starting, &self.hub.url());
        }
        let mut status = self.start();
        if status != Status::Starting {
            report(&self.role, status, &self.hub.url());
        }
        loop {
            let refresh = if status == Status::Starting {
                self.enrollment_retry.deadline.map_or(Duration::from_millis(180), |deadline| {
                    deadline.saturating_duration_since(Instant::now())
                })
            } else {
                Duration::from_secs(2)
            };
            #[cfg(target_os = "macos")]
            let refresh = self.agent_restart.deadline.map_or(refresh, |at| {
                at.saturating_duration_since(Instant::now())
            });
            let next = match operations.recv_timeout(refresh) {
                Ok(Operation::Quit) | Err(RecvTimeoutError::Disconnected) => {
                    self.stop();
                    *self.settings.enrollment_closed.lock().unwrap() = true;
                    return;
                }
                // A listener with an External service label can fail the UI's pairing proof.
                // The bundled occupied page offers Start to retry after the operator fixes it.
                Ok(Operation::Start) if status.can_start() || status == Status::External => {
                    report(&self.role, Status::Starting, &self.hub.url());
                    status = Status::Starting;
                    self.manual_start()
                }
                Ok(Operation::Stop)
                    if matches!(status, Status::Starting | Status::AgentRestarting | Status::Running | Status::Failed) =>
                {
                    self.stop();
                    Status::Stopped
                }
                Ok(Operation::Restart) if status == Status::Running => {
                    report(&self.role, Status::Starting, &self.hub.url());
                    self.stop();
                    status = Status::Starting;
                    self.start()
                }
                Ok(Operation::Configure(role)) if self.role != role => {
                    report(&role, Status::Starting, &self.hub.url());
                    self.stop();
                    self.role = role;
                    status = Status::Starting;
                    self.start()
                }
                Err(RecvTimeoutError::Timeout) => self.poll(status),
                _ => status,
            };
            if next != status {
                report(&self.role, next, &self.hub.url());
                status = next;
            }
        }
    }
}

#[cfg(test)]
#[path = "test_beta6_fix_devices.rs"]
mod beta6_fix_devices;

#[cfg(test)]
mod f6_probe_tests {
    use super::*;

    #[test]
    fn slow_bytes_cannot_renew_the_probe_deadline() {
        let start = Instant::now();
        let now = std::cell::Cell::new(start + Duration::from_millis(50));
        let mut budgets = Vec::new();
        let reply = probe_reply(start + PROBE_TIMEOUT, || now.get(), |remaining, buffer| {
            budgets.push(remaining.as_millis());
            now.set(now.get() + Duration::from_millis(150));
            buffer[0] = b'H';
            Ok(1)
        });
        assert!(reply.is_none());
        assert_eq!(budgets, [300, 150]);
    }

    #[test]
    fn fragmented_response_must_finish_within_the_deadline() {
        let start = Instant::now();
        for late in [false, true] {
            let mut input = &b"HTTP/1.1 200 OK\r\n\r\n{\"service\":\"Vitals\"}"[..];
            let now = std::cell::Cell::new(start);
            let reply = probe_reply(start + PROBE_TIMEOUT, || now.get(), |_, buffer| {
                if input.is_empty() && late {
                    now.set(start + PROBE_TIMEOUT);
                }
                input.read(&mut buffer[..3])
            });
            if late {
                assert!(reply.is_none());
            } else {
                assert_eq!(reply.unwrap()["service"], "Vitals");
            }
        }
    }
}

#[cfg(test)]
mod hub_address_tests {
    use super::*;

    #[test]
    fn saved_port_and_loopback_address() {
        assert_eq!(hub_address(br#"{"host":"127.1.2.3","port":4242}"#, None).to_string(),
                   "127.1.2.3:4242");
        assert_eq!(
            hub_address(br#"{"port":4242,"host":"0.0.0.0"}"#, None).to_string(),
            "127.0.0.1:4242"
        );
        assert_eq!(
            hub_address(b"\xef\xbb\xbf{\"port\":80,\"host\":\"::\"}", None).to_string(),
            "[::1]:80"
        );
        assert_eq!(
            hub_address(br#"{"port":65535,"host":"::1"}"#, None).to_string(),
            "[::1]:65535"
        );
    }

    #[test]
    fn missing_and_invalid_ports_use_the_default() {
        for config in [
            "",
            "{",
            "{}",
            r#"{"port":"4242"}"#,
            r#"{"port":true}"#,
            r#"{"port":0}"#,
            r#"{"port":-1}"#,
            r#"{"port":65536}"#,
            r#"{"port":4242.0}"#,
        ] {
            assert_eq!(
                hub_address(config.as_bytes(), None).port(),
                3993,
                "{config}"
            );
        }
    }

    #[test]
    fn environment_override_wins_without_changing_the_address_family() {
        assert_eq!(
            hub_address(br#"{"port":4242,"host":"::1"}"#, Some(5050)).to_string(),
            "[::1]:5050"
        );
    }
}
