#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod autostart;
#[cfg(any(test, target_os = "macos"))]
mod dock;
mod downloads;
mod host_session;
#[cfg(target_os = "macos")]
mod keyboard;
mod language;
mod receipt_pairing;
mod enrollment;
#[cfg(any(test, target_os = "macos"))]
mod mac_controls;
mod service;
mod settings;

use language::{Language, LanguagePreference, LanguageStore};
use service::{desktop_home, Hub, Operation, Status, Supervisor};
use settings::{DesktopModeView, Role, Selection, SettingsStore, SettingsView};
use std::collections::HashSet;
use std::sync::mpsc::{self, Sender};
use std::sync::{Arc, Mutex};
use tauri::ipc::{CapabilityBuilder, CommandScope};
#[cfg(target_os = "macos")]
use tauri::menu::Submenu;
use tauri::menu::{CheckMenuItem, IsMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::TrayIconBuilder;
#[cfg(not(target_os = "macos"))]
use tauri::tray::{MouseButton, MouseButtonState, TrayIconEvent};
#[cfg(target_os = "macos")]
use tauri::WindowEvent;
use tauri::{
    AppHandle, Manager, RunEvent, Runtime, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
};
const MAIN_WINDOW: &str = "main";
const SETTINGS_WINDOW: &str = "desktop-settings";
type DashboardOrigin = Arc<Mutex<Option<Url>>>;

#[derive(Clone, Copy, Default, PartialEq)]
enum HubSession {
    #[default]
    Inactive,
    External,
    Managed,
}

impl HubSession {
    fn from_status(role: &Role, status: Status) -> Self {
        match (role, status) {
            (Role::Hub, Status::External) => Self::External,
            (Role::Hub, Status::Running) => Self::Managed,
            _ => Self::Inactive,
        }
    }

    fn is_direct(self, page: &Url) -> bool {
        self != Self::Inactive && is_local_hub_page(page)
    }
}

fn desktop_language(app: &AppHandle) -> Language {
    app.state::<LanguageStore>().language()
}

fn service_unavailable(app: &AppHandle) -> &'static str {
    desktop_language(app).choose(
        "Could not reach the Vitals service manager.",
        "无法连接 Vitals 服务管理器。",
    )
}

fn settings_error(app: &AppHandle, error: &'static str) -> &'static str {
    desktop_language(app).choose(settings::english_error(error), error)
}

fn bundled_url(path: &str) -> Url {
    let origin = if cfg!(windows) {
        "http://tauri.localhost/"
    } else {
        "tauri://localhost/"
    };
    let mut url = Url::parse(origin).expect("bundled origin");
    url.set_path(path);
    url
}

fn is_bundled_page(url: &Url, entry: &str) -> bool {
    let bundled = bundled_url(entry);
    url.scheme() == bundled.scheme()
        && url.host_str() == bundled.host_str()
        && url.port() == bundled.port()
        && url.username().is_empty()
        && url.password().is_none()
        && (url.path() == entry || (entry == "/index.html" && url.path() == "/"))
}

fn require_bundled_page(
    window: &WebviewWindow,
    label: &str,
    entry: &str,
) -> Result<(), &'static str> {
    if window.label() == label && window.url().is_ok_and(|url| is_bundled_page(&url, entry)) {
        Ok(())
    } else {
        Err(desktop_language(window.app_handle()).choose(
            "Open this setting in the Vitals desktop app.",
            "请在 Vitals 桌面应用中打开此设置。",
        ))
    }
}

#[tauri::command]
fn start_service(
    window: WebviewWindow,
    operations: tauri::State<'_, Sender<Operation>>,
) -> Result<(), &'static str> {
    require_bundled_page(&window, MAIN_WINDOW, "/index.html")?;
    operations
        .send(Operation::Start)
        .map_err(|_| service_unavailable(window.app_handle()))
}

#[tauri::command]
fn open_desktop_settings(window: WebviewWindow) -> Result<(), &'static str> {
    require_bundled_page(&window, MAIN_WINDOW, "/index.html")?;
    open_window(window.app_handle(), SETTINGS_WINDOW);
    Ok(())
}

#[cfg(target_os = "macos")]
async fn read_keyboard_status(app: AppHandle) -> Result<keyboard::Status, &'static str> {
    let error = desktop_language(&app).choose(
        "Could not check keyboard control permission.",
        "无法检查键盘控制权限。",
    );
    tauri::async_runtime::spawn_blocking(move || {
        Hub::new(&app)
            .map_err(|_| error)?
            .keyboard_control_status()
            .map_err(|_| error)
    })
    .await
    .map_err(|_| error)?
}

#[cfg(target_os = "macos")]
#[tauri::command]
async fn keyboard_control_status(window: WebviewWindow) -> Result<keyboard::Status, &'static str> {
    require_bundled_page(&window, SETTINGS_WINDOW, "/settings.html")?;
    read_keyboard_status(window.app_handle().clone()).await
}

#[cfg(target_os = "macos")]
fn sync_keyboard_menu(app: &AppHandle) {
    let actual = keyboard::enabled();
    for menu in &app.state::<NativeMenus>().menus {
        let _ = menu.keyboard.set_checked(actual);
    }
}

#[cfg(target_os = "macos")]
#[tauri::command]
async fn set_keyboard_control(
    window: WebviewWindow,
    enabled: bool,
) -> Result<keyboard::Status, &'static str> {
    require_bundled_page(&window, SETTINGS_WINDOW, "/settings.html")?;
    let app = window.app_handle().clone();
    let result = keyboard::set(enabled);
    sync_keyboard_menu(&app);
    result.map_err(|_| {
        desktop_language(&app).choose("Could not save keyboard control.", "无法保存键盘控制设置。")
    })?;
    read_keyboard_status(app).await
}

#[cfg(target_os = "macos")]
async fn desktop_screen_capture_permission(
    window: WebviewWindow,
    request: bool,
) -> Result<service::ScreenCaptureStatus, &'static str> {
    require_bundled_page(&window, SETTINGS_WINDOW, "/settings.html")?;
    let app = window.app_handle().clone();
    let error = desktop_language(&app).choose(
        "Could not check screen recording permission.",
        "无法检查录屏权限。",
    );
    tauri::async_runtime::spawn_blocking(move || {
        Hub::new(&app)
            .map_err(|_| error)?
            .screen_capture_permission(request)
            .map_err(|_| error)
    })
    .await
    .map_err(|_| error)?
}

#[cfg(target_os = "macos")]
#[tauri::command]
async fn screen_capture_status(
    window: WebviewWindow,
) -> Result<service::ScreenCaptureStatus, &'static str> {
    desktop_screen_capture_permission(window, false).await
}

#[cfg(target_os = "macos")]
#[tauri::command]
async fn request_screen_capture(
    window: WebviewWindow,
) -> Result<service::ScreenCaptureStatus, &'static str> {
    desktop_screen_capture_permission(window, true).await
}

#[tauri::command]
fn read_desktop_settings(
    window: WebviewWindow,
    store: tauri::State<'_, SettingsStore>,
) -> Result<SettingsView, &'static str> {
    require_bundled_page(&window, SETTINGS_WINDOW, "/settings.html")?;
    Ok(store.view())
}

#[tauri::command]
fn save_desktop_settings(
    window: WebviewWindow,
    store: tauri::State<'_, SettingsStore>,
    operations: tauri::State<'_, Sender<Operation>>,
    role: Selection,
    url: String,
    token: String,
) -> Result<(), &'static str> {
    require_bundled_page(&window, SETTINGS_WINDOW, "/settings.html")?;
    store
        .apply(role, &url, &token, |role| {
            operations
                .send(Operation::Configure(role))
                .map_err(|_| service_unavailable(window.app_handle()))
        })
        .map_err(|error| settings_error(window.app_handle(), error))?;
    let _ = window.close();
    open_window(window.app_handle(), MAIN_WINDOW);
    Ok(())
}

#[cfg(target_os = "macos")]
#[tauri::command]
fn save_mac_agent_preferences(
    window: WebviewWindow,
    store: tauri::State<'_, SettingsStore>,
    operations: tauri::State<'_, Sender<Operation>>,
    preferences: settings::MacAgentPreferences,
) -> Result<settings::MacAgentPreferences, &'static str> {
    require_bundled_page(&window, SETTINGS_WINDOW, "/settings.html")?;
    store
        .apply_mac_agent_preferences(preferences, |role| {
            operations
                .send(Operation::Configure(role))
                .map_err(|_| service_unavailable(window.app_handle()))
        })
        .map_err(|error| settings_error(window.app_handle(), error))
}

#[cfg(target_os = "macos")]
fn mac_controls_path(window: &WebviewWindow) -> Result<std::path::PathBuf, &'static str> {
    require_bundled_page(window, SETTINGS_WINDOW, "/settings.html")?;
    window
        .path()
        .app_data_dir()
        .map(|home| home.join("macos-controls.json"))
        .map_err(|_| "mac_controls_unavailable")
}

#[cfg(target_os = "macos")]
#[tauri::command]
fn read_mac_controls(window: WebviewWindow) -> Result<mac_controls::Controls, &'static str> {
    mac_controls::read(&mac_controls_path(&window)?).map_err(|_| "mac_controls_unavailable")
}

#[cfg(target_os = "macos")]
#[tauri::command]
fn save_mac_controls(
    window: WebviewWindow,
    controls: mac_controls::ControlsPatch,
) -> Result<mac_controls::Controls, &'static str> {
    mac_controls::save(&mac_controls_path(&window)?, controls).map_err(|error| match error.kind() {
        std::io::ErrorKind::InvalidInput => "mac_controls_invalid",
        std::io::ErrorKind::NotFound => "mac_controls_folder_unavailable",
        std::io::ErrorKind::WouldBlock => "mac_controls_changed",
        _ => "mac_controls_unavailable",
    })
}

#[cfg(target_os = "macos")]
#[tauri::command]
async fn mac_hub_folders(
    window: WebviewWindow,
) -> Result<Vec<mac_controls::FolderChoice>, &'static str> {
    require_bundled_page(&window, SETTINGS_WINDOW, "/settings.html")?;
    let url = window.state::<DashboardOrigin>().lock().unwrap().clone();
    let Some(url) = url else {
        return Ok(Vec::new());
    };
    tauri::async_runtime::spawn_blocking(move || mac_controls::hub_folders(&url))
        .await
        .map_err(|_| "mac_controls_unavailable")
}

fn permits_dashboard_page(
    label: &str,
    page: &Url,
    active: &Mutex<Option<Url>>,
    grants: &[Arc<String>],
) -> bool {
    let origin = page.origin().ascii_serialization();
    label == MAIN_WINDOW
        && matches!(page.path(), "/" | "/index.html")
        && is_allowed_origin(active, page)
        && grants.iter().any(|grant| grant.as_str() == origin)
}

fn require_dashboard(
    window: &WebviewWindow,
    active: &DashboardOrigin,
    scope: &CommandScope<String>,
) -> Result<(), &'static str> {
    if window
        .url()
        .is_ok_and(|page| permits_dashboard_page(window.label(), &page, active, scope.allows()))
    {
        Ok(())
    } else {
        Err(desktop_language(window.app_handle()).choose(
            "Open this setting in the main Vitals desktop window.",
            "请在 Vitals 桌面主窗口中打开此设置。",
        ))
    }
}

fn permits_window_controls(
    label: &str,
    page: &Url,
    active: &Mutex<Option<Url>>,
    grants: &[Arc<String>],
) -> bool {
    (label == MAIN_WINDOW && is_bundled_page(page, "/index.html"))
        || permits_dashboard_page(label, page, active, grants)
}

#[derive(serde::Deserialize)]
#[serde(rename_all = "snake_case")]
enum WindowAction {
    Drag,
    ToggleMaximize,
    Minimize,
    Close,
    IsMaximized,
}

#[tauri::command]
fn desktop_window_action(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    action: WindowAction,
) -> Result<Option<bool>, &'static str> {
    let language = desktop_language(window.app_handle());
    if !window
        .url()
        .is_ok_and(|page| permits_window_controls(window.label(), &page, &active, scope.allows()))
    {
        return Err(language.choose(
            "Open the main Vitals desktop window to use these controls.",
            "请在 Vitals 桌面主窗口中使用这些控件。",
        ));
    }

    let result = match action {
        WindowAction::Drag => window.start_dragging().map(|()| None),
        WindowAction::ToggleMaximize => window.is_maximized().and_then(|maximized| {
            if maximized {
                window.unmaximize()?;
            } else {
                window.maximize()?;
            }
            Ok(Some(!maximized))
        }),
        WindowAction::Minimize => window.minimize().map(|()| None),
        WindowAction::Close => window.close().map(|()| None),
        WindowAction::IsMaximized => window.is_maximized().map(Some),
    };
    result.map_err(|error| {
        eprintln!("Could not control the Vitals window: {error}");
        language.choose(
            "Could not update the Vitals window.",
            "无法更新 Vitals 窗口。",
        )
    })
}

#[tauri::command]
fn app_info(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    hub: tauri::State<'_, Mutex<HubSession>>,
) -> Result<serde_json::Value, &'static str> {
    require_dashboard(&window, &active, &scope)?;
    let session = *hub.lock().unwrap();
    let direct_host = window.url().is_ok_and(|page| session.is_direct(&page));
    Ok(serde_json::json!({
        "version": window.app_handle().package_info().version.to_string(),
        "platform": std::env::consts::OS,
        "architecture": std::env::consts::ARCH,
        "desktop": true,
        "direct_host": direct_host,
        "managed_hub": direct_host && session == HubSession::Managed,
    }))
}

#[cfg(target_os = "macos")]
#[tauri::command]
fn open_keyboard_settings(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
) -> Result<(), &'static str> {
    require_dashboard(&window, &active, &scope)?;
    open_window_with_keyboard_section(window.app_handle(), SETTINGS_WINDOW, true);
    Ok(())
}

#[tauri::command]
fn get_desktop_mode(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    store: tauri::State<'_, SettingsStore>,
) -> Result<DesktopModeView, &'static str> {
    require_dashboard(&window, &active, &scope)?;
    Ok(store.mode_view())
}

#[tauri::command]
async fn request_receipt_code(
    new_episode: Option<bool>,
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    store: tauri::State<'_, SettingsStore>,
    pairing: tauri::State<'_, Arc<Mutex<receipt_pairing::Pairing>>>,
) -> Result<receipt_pairing::Grant, ()> {
    let attempt =
        receipt_pairing::Attempt::begin_episode(&pairing, std::time::Instant::now(), new_episode.unwrap_or(false)).ok_or(())?;
    let page = window.url().map_err(|_| ())?;
    if !permits_dashboard_page(window.label(), &page, &active, scope.allows())
        || store.remote_for(&page).as_ref() != Some(&attempt.remote)
    {
        return Err(());
    }
    let settings = store.inner().clone();
    tauri::async_runtime::spawn_blocking(move || attempt.issue(&settings))
        .await
        .map_err(|_| ())?
}

#[tauri::command(rename_all = "snake_case")]
fn set_desktop_mode(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    store: tauri::State<'_, SettingsStore>,
    operations: tauri::State<'_, Sender<Operation>>,
    mode: Selection,
    remote_url: String,
    token: String,
) -> Result<DesktopModeView, &'static str> {
    require_dashboard(&window, &active, &scope)?;
    store
        .apply(mode, &remote_url, &token, |role| {
            operations
                .send(Operation::Configure(role))
                .map_err(|_| service_unavailable(window.app_handle()))
        })
        .map_err(|error| settings_error(window.app_handle(), error))?;
    Ok(store.mode_view())
}

fn is_local_hub_page(page: &Url) -> bool {
    page.scheme() == "http" && page.host_str().is_some_and(|host|
        host.trim_matches(['[', ']']).parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback()))
}

#[tauri::command]
fn restart_desktop_hub(
    ticket: host_session::RestartTicket,
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    hub: tauri::State<'_, Mutex<HubSession>>,
    operations: tauri::State<'_, Sender<Operation>>,
) -> Result<(), &'static str> {
    require_dashboard(&window, &active, &scope)?;
    let language = desktop_language(window.app_handle());
    let session = *hub.lock().unwrap();
    if !window.url().is_ok_and(|page| session.is_direct(&page) && (session != HubSession::Managed || host_session::allows_restart(&page, &ticket))) {
        return Err(language.choose(
            "Restart the service from the local hub.",
            "请在本机主中心重启服务。",
        ));
    }
    if session != HubSession::Managed {
        return Err(language.choose(
            "Restart Vitals the same way you started it.",
            "请使用当前的服务启动方式重启 Vitals。",
        ));
    }
    operations
        .send(Operation::Restart)
        .map_err(|_| service_unavailable(window.app_handle()))
}

fn launch_at_login_error(app: &AppHandle, error: std::io::Error) -> &'static str {
    eprintln!("Could not update Vitals launch at login: {error}");
    desktop_language(app).choose("Could not update Start at login.", "无法更新开机自启设置。")
}

fn apply_launch_at_login(app: &AppHandle, enabled: bool) -> Result<bool, &'static str> {
    let write = autostart::set_enabled(enabled);
    let actual = autostart::is_enabled();
    if let Ok(checked) = &actual {
        for menu in &app.state::<NativeMenus>().menus {
            let _ = menu.autostart.set_checked(*checked);
        }
    }
    write
        .and(actual)
        .map_err(|error| launch_at_login_error(app, error))
}

#[tauri::command]
fn get_launch_at_login(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
) -> Result<bool, &'static str> {
    require_dashboard(&window, &active, &scope)?;
    autostart::is_enabled().map_err(|error| {
        eprintln!("Could not read Vitals launch at login: {error}");
        desktop_language(window.app_handle())
            .choose("Could not read Start at login.", "无法读取开机自启设置。")
    })
}

#[tauri::command]
fn set_launch_at_login(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    enabled: bool,
) -> Result<bool, &'static str> {
    require_dashboard(&window, &active, &scope)?;
    apply_launch_at_login(window.app_handle(), enabled)
}

#[cfg(target_os = "macos")]
#[tauri::command]
fn get_hide_dock_icon(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    store: tauri::State<'_, dock::DockPreference>,
) -> Result<bool, &'static str> {
    require_dashboard(&window, &active, &scope)?;
    Ok(store.hidden())
}

#[cfg(target_os = "macos")]
#[tauri::command]
fn set_hide_dock_icon(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    store: tauri::State<'_, dock::DockPreference>,
    enabled: bool,
) -> Result<bool, &'static str> {
    require_dashboard(&window, &active, &scope)?;
    let app = window.app_handle();
    let message = desktop_language(app).choose(
        "Could not update Hide Dock icon.",
        "无法更新隐藏程序坞图标设置。",
    );
    store.set_hidden(enabled).map_err(|error| {
        eprintln!("Could not save Vitals Dock preference: {error}");
        message
    })?;
    let dock_app = app.clone();
    app.run_on_main_thread(move || {
        let has_window = dock_app
            .webview_windows()
            .values()
            .any(|window| window.is_visible().unwrap_or(false));
        refresh_dock_policy(&dock_app, has_window);
    })
    .map_err(|error| {
        eprintln!("Could not update Vitals Dock policy: {error}");
        message
    })?;
    Ok(store.hidden())
}

#[tauri::command]
fn set_desktop_language(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    store: tauri::State<'_, LanguageStore>,
    language: LanguagePreference,
) -> Result<(), &'static str> {
    require_dashboard(&window, &active, &scope)?;
    let error_message = store.language().choose(
        "Could not update the desktop language.",
        "无法更新桌面语言。",
    );
    store.set(language).map_err(|error| {
        eprintln!("Could not save Vitals desktop language: {error}");
        error_message
    })?;
    let app = window.app_handle().clone();
    window
        .app_handle()
        .run_on_main_thread(move || {
            let language = desktop_language(&app);
            app.state::<NativeMenus>().set_language(language);
            if let Some(window) = app.get_webview_window(SETTINGS_WINDOW) {
                let _ = window.set_title(settings_title(language));
            }
        })
        .map_err(|error| {
            eprintln!("Could not refresh Vitals desktop language: {error}");
            error_message
        })
}

fn open_window(app: &AppHandle, label: &'static str) {
    open_window_with_keyboard_section(app, label, false);
}

fn open_window_with_keyboard_section(app: &AppHandle, label: &'static str, show_keyboard: bool) {
    let app = app.clone();
    // WebView2 creation must run outside synchronous window and IPC callbacks.
    tauri::async_runtime::spawn_blocking(move || {
        let result = show_or_build_window(&app, label, show_keyboard);
        if let Err(error) = result {
            eprintln!("Could not open Vitals window {label}: {error}");
        }
    });
}

fn show_or_build_window(app: &AppHandle, label: &str, show_keyboard: bool) -> tauri::Result<()> {
    let navigation = app.state::<Mutex<DashboardNavigation>>();
    let mut navigation = navigation.lock().unwrap();
    let existing = app.get_webview_window(label);
    #[cfg(windows)]
    if label == MAIN_WINDOW && navigation.defer_tray_open(existing.is_some()) {
        return Ok(());
    }
    let window = match existing {
        Some(window) => {
            if show_keyboard
                && label == SETTINGS_WINDOW
                && window
                    .url()
                    .is_ok_and(|url| is_bundled_page(&url, "/settings.html"))
            {
                window.eval("location.hash = 'keyboard'; document.getElementById('keyboard')?.scrollIntoView();")?;
            }
            window
        }
        None if label == MAIN_WINDOW => navigation.build_window(app)?,
        None => build_settings_window(app, show_keyboard)?,
    };
    #[cfg(target_os = "macos")]
    {
        let dock_app = app.clone();
        if let Err(error) = app.run_on_main_thread(move || refresh_dock_policy(&dock_app, true)) {
            eprintln!("Could not update Vitals Dock policy: {error}");
        }
    }
    window.show()?;
    window.unminimize()?;
    window.set_focus()
}

#[cfg(target_os = "macos")]
fn refresh_dock_policy(app: &AppHandle, has_window: bool) {
    let policy = if app.state::<dock::DockPreference>().shows_icon(has_window) {
        tauri::ActivationPolicy::Regular
    } else {
        tauri::ActivationPolicy::Accessory
    };
    if let Err(error) = app.set_activation_policy(policy) {
        eprintln!("Could not update Vitals Dock policy: {error}");
    }
}

fn reopen_and_start(app: &AppHandle) {
    if let Some(operations) = app.try_state::<Sender<Operation>>() {
        open_window(app, MAIN_WINDOW);
        let _ = operations.send(Operation::Start);
    }
}

struct TrayMenu<R: Runtime> {
    open: MenuItem<R>,
    settings: MenuItem<R>,
    status: MenuItem<R>,
    separator: PredefinedMenuItem<R>,
    start: MenuItem<R>,
    stop: MenuItem<R>,
    restart: MenuItem<R>,
    #[cfg(target_os = "macos")]
    keyboard: CheckMenuItem<R>,
    autostart: CheckMenuItem<R>,
    quit: MenuItem<R>,
}

impl<R: Runtime> TrayMenu<R> {
    fn new(app: &AppHandle<R>, language: Language, launches_at_login: bool) -> tauri::Result<Self> {
        Ok(Self {
            open: MenuItem::with_id(
                app,
                "open",
                language.choose("Open Vitals", "打开 Vitals"),
                true,
                None::<&str>,
            )?,
            settings: MenuItem::with_id(
                app,
                "desktop-settings",
                language.choose("Configure desktop mode…", "配置桌面模式…"),
                true,
                None::<&str>,
            )?,
            status: MenuItem::with_id(
                app,
                "status",
                language.choose("Starting Vitals", "正在启动 Vitals"),
                false,
                None::<&str>,
            )?,
            separator: PredefinedMenuItem::separator(app)?,
            start: MenuItem::with_id(
                app,
                "start",
                language.choose("Start service", "启动服务"),
                false,
                None::<&str>,
            )?,
            stop: MenuItem::with_id(
                app,
                "stop",
                language.choose("Stop service", "停止服务"),
                false,
                None::<&str>,
            )?,
            restart: MenuItem::with_id(
                app,
                "restart",
                language.choose("Restart service", "重启服务"),
                false,
                None::<&str>,
            )?,
            #[cfg(target_os = "macos")]
            keyboard: CheckMenuItem::with_id(
                app,
                "deck-keyboard",
                language.choose("Deck Keyboard Control", "Deck 键盘控制"),
                true,
                keyboard::enabled(),
                None::<&str>,
            )?,
            autostart: CheckMenuItem::with_id(
                app,
                "autostart",
                language.choose("Start at login", "开机自启"),
                cfg!(any(windows, target_os = "macos")),
                launches_at_login,
                None::<&str>,
            )?,
            quit: MenuItem::with_id(
                app,
                "quit",
                language.choose("Quit Vitals", "退出 Vitals"),
                true,
                None::<&str>,
            )?,
        })
    }

    fn items(&self) -> Vec<&dyn IsMenuItem<R>> {
        vec![
            &self.open,
            &self.settings,
            &self.status,
            &self.separator,
            &self.start,
            &self.stop,
            &self.restart,
            #[cfg(target_os = "macos")]
            &self.keyboard,
            &self.autostart,
            &self.quit,
        ]
    }

    fn set_language(&self, language: Language) {
        #[cfg(target_os = "macos")]
        let _ = self
            .keyboard
            .set_text(language.choose("Deck Keyboard Control", "Deck 键盘控制"));
        let _ = self
            .open
            .set_text(language.choose("Open Vitals", "打开 Vitals"));
        let _ = self
            .settings
            .set_text(language.choose("Configure desktop mode…", "配置桌面模式…"));
        let _ = self
            .start
            .set_text(language.choose("Start service", "启动服务"));
        let _ = self
            .stop
            .set_text(language.choose("Stop service", "停止服务"));
        let _ = self
            .restart
            .set_text(language.choose("Restart service", "重启服务"));
        let _ = self
            .autostart
            .set_text(language.choose("Start at login", "开机自启"));
        let _ = self
            .quit
            .set_text(language.choose("Quit Vitals", "退出 Vitals"));
    }

    fn update(&self, language: Language, role: &Role, state: Status) {
        let _ = self.status.set_text(language.status(role, state));
        let _ = self.start.set_enabled(state.can_start());
        let _ = self.stop.set_enabled(state.can_stop(role));
        let _ = self.restart.set_enabled(state == Status::Running);
    }
}

struct NativeMenus {
    menus: Vec<TrayMenu<tauri::Wry>>,
    status: Mutex<(Role, Status)>,
    #[cfg(target_os = "macos")]
    service_submenu: Submenu<tauri::Wry>,
    #[cfg(target_os = "macos")]
    application_quit: MenuItem<tauri::Wry>,
}

impl NativeMenus {
    fn set_language(&self, language: Language) {
        let (role, status) = self.status.lock().unwrap().clone();
        for menu in &self.menus {
            menu.set_language(language);
            let _ = menu.status.set_text(language.status(&role, status));
        }
        #[cfg(target_os = "macos")]
        {
            let _ = self
                .service_submenu
                .set_text(language.choose("Vitals Service", "Vitals 服务"));
            let _ = self
                .application_quit
                .set_text(language.choose("Quit Vitals", "退出 Vitals"));
        }
    }

    fn update(&self, language: Language, role: Role, status: Status) {
        for menu in &self.menus {
            menu.update(language, &role, status);
        }
        *self.status.lock().unwrap() = (role, status);
    }
}

#[cfg(target_os = "macos")]
fn install_macos_menu(
    app: &AppHandle,
    language: Language,
    launches_at_login: bool,
) -> tauri::Result<(
    TrayMenu<tauri::Wry>,
    Submenu<tauri::Wry>,
    MenuItem<tauri::Wry>,
)> {
    let services = TrayMenu::new(app, language, launches_at_login)?;
    let native = Menu::default(app)?;
    // AppKit's built-in Quit bypasses the asynchronous Tauri exit request.
    let quit = MenuItem::with_id(
        app,
        "quit",
        language.choose("Quit Vitals", "退出 Vitals"),
        true,
        Some("Cmd+Q"),
    )?;
    let application = Submenu::with_items(
        app,
        "Vitals",
        true,
        &[
            &PredefinedMenuItem::about(app, None, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::services(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::hide(app, None)?,
            &PredefinedMenuItem::hide_others(app, None)?,
            &PredefinedMenuItem::show_all(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &quit,
        ],
    )?;
    native.remove_at(0)?;
    native.insert(&application, 0)?;
    let submenu = Submenu::with_items(
        app,
        language.choose("Vitals Service", "Vitals 服务"),
        true,
        &services.items(),
    )?;
    native.insert(&submenu, 1)?;
    app.set_menu(native)?;
    Ok((services, submenu, quit))
}

fn known_external_link(url: &Url) -> bool {
    if url.scheme() != "https"
        || url.port().is_some()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return false;
    }
    match url.host_str() {
        Some("github.com") => {
            let path = url.path().to_ascii_lowercase();
            path == "/charleszhang309/vitals"
                || path == "/charleszhang309/vitals/releases"
                || path.starts_with("/charleszhang309/vitals/releases/")
        }
        Some("frankfurter.dev" | "open-meteo.com" | "atmosphere.copernicus.eu") => true,
        _ => false,
    }
}

#[derive(Debug, PartialEq, Eq)]
enum MainPage {
    Startup(Url),
    Dashboard(Url),
}

impl MainPage {
    fn url(&self) -> &Url {
        match self {
            Self::Startup(url) | Self::Dashboard(url) => url,
        }
    }

    fn origin(&self) -> Option<&Url> {
        match self {
            Self::Startup(_) => None,
            Self::Dashboard(url) => Some(url),
        }
    }

    fn initial_url(&self) -> WebviewUrl {
        match self {
            Self::Startup(url) => WebviewUrl::App(
                format!("{}?{}", url.path(), url.query().unwrap_or_default()).into(),
            ),
            Self::Dashboard(url) => WebviewUrl::External(url.clone()),
        }
    }
}

fn navigation_target(role: &Role, status: Status, hub_url: &Url, language: Language) -> MainPage {
    let target = match (role, status) {
        (Role::Hub, Status::Running | Status::External) => Some(hub_url.clone()),
        (Role::Remote(remote), Status::Running | Status::AgentRestarting) => Some(remote.address()),
        _ => None,
    };
    if let Some(url) = target {
        return MainPage::Dashboard(url);
    }
    let mut url = bundled_url("/");
    let mode = match role {
        Role::Hub => "hub",
        Role::Remote(_) => "remote",
        Role::Unconfigured => "unconfigured",
    };
    let status = match status {
        Status::Starting => "starting",
        Status::Stopped => "stopped",
        Status::Occupied => "occupied",
        #[cfg(windows)]
        Status::VersionMismatch => "version-mismatch",
        Status::Unconfigured => "unconfigured",
        _ => "failed",
    };
    url.query_pairs_mut()
        .append_pair("mode", mode)
        .append_pair("status", status)
        .append_pair("language", language.tag());
    MainPage::Startup(url)
}

fn is_allowed_origin(allowed: &Mutex<Option<Url>>, url: &Url) -> bool {
    matches!(url.scheme(), "http" | "https")
        && allowed
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|active| active.origin() == url.origin())
}

fn allow_dashboard_ipc(app: &AppHandle, origin: &Url, registered: &mut HashSet<String>) {
    let origin = origin.origin().ascii_serialization();
    if registered.contains(&origin) {
        return;
    }
    let pattern = format!("{origin}/*");
    if pattern
        .parse::<tauri::utils::acl::RemoteUrlPattern>()
        .is_err()
    {
        eprintln!("Could not authorize the Vitals dashboard origin.");
        return;
    }
    let capability = CapabilityBuilder::new(format!("dashboard-{}", registered.len()))
        .local(false)
        .remote(pattern)
        .window(MAIN_WINDOW)
        .permission_scoped(
            "allow-dashboard-mode",
            vec![origin.clone()],
            Vec::<String>::new(),
        )
        .permission_scoped(
            "allow-desktop-preferences",
            vec![origin.clone()],
            Vec::<String>::new(),
        )
        .permission_scoped(
            "allow-desktop-window-action",
            vec![origin.clone()],
            Vec::<String>::new(),
        )
        .permission_scoped(
            "allow-reveal-download",
            vec![origin.clone()],
            Vec::<String>::new(),
        )
        .permission("core:event:allow-listen")
        .permission("core:event:allow-unlisten");
    if let Err(error) = app.add_capability(capability) {
        eprintln!("Could not add Vitals dashboard permissions: {error}");
    } else {
        registered.insert(origin);
    }
}

struct DashboardNavigation {
    current: MainPage,
    registered_origins: HashSet<String>,
    #[cfg(windows)]
    reopen_visible: Option<bool>,
}

impl DashboardNavigation {
    #[cfg(windows)]
    fn defer_tray_open(&mut self, label_taken: bool) -> bool {
        if self.reopen_visible.is_some() && label_taken {
            self.reopen_visible = Some(true);
            return true;
        }
        self.reopen_visible = None;
        false
    }

    #[cfg(windows)]
    fn take_reopen(&mut self, label_free: bool) -> Option<bool> {
        if label_free { self.reopen_visible.take() } else { None }
    }

    fn authorize(&mut self, app: &AppHandle) {
        let origin = self.current.origin();
        if let Some(origin) = origin {
            allow_dashboard_ipc(app, origin, &mut self.registered_origins);
        }
        *app.state::<DashboardOrigin>().lock().unwrap() = origin.cloned();
    }

    fn build_window(&mut self, app: &AppHandle) -> tauri::Result<WebviewWindow> {
        self.authorize(app);
        build_main_window(app, self.current.initial_url())
    }

    fn report(&mut self, app: &AppHandle, target: MainPage) {
        if self.current == target {
            return;
        }
        #[cfg(windows)]
        let rebuild = self.current.url().scheme() == "https" && self.current.origin().is_some()
            || target.url().scheme() == "https" && target.origin().is_some();
        self.current = target;
        #[cfg(windows)]
        if self.reopen_visible.is_some() { return; }
        #[cfg(windows)]
        if rebuild {
            // WebView2 resolver rules belong to its browser environment. Drop the old
            // window before granting a new origin access to dashboard commands.
            *app.state::<DashboardOrigin>().lock().unwrap() = None;
            if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
                let visible = window.is_visible().unwrap_or(false);
                self.reopen_visible = Some(visible);
                if let Err(error) = window.destroy() {
                    self.reopen_visible = None;
                    eprintln!("Could not switch the Vitals dashboard: {error}");
                }
            }
            return;
        }
        self.authorize(app);
        if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
            if let Err(error) = window.navigate(self.current.url().clone()) {
                eprintln!("Could not navigate to the Vitals page: {error}");
            }
        }
    }
}

#[cfg(windows)]
fn browser_environment(url: &Url, pinned: Option<&(Url, std::net::IpAddr)>) -> Option<(String, String)> {
    use std::hash::{Hash, Hasher};
    let (origin, ip) = pinned?;
    if url.scheme() != "https" || origin.origin() != url.origin() || !enrollment::tailnet(*ip) { return None; }
    let host = url.host_str()?;
    let dest = match ip { std::net::IpAddr::V4(v) => v.to_string(), std::net::IpAddr::V6(v) => format!("[{v}]") };
    let args = format!("--no-proxy-server --disable-quic --disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection --host-resolver-rules=\"MAP {host} {dest}, MAP * ~NOTFOUND\"");
    let mut key = std::collections::hash_map::DefaultHasher::new();
    origin.origin().ascii_serialization().hash(&mut key);
    Some((args, format!("{:016x}", key.finish())))
}

#[cfg(windows)]
fn viewer_profile(root: &std::path::Path, profile: &str, pin: &(Url, std::net::IpAddr)) -> std::io::Result<std::path::PathBuf> {
    use std::hash::{Hash, Hasher};
    let path = root.join(profile);
    // The RC kept each viewer profile in its own directory named for origin + IP.
    // Adopt an existing directory before WebView2 opens it, preserving its contents.
    let mut legacy = std::collections::hash_map::DefaultHasher::new();
    (pin.0.as_str(), &pin.1).hash(&mut legacy);
    let previous = root.join(format!("{:016x}", legacy.finish()));
    if !path.try_exists()? && previous.try_exists()? {
        std::fs::rename(previous, &path)?;
    }
    Ok(path)
}

fn build_main_window(app: &AppHandle, url: WebviewUrl) -> tauri::Result<WebviewWindow> {
    let navigation_origin = app.state::<DashboardOrigin>().inner().clone();
    let navigation_app = app.clone();
    let popup_origin = navigation_origin.clone();
    let download_origin = navigation_origin.clone();
    let downloads = downloads::Downloads::default();
    #[cfg(windows)]
    let browser = match &url {
        WebviewUrl::External(page) if page.scheme() == "https" => {
            let pinned = app.state::<SettingsStore>().browser_pin.lock().unwrap().clone();
            let (args, profile) = browser_environment(page, pinned.as_ref())
                .ok_or_else(|| std::io::Error::other("Missing validated Tailscale destination"))?;
            let root = app.path().app_local_data_dir()?.join("webview-tailnet");
            Some((args, viewer_profile(&root, &profile, pinned.as_ref().expect("validated pin"))?))
        }
        _ => None,
    };
    let builder = WebviewWindowBuilder::new(app, MAIN_WINDOW, url)
        .title("Vitals")
        .inner_size(1280.0, 820.0)
        .min_inner_size(900.0, 640.0)
        .visible(false)
        .on_page_load(|window, load| {
            host_session::on_load(&window, &load);
            let pairing = window.state::<Arc<Mutex<receipt_pairing::Pairing>>>();
            if matches!(load.event(), tauri::webview::PageLoadEvent::Started) {
                pairing.lock().unwrap().new_load();
            } else if pairing.lock().unwrap().has_agent_for(load.url())
                && matches!(load.url().path(), "/" | "/index.html")
            {
                let origin = serde_json::json!(load.url().origin().ascii_serialization());
                let script = include_str!("receipt_pairing.js");
                let _ = window.eval(format!("if (location.origin === {origin}) {{ {script} }}"));
            }
        })
        .on_navigation(move |url| {
            if is_bundled_page(url, "/index.html") { return true; }
            if !is_allowed_origin(&navigation_origin, url) { return false; }
            let session = *navigation_app.state::<Mutex<HubSession>>().lock().unwrap();
            if session == HubSession::External && !host_session::verify_external_navigation(url) {
                *navigation_origin.lock().unwrap() = None;
                host_session::invalidate_external_connection();
                return false;
            }
            true
        })
        .on_download(move |webview, event| downloads.handle(&webview, event, &download_origin))
        .on_new_window(move |url, _| {
            let same_origin = is_allowed_origin(&popup_origin, &url);
            if same_origin || known_external_link(&url) {
                if let Err(error) = open::that_detached(url.as_str()) {
                    eprintln!("Could not open Vitals link: {error}");
                }
            }
            tauri::webview::NewWindowResponse::Deny
        });
    #[cfg(windows)]
    let builder = match browser {
        Some((args, path)) => builder.additional_browser_args(&args).data_directory(path),
        None => builder,
    };
    #[cfg(windows)]
    let builder = builder
        .decorations(false)
        .shadow(true)
        .resizable(true)
        .initialization_script("window.__VITALS_DESKTOP_PLATFORM__ = 'windows';");
    #[cfg(target_os = "macos")]
    let builder = builder
        .title_bar_style(tauri::TitleBarStyle::Overlay)
        .hidden_title(true)
        .traffic_light_position(tauri::LogicalPosition::new(18.0, 20.0))
        .initialization_script("window.__VITALS_DESKTOP_PLATFORM__ = 'macos';");
    builder.build()
}

fn settings_title(language: Language) -> &'static str {
    language.choose("Vitals Desktop Settings", "Vitals 桌面设置")
}

fn build_settings_window(app: &AppHandle, show_keyboard: bool) -> tauri::Result<WebviewWindow> {
    let language = desktop_language(app);
    let height = if cfg!(target_os = "macos") {
        760.0
    } else {
        495.0
    };
    WebviewWindowBuilder::new(
        app,
        SETTINGS_WINDOW,
        WebviewUrl::App(
            format!(
                "settings.html?language={}{}",
                language.tag(),
                if show_keyboard { "#keyboard" } else { "" },
            )
            .into(),
        ),
    )
    .title(settings_title(language))
    .inner_size(540.0, height)
    .min_inner_size(410.0, 430.0)
    .visible(false)
    .on_navigation(|url| is_bundled_page(url, "/settings.html"))
    .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
    .build()
}

fn build_app(app: &mut tauri::App) -> Result<(), Box<dyn std::error::Error>> {
    #[cfg(target_os = "macos")]
    app.set_activation_policy(tauri::ActivationPolicy::Accessory);

    let hub = Hub::new(app.handle())?;
    let hub_url = hub.url();
    let home = desktop_home(app.path().app_local_data_dir()?)?;
    let pairing_root = app.path().app_local_data_dir()?.join("host-pairing");
    let (store, role) = SettingsStore::load(&home);
    app.manage(store);
    app.manage(downloads::Completed::default());
    app.manage(Arc::new(Mutex::new(receipt_pairing::Pairing::default())));
    app.manage(LanguageStore::load(&home));
    #[cfg(target_os = "macos")]
    app.manage(dock::DockPreference::load(&home));
    let language = desktop_language(app.handle());
    app.manage::<DashboardOrigin>(Arc::new(Mutex::new(None)));
    app.manage(Mutex::new(HubSession::default()));
    let initial_status = if role == Role::Unconfigured {
        Status::Unconfigured
    } else {
        Status::Starting
    };
    app.manage(Mutex::new(DashboardNavigation {
        current: navigation_target(&role, initial_status, &hub_url, language),
        registered_origins: HashSet::new(),
        #[cfg(windows)]
        reopen_visible: None,
    }));

    let launches_at_login = autostart::is_enabled().unwrap_or_else(|error| {
        eprintln!("Could not read Vitals launch at login: {error}");
        false
    });
    let tray_menu = TrayMenu::new(app.handle(), language, launches_at_login)?;
    let actions = Menu::with_items(app, &tray_menu.items())?;
    #[cfg(target_os = "macos")]
    let (services, service_submenu, application_quit) =
        install_macos_menu(app.handle(), language, launches_at_login)?;
    #[cfg(target_os = "macos")]
    let menus = vec![tray_menu, services];
    #[cfg(not(target_os = "macos"))]
    let menus = vec![tray_menu];
    let native_menus = NativeMenus {
        menus,
        status: Mutex::new((role.clone(), initial_status)),
        #[cfg(target_os = "macos")]
        service_submenu,
        #[cfg(target_os = "macos")]
        application_quit,
    };
    native_menus.update(language, role.clone(), initial_status);
    app.manage(native_menus);
    let (send, receive) = mpsc::channel();
    app.manage(send.clone());
    let tray = TrayIconBuilder::with_id("vitals");
    #[cfg(target_os = "macos")]
    let tray = tray
        .icon(tauri::image::Image::from_bytes(include_bytes!(
            "../icons/tray-template.png"
        ))?)
        .icon_as_template(true)
        .show_menu_on_left_click(true);
    #[cfg(not(target_os = "macos"))]
    let tray = tray
        .icon(
            app.default_window_icon()
                .expect("bundled Vitals icon")
                .clone(),
        )
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if matches!(
                event,
                TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                }
            ) {
                open_window(tray.app_handle(), MAIN_WINDOW);
            }
        });
    tray.tooltip("Vitals")
        .menu(&actions)
        .on_menu_event(move |app, event| {
            let operation = match event.id().as_ref() {
                "open" => {
                    open_window(app, MAIN_WINDOW);
                    return;
                }
                "desktop-settings" => {
                    open_window(app, SETTINGS_WINDOW);
                    return;
                }
                "start" => Operation::Start,
                "stop" => Operation::Stop,
                "restart" => Operation::Restart,
                "quit" => Operation::Quit,
                #[cfg(target_os = "macos")]
                "deck-keyboard" => {
                    let result = keyboard::tray_click();
                    sync_keyboard_menu(app);
                    match result {
                        Ok(keyboard::TrayAction::OpenConsent) => {
                            open_window_with_keyboard_section(app, SETTINGS_WINDOW, true);
                        }
                        Ok(keyboard::TrayAction::Disabled) => {}
                        Err(error) => eprintln!("Could not save keyboard control: {error}"),
                    }
                    return;
                }
                "autostart" => {
                    match autostart::is_enabled() {
                        Ok(enabled) => {
                            let _ = apply_launch_at_login(app, !enabled);
                        }
                        Err(error) => eprintln!("Could not read Vitals launch at login: {error}"),
                    }
                    return;
                }
                _ => return,
            };
            let _ = send.send(operation);
        })
        .build(app)?;

    let app = app.handle().clone();
    let background = std::env::args_os().any(|arg| arg == autostart::BACKGROUND_ARG);
    if !background {
        open_window(&app, MAIN_WINDOW);
    }
    std::thread::spawn(move || {
        let navigation = app.state::<Mutex<DashboardNavigation>>();
        let hub_session = app.state::<Mutex<HubSession>>();
        let pairing = app.state::<Arc<Mutex<receipt_pairing::Pairing>>>();
        Supervisor::new(hub, role, home, app.state::<SettingsStore>().inner().clone()).run(receive, |role, state, hub_url| {
            let state = if HubSession::from_status(role, state) == HubSession::External
                && !host_session::attach_external(hub_url, &pairing_root) {
                Status::Occupied
            } else {
                state
            };
            pairing.lock().unwrap().service_changed(role, state);
            let session = HubSession::from_status(role, state);
            *hub_session.lock().unwrap() = session;
            let menu_app = app.clone();
            let menu_role = role.clone();
            let _ = app.run_on_main_thread(move || {
                let language = desktop_language(&menu_app);
                menu_app
                    .state::<NativeMenus>()
                    .update(language, menu_role, state);
            });
            let page_state = match role {
                Role::Remote(remote) if matches!(state, Status::Running | Status::AgentRestarting)
                    && !app.state::<SettingsStore>().browser_pin.lock().unwrap().as_ref()
                        .is_some_and(|(origin, ip)| origin == &remote.address() && enrollment::tailnet(*ip)) => Status::Failed,
                _ => state,
            };
            navigation.lock().unwrap().report(
                &app,
                navigation_target(role, page_state, hub_url, desktop_language(&app)),
            );
        });
        app.exit(0);
    });
    Ok(())
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            reopen_and_start(app)
        }))
        .invoke_handler(tauri::generate_handler![
            start_service,
            open_desktop_settings,
            #[cfg(target_os = "macos")]
            keyboard_control_status,
            #[cfg(target_os = "macos")]
            set_keyboard_control,
            #[cfg(target_os = "macos")]
            screen_capture_status,
            #[cfg(target_os = "macos")]
            request_screen_capture,
            read_desktop_settings,
            save_desktop_settings,
            #[cfg(target_os = "macos")]
            save_mac_agent_preferences,
            #[cfg(target_os = "macos")]
            read_mac_controls,
            #[cfg(target_os = "macos")]
            save_mac_controls,
            #[cfg(target_os = "macos")]
            mac_hub_folders,
            desktop_window_action,
            downloads::reveal_download,
            app_info,
            #[cfg(target_os = "macos")]
            open_keyboard_settings,
            get_desktop_mode,
            request_receipt_code,
            host_session::request_host_code,
            set_desktop_mode,
            restart_desktop_hub,
            get_launch_at_login,
            set_launch_at_login,
            #[cfg(target_os = "macos")]
            get_hide_dock_icon,
            #[cfg(target_os = "macos")]
            set_hide_dock_icon,
            set_desktop_language
        ])
        .setup(build_app)
        .build(tauri::generate_context!())
        .expect("could not initialize Vitals");
    app.run(|app, event| {
        #[cfg(windows)]
        if matches!(&event, RunEvent::WindowEvent { label, event: tauri::WindowEvent::Destroyed, .. } if label == MAIN_WINDOW) {
            // Tauri has now removed the label. Build off the event thread for WebView2.
            let handle = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                let state = handle.state::<Mutex<DashboardNavigation>>();
                let mut navigation = state.lock().unwrap();
                if let Some(visible) = navigation.take_reopen(handle.get_webview_window(MAIN_WINDOW).is_none()) {
                    let result = navigation.build_window(&handle);
                    if let Err(error) = result.and_then(|window| if visible { window.show() } else { Ok(()) }) {
                        *handle.state::<DashboardOrigin>().lock().unwrap() = None;
                        eprintln!("Could not reopen the Vitals dashboard: {error}");
                    }
                }
            });
        }
        #[cfg(target_os = "macos")]
        match &event {
            RunEvent::Reopen {
                has_visible_windows: false,
                ..
            } => reopen_and_start(app),
            RunEvent::WindowEvent {
                event: WindowEvent::Destroyed,
                ..
            } if !app
                .webview_windows()
                .values()
                .any(|window| window.is_visible().unwrap_or(false)) =>
            {
                refresh_dock_policy(app, false);
            }
            _ => {}
        }
        #[cfg(not(target_os = "macos"))]
        let _ = app;
        if let RunEvent::ExitRequested {
            api, code: None, ..
        } = event
        {
            // Tauri requests an uncoded exit when the last window is destroyed.
            // Quit from the native menus still stops the services before app.exit(0).
            api.prevent_exit();
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dashboard_preferences_allow_opening_keyboard_settings() {
        let dashboard = include_str!("../permissions/desktop-preferences.toml");
        let mut commands = dashboard
            .lines()
            .find_map(|line| line.strip_prefix("commands.allow = "))
            .unwrap()
            .trim_matches(['[', ']'])
            .split(',')
            .map(str::trim);
        assert!(commands.any(|command| command == "\"open_keyboard_settings\""));
    }

    #[test]
    fn desktop_mode_view_reports_device_id_only_in_remote_mode() {
        let home = tempfile::tempdir().unwrap();
        let (store, _) = SettingsStore::load(home.path());
        let mut device_id = None;
        store
            .apply(
                Selection::Remote,
                "https://hub.example.test/",
                "fixture-token",
                |role| {
                    let Role::Remote(remote) = role else {
                        panic!("expected remote mode");
                    };
                    device_id = Some(remote.device_id);
                    Ok(())
                },
            )
            .unwrap();

        let view = serde_json::to_value(store.mode_view()).unwrap();
        assert_eq!(
            view,
            serde_json::json!({
                "mode": "remote",
                "remote_url": "https://hub.example.test/",
                "has_token": true,
                "device_id": device_id.unwrap(),
            })
        );

        store.apply(Selection::Hub, "", "", |_| Ok(())).unwrap();
        let view = serde_json::to_value(store.mode_view()).unwrap();
        assert_eq!(view["mode"], "hub");
        assert_eq!(view["has_token"], true);
        assert_eq!(view.get("device_id"), Some(&serde_json::Value::Null));
    }

    #[test]
    fn mac_permission_commands_are_only_granted_to_the_bundled_settings_window() {
        let cap: serde_json::Value =
            serde_json::from_str(include_str!("../capabilities/desktop-settings.json")).unwrap();
        assert_eq!(cap["local"], true);
        assert!(cap.get("remote").is_none());
        assert_eq!(cap["windows"], serde_json::json!(["desktop-settings"]));
        let desktop = include_str!("../permissions/startup.toml");
        let dashboard = include_str!("../permissions/desktop-preferences.toml");
        for command in [
            "keyboard_control_status",
            "set_keyboard_control",
            "screen_capture_status",
            "request_screen_capture",
        ] {
            assert!(desktop
                .split("allow-manage-desktop-settings")
                .last()
                .unwrap()
                .contains(command));
            assert!(!dashboard.contains(command));
        }
        assert!(!is_bundled_page(
            &Url::parse("https://hub.example.test/settings.html").unwrap(),
            "/settings.html"
        ));
    }

    #[test]
    fn wizard_restart_only_accepts_the_local_hub_address() {
        assert!(is_local_hub_page(
            &Url::parse("http://127.0.0.1:3993/").unwrap()
        ));
        assert!(is_local_hub_page(
            &Url::parse("http://[::1]:4242/").unwrap()
        ));
        assert!(is_local_hub_page(&Url::parse("http://127.0.0.2/").unwrap()));
        for remote in [
            "https://vitals.example.test/",
            "https://127.0.0.1:3993/",
            "http://128.0.0.1/",
        ] {
            assert!(!is_local_hub_page(&Url::parse(remote).unwrap()));
        }
    }

    #[test]
    fn desktop_mode_only_accepts_the_active_dashboard_and_its_grant() {
        let hub = Url::parse("http://127.0.0.1:3993/").unwrap();
        let remote = Url::parse("https://vitals.example.test:8443/").unwrap();
        let hub_grants = [Arc::new(hub.origin().ascii_serialization())];
        let remote_grants = [Arc::new(remote.origin().ascii_serialization())];
        let active = Mutex::new(Some(hub.clone()));

        assert!(permits_dashboard_page("main", &hub, &active, &hub_grants));
        assert!(!permits_dashboard_page("main", &hub, &active, &[]));
        assert!(!permits_dashboard_page(
            SETTINGS_WINDOW,
            &hub,
            &active,
            &hub_grants
        ));
        let file = hub.join("api/scratchpad/files/1").unwrap();
        assert!(!permits_dashboard_page("main", &file, &active, &hub_grants));

        *active.lock().unwrap() = Some(remote.clone());
        assert!(permits_dashboard_page(
            "main",
            &remote,
            &active,
            &remote_grants
        ));
        assert!(!permits_dashboard_page(
            "main",
            &remote,
            &active,
            &hub_grants
        ));
        assert!(!permits_dashboard_page("main", &hub, &active, &hub_grants));
    }

    #[test]
    fn desktop_chrome_only_accepts_the_startup_page_or_granted_dashboard() {
        let startup = bundled_url("/index.html");
        let settings = bundled_url("/settings.html");
        let dashboard = Url::parse("https://vitals.example.test:8443/").unwrap();
        let grants = [Arc::new(dashboard.origin().ascii_serialization())];
        let active = Mutex::new(Some(dashboard.clone()));

        assert!(permits_window_controls(MAIN_WINDOW, &startup, &active, &[]));
        assert!(!permits_window_controls(
            MAIN_WINDOW,
            &settings,
            &active,
            &[]
        ));
        assert!(!permits_window_controls(
            SETTINGS_WINDOW,
            &startup,
            &active,
            &[]
        ));
        assert!(permits_window_controls(
            MAIN_WINDOW,
            &dashboard,
            &active,
            &grants
        ));
        assert!(!permits_window_controls(
            MAIN_WINDOW,
            &dashboard,
            &active,
            &[]
        ));

        *active.lock().unwrap() = None;
        assert!(!permits_window_controls(
            MAIN_WINDOW,
            &dashboard,
            &active,
            &grants
        ));
    }

    #[test]
    #[cfg(windows)]
    fn webview_requires_a_pin_for_the_exact_https_origin() {
        let url = Url::parse("https://example.ts.net").unwrap();
        let pin = (url.clone(), "100.66.4.1".parse().unwrap());
        assert!(browser_environment(&url, None).is_none());
        assert!(browser_environment(&Url::parse("https://other.ts.net").unwrap(), Some(&pin)).is_none());
        let (args, profile) = browser_environment(&url, Some(&pin)).unwrap();
        let changed = (url.clone(), "100.64.1.42".parse().unwrap());
        let (new_args, new_profile) = browser_environment(&url, Some(&changed)).unwrap();
        assert_eq!(profile, new_profile);
        assert_ne!(args, new_args);
        assert!(args.contains("MAP example.ts.net 100.66.4.1"));
        assert!(args.contains("--no-proxy-server"));
        assert!(browser_environment(&url, Some(&(url.clone(), "192.0.2.1".parse().unwrap()))).is_none());
    }

    #[test]
    #[cfg(windows)]
    fn adopts_closed_rc_profile_before_changing_the_resolver_pin() {
        use std::hash::{Hash, Hasher};
        let root = tempfile::tempdir().unwrap();
        let url = Url::parse("https://viewer.ts.net/").unwrap();
        let mut pin = (url.clone(), "100.64.0.7".parse().unwrap());
        let (_, profile) = browser_environment(&url, Some(&pin)).unwrap();
        let mut legacy = std::collections::hash_map::DefaultHasher::new();
        (url.as_str(), &pin.1).hash(&mut legacy);
        let previous = root.path().join(format!("{:016x}", legacy.finish()));
        std::fs::create_dir(&previous).unwrap();
        std::fs::write(previous.join("preferences"), b"prior").unwrap();
        let adopted = viewer_profile(root.path(), &profile, &pin).unwrap();
        pin.1 = "100.64.0.8".parse().unwrap();
        assert_eq!(viewer_profile(root.path(), &profile, &pin).unwrap(), adopted);
        assert_eq!(std::fs::read(adopted.join("preferences")).unwrap(), b"prior");
    }

    #[test]
    fn remote_navigation_excludes_the_hub_and_other_origins() {
        let remote = Role::Remote(settings::Remote {
            url: "https://vitals.example.test/".into(),
            token: "fixture-token".into(),
            device_id: "fixture-device".into(),
            mac_agent: Default::default(),
        });
        let hub = Url::parse("http://127.0.0.1:3993/").unwrap();
        let page = navigation_target(&remote, Status::Running, &hub, Language::English);
        let target = page.url();
        assert_eq!(target.as_str(), "https://vitals.example.test/");
        assert!(!is_bundled_page(target, "/index.html"));
        assert!(!is_bundled_page(target, "/settings.html"));
        let allowed = Mutex::new(page.origin().cloned());
        assert!(is_allowed_origin(&allowed, &target.join("today").unwrap()));
        assert!(!is_allowed_origin(&allowed, &hub));
        for other in [
            "https://vitals.example.test:4430/",
            "http://vitals.example.test/",
            "https://vitals.example.test.other/",
            "blob:https://vitals.example.test/test",
        ] {
            assert!(!is_allowed_origin(&allowed, &Url::parse(other).unwrap()));
        }
        let waiting = navigation_target(&remote, Status::Stopped, &hub, Language::English);
        assert!(is_bundled_page(waiting.url(), "/index.html"));
        assert!(waiting.origin().is_none());
    }

    #[test]
    #[cfg(windows)]
    fn replacement_waits_for_label_release_and_consumes_visibility_once() {
        let mut nav = DashboardNavigation {
            current: MainPage::Startup(bundled_url("/")),
            registered_origins: HashSet::new(),
            reopen_visible: Some(true),
        };
        assert_eq!(nav.take_reopen(false), None);
        assert_eq!(nav.take_reopen(true), Some(true));
        assert_eq!(nav.take_reopen(true), None);
        nav.reopen_visible = Some(false);
        assert!(nav.defer_tray_open(true));
        assert_eq!(nav.reopen_visible, Some(true));
        assert!(!nav.defer_tray_open(false));
        assert_eq!(nav.take_reopen(true), None);
    }

    #[test]
    fn recreated_window_uses_the_reported_page_and_current_dashboard_origin() {
        let hub = Url::parse("http://127.0.0.1:3993/").unwrap();
        let remote = Role::Remote(settings::Remote {
            url: "https://vitals.example.test:8443/".into(),
            token: "fixture-token".into(),
            device_id: "fixture-device".into(),
            mac_agent: Default::default(),
        });
        let remote_url = Url::parse("https://vitals.example.test:8443/").unwrap();
        let grants = [
            Arc::new(hub.origin().ascii_serialization()),
            Arc::new(remote_url.origin().ascii_serialization()),
        ];

        for (role, status, expected, previous) in [
            (&Role::Hub, Status::External, &hub, &remote_url),
            (&remote, Status::Running, &remote_url, &hub),
            (&remote, Status::AgentRestarting, &remote_url, &hub),
        ] {
            let page = navigation_target(role, status, &hub, Language::English);
            let WebviewUrl::External(initial) = page.initial_url() else {
                panic!("running dashboard must open directly");
            };
            assert_eq!(&initial, expected);
            let active = Mutex::new(page.origin().cloned());
            assert!(permits_dashboard_page(
                MAIN_WINDOW,
                &initial,
                &active,
                &grants
            ));
            assert!(!permits_dashboard_page(
                MAIN_WINDOW,
                previous,
                &active,
                &grants
            ));
        }
    }

    #[test]
    fn recreated_startup_window_passes_the_reported_mode_and_status() {
        let hub = Url::parse("http://127.0.0.1:3993/").unwrap();
        let remote = Role::Remote(settings::Remote {
            url: "https://vitals.example.test/".into(),
            token: "fixture-token".into(),
            device_id: "fixture-device".into(),
            mac_agent: Default::default(),
        });
        for (role, status, mode, status_name) in [
            (&Role::Hub, Status::Starting, "hub", "starting"),
            (&remote, Status::Stopped, "remote", "stopped"),
            (&remote, Status::Failed, "remote", "failed"),
            (
                &Role::Unconfigured,
                Status::Unconfigured,
                "unconfigured",
                "unconfigured",
            ),
        ] {
            let page = navigation_target(role, status, &hub, Language::Chinese);
            let WebviewUrl::App(initial) = page.initial_url() else {
                panic!("waiting service status must open the bundled page");
            };
            let url = bundled_url("/").join(initial.to_str().unwrap()).unwrap();
            assert_eq!(&url, page.url());
            assert!(is_bundled_page(&url, "/index.html"));
            assert_eq!(
                url.query(),
                Some(format!("mode={mode}&status={status_name}&language=zh-CN").as_str())
            );
            assert!(page.origin().is_none());
        }
    }
}
