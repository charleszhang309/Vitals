use serde::{Deserialize, Serialize};
use std::fs::{self, File};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use tauri::Url;
use uuid::Uuid;

const SETTINGS_FILE: &str = "desktop-settings.json";
const INVALID_URL: &str = "主机地址必须是 HTTPS 服务地址，例如 https://vitals.example.com。";
const INVALID_TOKEN: &str = "请输入主机的配对令牌。令牌不能包含空白或非 ASCII 字符。";
const SAVE_FAILED: &str = "无法保存 Vitals 桌面设置。";
const INVALID_AGENT_PREFERENCES: &str =
    "设备名称和提醒事项列表最多 200 个字符，且不能包含控制字符。";

pub fn english_error(error: &'static str) -> &'static str {
    match error {
        INVALID_URL => "Enter the hub's HTTPS address, such as https://vitals.example.com.",
        INVALID_TOKEN => "Enter the hub's pairing token using ASCII characters without spaces.",
        SAVE_FAILED => "Could not save Vitals desktop settings.",
        INVALID_AGENT_PREFERENCES => "Use up to 200 characters each for the device and Reminders list names, without control characters.",
        _ => error,
    }
}

#[derive(Clone, Copy, Default, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Selection {
    #[default]
    Hub,
    Remote,
}

#[derive(Clone, PartialEq)]
pub enum Role {
    Hub,
    Remote(Remote),
    Unconfigured,
}

#[derive(Clone, Deserialize, PartialEq, Serialize)]
pub struct Remote {
    pub url: String,
    pub token: String,
    pub device_id: String,
    #[serde(skip)]
    pub mac_agent: MacAgentPreferences,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
#[serde(default)]
pub struct MacAgentPreferences {
    pub device_name: String,
    reminders_list: String,
}

impl MacAgentPreferences {
    fn normalized(self) -> Result<Self, &'static str> {
        let device_name = self.device_name.trim().to_owned();
        let reminders_list = self.reminders_list.trim().to_owned();
        if [&device_name, &reminders_list]
            .into_iter()
            .any(|value| value.chars().count() > 200 || value.chars().any(char::is_control))
        {
            return Err(INVALID_AGENT_PREFERENCES);
        }
        Ok(Self {
            device_name,
            reminders_list,
        })
    }
}

impl Remote {
    pub fn address(&self) -> Url {
        self.url.parse().expect("validated primary URL")
    }

    #[cfg(any(target_os = "macos", test))]
    pub fn agent_payload(&self) -> serde_json::Value {
        serde_json::json!({
            "server_url": self.url,
            "token": self.token,
            "device_id": self.device_id,
            "device_name": self.mac_agent.device_name,
            "reminders_list": (!self.mac_agent.reminders_list.is_empty()).then_some(&self.mac_agent.reminders_list),
        })
    }
}

#[derive(Clone, Default, Deserialize, Serialize)]
struct Settings {
    role: Selection,
    remote: Option<Remote>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    device_credential: Option<DeviceCredential>,
    #[serde(default)]
    mac_agent: MacAgentPreferences,
}

#[derive(Clone, Deserialize, Serialize)]
pub struct DeviceCredential {
    pub kind: String,
    pub device_token: String,
}

impl Settings {
    fn matches_device(&self, remote: &Remote) -> bool {
        // primary_url canonicalizes HTTPS origins on both apply and load.
        self.remote.as_ref().is_some_and(|saved| {
            saved.url == remote.url && saved.device_id == remote.device_id
        })
    }

    fn role(&self) -> Role {
        match (&self.role, &self.remote) {
            (Selection::Hub, _) => Role::Hub,
            (Selection::Remote, Some(remote)) => Role::Remote(Remote {
                mac_agent: self.mac_agent.clone(),
                ..remote.clone()
            }),
            (Selection::Remote, None) => Role::Unconfigured,
        }
    }
}

#[derive(Serialize)]
pub struct SettingsView {
    role: Option<Selection>,
    url: String,
    has_token: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    mac_agent: Option<MacAgentPreferences>,
}

#[derive(Serialize)]
pub struct DesktopModeView {
    mode: Selection,
    remote_url: String,
    has_token: bool,
    device_id: Option<String>,
}

#[derive(Clone)]
pub struct SettingsStore {
    pub browser_pin: Arc<Mutex<Option<(Url, std::net::IpAddr)>>>,
    path: PathBuf,
    settings: Arc<Mutex<Option<Settings>>>,
    // Holding this lock covers issuance through the durable credential save.
    pub enrollment_closed: Arc<Mutex<bool>>,
}

impl SettingsStore {
    pub fn remote_for(&self, page: &Url) -> Option<Remote> {
        let settings = self.settings.lock().unwrap();
        let settings = settings.as_ref()?;
        let remote = settings.remote.as_ref()?;
        (settings.role == Selection::Remote && remote.address().origin() == page.origin())
            .then(|| Remote { mac_agent: settings.mac_agent.clone(), ..remote.clone() })
    }

    pub fn device_token(&self, remote: &Remote, kind: &str) -> Result<Option<String>, ()> {
        let current = self.settings.lock().unwrap();
        let settings = current.as_ref().ok_or(())?;
        if settings.role != Selection::Remote || !settings.matches_device(remote) {
            return Err(());
        }
        Ok(settings.device_credential.as_ref().filter(|cred| cred.kind == kind)
            .map(|cred| cred.device_token.clone()))
    }

    pub fn save_device_token(&self, remote: &Remote, kind: &str, token: String) -> Result<(), ()> {
        let mut current = self.settings.lock().unwrap();
        let settings = current.as_ref().ok_or(())?;
        // A shared-token edit can race the one-time enrollment reply.
        if settings.role != Selection::Remote || !settings.matches_device(remote) || !valid_token(&token) {
            return Err(());
        }
        let next = Settings {
            device_credential: Some(DeviceCredential { kind: kind.to_owned(), device_token: token }),
            ..settings.clone()
        };
        save_settings(&self.path, &next).map_err(|_| ())?;
        *current = Some(next);
        Ok(())
    }

    pub fn load(home: &Path) -> (Self, Role) {
        let path = home.join(SETTINGS_FILE);
        let settings = match File::open(&path) {
            Ok(file) => match read_settings(file, &path) {
                Ok(settings) => Some(settings),
                Err(error) => {
                    eprintln!("Could not read Vitals desktop settings: {error}");
                    None
                }
            },
            Err(error) if error.kind() == io::ErrorKind::NotFound => Some(Settings::default()),
            Err(error) => {
                eprintln!("Could not open Vitals desktop settings: {error}");
                None
            }
        };
        let role = settings.as_ref().map_or(Role::Unconfigured, Settings::role);
        (
            Self {
                path,
                settings: Arc::new(Mutex::new(settings)),
                enrollment_closed: Arc::default(),
                browser_pin: Arc::default(),
            },
            role,
        )
    }

    pub fn view(&self) -> SettingsView {
        let settings = self.settings.lock().unwrap();
        let remote = settings
            .as_ref()
            .and_then(|settings| settings.remote.as_ref());
        SettingsView {
            role: settings.as_ref().map(|settings| settings.role),
            url: remote.map_or_else(String::new, |remote| remote.url.clone()),
            has_token: remote.is_some(),
            mac_agent: cfg!(target_os = "macos").then(|| {
                settings
                    .as_ref()
                    .map_or_else(MacAgentPreferences::default, |settings| {
                        settings.mac_agent.clone()
                    })
            }),
        }
    }

    pub fn mode_view(&self) -> DesktopModeView {
        let settings = self.settings.lock().unwrap();
        let mode = settings
            .as_ref()
            .map_or(Selection::Hub, |settings| settings.role);
        let remote = settings
            .as_ref()
            .and_then(|settings| settings.remote.as_ref());
        DesktopModeView {
            mode,
            remote_url: remote.map_or_else(String::new, |remote| remote.url.clone()),
            has_token: remote.is_some(),
            device_id: remote
                .filter(|_| mode == Selection::Remote)
                .map(|remote| remote.device_id.clone()),
        }
    }

    pub fn apply(
        &self,
        role: Selection,
        url: &str,
        token: &str,
        activate: impl FnOnce(Role) -> Result<(), &'static str>,
    ) -> Result<(), &'static str> {
        let mut current = self.settings.lock().unwrap();
        let previous = current
            .as_ref()
            .and_then(|settings| settings.remote.as_ref());
        let remote = match role {
            Selection::Hub => previous.cloned(),
            Selection::Remote => {
                let url = primary_url(url)?;
                let token = if token.is_empty() {
                    previous
                        .filter(|remote| remote.url == url)
                        .map(|remote| remote.token.clone())
                        .ok_or(INVALID_TOKEN)?
                } else if valid_token(token) {
                    token.to_owned()
                } else {
                    return Err(INVALID_TOKEN);
                };
                let device_id = previous.map_or_else(
                    || format!("mac-{}", Uuid::new_v4().simple()),
                    |remote| remote.device_id.clone(),
                );
                Some(Remote {
                    url,
                    token,
                    device_id,
                    mac_agent: MacAgentPreferences::default(),
                })
            }
        };
        let mac_agent = current
            .as_ref()
            .map_or_else(MacAgentPreferences::default, |settings| {
                settings.mac_agent.clone()
            });
        let settings = Settings {
            role,
            device_credential: current.as_ref()
                .filter(|s| remote.as_ref().is_some_and(|next| s.matches_device(next)))
                .and_then(|s| s.device_credential.clone()),
            remote,
            mac_agent,
        };
        save_settings(&self.path, &settings).map_err(|error| {
            eprintln!("Could not save Vitals desktop settings: {error}");
            SAVE_FAILED
        })?;
        let active = settings.role();
        *current = Some(settings);
        activate(active)
    }

    #[cfg(any(target_os = "macos", test))]
    pub fn apply_mac_agent_preferences(
        &self,
        preferences: MacAgentPreferences,
        activate: impl FnOnce(Role) -> Result<(), &'static str>,
    ) -> Result<MacAgentPreferences, &'static str> {
        let preferences = preferences.normalized()?;
        let mut current = self.settings.lock().unwrap();
        let settings = current.as_mut().ok_or(SAVE_FAILED)?;
        if preferences != settings.mac_agent {
            let next = Settings {
                role: settings.role,
                remote: settings.remote.clone(),
                device_credential: settings.device_credential.clone(),
                mac_agent: preferences.clone(),
            };
            save_settings(&self.path, &next).map_err(|_| SAVE_FAILED)?;
            *settings = next;
            activate(settings.role())?;
        }
        Ok(preferences)
    }
}

fn primary_url(value: &str) -> Result<String, &'static str> {
    let value = value.trim();
    if value.len() > 2048
        || value.contains(['@', '\\', '?', '#'])
        || value.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err(INVALID_URL);
    }
    let (scheme, authority) = value.split_once("://").ok_or(INVALID_URL)?;
    let authority = authority.strip_suffix('/').unwrap_or(authority);
    if !scheme.eq_ignore_ascii_case("https") || authority.is_empty() || authority.contains('/') {
        return Err(INVALID_URL);
    }
    let url = Url::parse(value).map_err(|_| INVALID_URL)?;
    if !url.host_str().is_some_and(|host| {
        host.bytes()
            .all(|ch| ch.is_ascii_alphanumeric() || b".-_:[]".contains(&ch))
    }) || url.port() == Some(0)
    {
        return Err(INVALID_URL);
    }
    Ok(url.to_string())
}

fn valid_token(token: &str) -> bool {
    !token.is_empty()
        && token.len() <= 4096
        && token.bytes().all(|byte| (b'!'..=b'~').contains(&byte))
        && token != "replace-with-windows-agents-token"
}

#[cfg(windows)]
fn protect(bytes: &[u8], encrypt: bool) -> io::Result<Vec<u8>> {
    use windows_sys::Win32::{Foundation::LocalFree, Security::Cryptography::*};
    let input = CRYPT_INTEGER_BLOB { cbData: bytes.len().try_into().map_err(io::Error::other)?, pbData: bytes.as_ptr() as *mut u8 };
    let mut output = CRYPT_INTEGER_BLOB::default();
    let null = std::ptr::null();
    unsafe {
        let ok = if encrypt {
            CryptProtectData(&input, null, std::ptr::null(), std::ptr::null(), std::ptr::null(), CRYPTPROTECT_UI_FORBIDDEN, &mut output)
        } else {
            CryptUnprotectData(&input, std::ptr::null_mut(), std::ptr::null(), std::ptr::null(), std::ptr::null(), CRYPTPROTECT_UI_FORBIDDEN, &mut output)
        };
        if ok == 0 { return Err(io::Error::last_os_error()); }
        let bytes = std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec();
        LocalFree(output.pbData.cast());
        Ok(bytes)
    }
}

fn save_settings(path: &Path, settings: &Settings) -> io::Result<()> {
    #[cfg(windows)]
    if settings.remote.is_some() {
        let sealed = protect(&serde_json::to_vec(settings)?, true)?;
        return save_json(path, &serde_json::json!({"dpapi": sealed}));
    }
    save_json(path, settings)
}

fn read_settings(file: File, _path: &Path) -> Result<Settings, &'static str> {
    let doc: serde_json::Value = serde_json::from_reader(file).map_err(|_| "invalid JSON")?;
    #[cfg(windows)]
    let legacy = doc.get("dpapi").is_none();
    #[cfg(windows)]
    let doc = if let Some(sealed) = doc.get("dpapi") {
        let bytes: Vec<u8> = serde_json::from_value(sealed.clone()).map_err(|_| "invalid DPAPI data")?;
        serde_json::from_slice(&protect(&bytes, false).map_err(|_| "DPAPI unavailable")?).map_err(|_| "invalid settings")?
    } else { doc };
    let mut settings: Settings = serde_json::from_value(doc).map_err(|_| "invalid JSON")?;
    settings.mac_agent = settings.mac_agent.normalized()?;
    if let Some(remote) = &mut settings.remote {
        if settings.device_credential.as_ref().is_some_and(|cred| !valid_token(&cred.device_token)) {
            settings.device_credential = None;
        }
        remote.url = primary_url(&remote.url)?;
        if !valid_token(&remote.token)
            || !remote
                .device_id
                .strip_prefix("mac-")
                .is_some_and(|id| Uuid::parse_str(id).is_ok())
        {
            return Err("invalid pairing settings");
        }
    }
    #[cfg(windows)]
    if legacy && settings.remote.is_some() { save_settings(_path, &settings).map_err(|_| "DPAPI migration failed")?; }
    Ok(settings)
}

pub fn save_json(path: &Path, settings: &impl Serialize) -> io::Result<()> {
    save_json_checked(path, settings, || Ok(()))
}

pub fn save_json_checked(
    path: &Path,
    settings: &impl Serialize,
    before_replace: impl FnOnce() -> io::Result<()>,
) -> io::Result<()> {
    let directory = path.parent().expect("settings directory");
    fs::create_dir_all(directory)?;
    // NamedTempFile is owner-only on Unix. On Windows save_settings seals credentials before this write.
    let mut pending = tempfile::NamedTempFile::new_in(directory)?;
    serde_json::to_writer(&mut pending, settings)?;
    pending.write_all(b"\n")?;
    pending.as_file().sync_all()?;
    before_replace()?;
    pending.persist(path)?;
    Ok(())
}
