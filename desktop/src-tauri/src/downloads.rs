use super::{desktop_language, is_allowed_origin, require_dashboard, DashboardOrigin, MAIN_WINDOW};
use std::{
    fs, io,
    path::{Path, PathBuf},
    process::Command,
    sync::Mutex,
};
use tauri::{
    ipc::CommandScope, webview::DownloadEvent, Emitter, EventTarget, Manager, Url, Webview,
    WebviewWindow,
};

const FINISHED: &str = "vitals://download-finished";

#[derive(Default)]
pub(super) struct Downloads(Mutex<Vec<(Url, PathBuf)>>);

#[derive(Default)]
pub(super) struct Completed(Mutex<std::collections::VecDeque<(String, PathBuf)>>);

impl Completed {
    fn record(&self, path: &Path) -> String {
        let id = uuid::Uuid::new_v4().to_string();
        let mut files = self.0.lock().unwrap();
        if files.len() >= 64 { files.pop_front(); }
        files.push_back((id.clone(), path.to_owned()));
        id
    }

    fn lookup(&self, id: &str) -> Option<PathBuf> {
        self.0.lock().unwrap().iter().find(|(key, _)| key == id).map(|(_, path)| path.clone())
    }
}

impl Downloads {
    pub(super) fn handle(
        &self,
        webview: &Webview,
        event: DownloadEvent<'_>,
        origin: &DashboardOrigin,
    ) -> bool {
        match event {
            DownloadEvent::Requested { url, destination } => {
                if !allows_download(origin, &url) {
                    return false;
                }
                let file_name = safe_file_name(destination);
                let mut pending = self.0.lock().unwrap();
                let path = webview
                    .app_handle()
                    .path()
                    .download_dir()
                    .ok()
                    .filter(|dir| dir.is_absolute())
                    .and_then(|dir| {
                        fs::create_dir_all(&dir).ok()?;
                        available_path(&dir, &file_name, &pending).ok()
                    });
                let Some(path) = path else {
                    drop(pending);
                    emit_finished(webview, &file_name, None, false);
                    return false;
                };
                *destination = path.clone();
                pending.push((url, path));
            }
            DownloadEvent::Finished { url, path, success } => {
                let mut pending = self.0.lock().unwrap();
                let matching = pending
                    .iter()
                    .enumerate()
                    .filter(|(_, (source, _))| *source == url);
                // WebKit omits the path. Prefer a destination that has appeared on disk,
                // and fall back to request order when the callback has no path.
                let index = if let Some(path) = path.as_ref() {
                    matching
                        .clone()
                        .find(|(_, (_, destination))| destination == path)
                } else {
                    matching.clone().find(|(_, (_, destination))| destination.is_file() == success)
                        .or_else(|| matching.into_iter().next())
                }
                .map(|(index, _)| index);
                if let Some(index) = index {
                    let (_, destination) = pending.remove(index);
                    drop(pending);
                    if allows_download(origin, &url) {
                        let file_name = destination.file_name().unwrap().to_string_lossy();
                        emit_finished(
                            webview,
                            &file_name,
                            success.then_some(destination.as_path()),
                            success,
                        );
                    }
                }
            }
            _ => {}
        }
        true
    }
}

fn allows_download(origin: &DashboardOrigin, url: &Url) -> bool {
    // Deck exports are same-origin blob URLs. Apply the dashboard check to their embedded origin.
    if url.scheme() == "blob" {
        Url::parse(url.path()).is_ok_and(|source| is_allowed_origin(origin, &source))
    } else {
        is_allowed_origin(origin, url)
    }
}

fn emit_finished(webview: &Webview, file_name: &str, path: Option<&Path>, success: bool) {
    // Beta dashboards echo the "path" field back unchanged. Give them the same opaque ID.
    let id = path.map(|p| webview.state::<Completed>().record(p));
    let _ = webview.emit_to(
        EventTarget::webview(MAIN_WINDOW),
        FINISHED,
        serde_json::json!({ "file_name": file_name, "id": id, "path": id, "success": success }),
    );
}

fn safe_file_name(suggested: &Path) -> String {
    let name: String = suggested
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .chars()
        .map(|ch| {
            if ch.is_control() || matches!(ch, '/' | '\\' | ':' | '*' | '?' | '"' | '<' | '>' | '|')
            {
                '_'
            } else {
                ch
            }
        })
        .collect();
    let name = name.replace("..", "_");
    let name = name.trim_end_matches([' ', '.']);
    if name.is_empty() {
        return "download".into();
    }
    let base = name
        .split('.')
        .next()
        .unwrap_or_default()
        .trim_end()
        .to_ascii_uppercase();
    if matches!(
        base.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
    ) || base
        .strip_prefix("COM")
        .or_else(|| base.strip_prefix("LPT"))
        .is_some_and(|suffix| {
            matches!(
                suffix,
                "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "¹" | "²" | "³"
            )
        })
    {
        return format!("_{name}");
    }
    name.to_owned()
}

fn available_path(dir: &Path, name: &str, pending: &[(Url, PathBuf)]) -> io::Result<PathBuf> {
    let mut candidate = dir.join(name);
    let file = Path::new(name);
    let stem = file.file_stem().unwrap_or_default().to_string_lossy();
    let ext = file
        .extension()
        .map_or_else(String::new, |ext| format!(".{}", ext.to_string_lossy()));
    for suffix in 1.. {
        match fs::symlink_metadata(&candidate) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                let key = candidate.to_string_lossy().to_lowercase();
                if !pending
                    .iter()
                    .any(|(_, path)| path.to_string_lossy().to_lowercase() == key)
                {
                    return Ok(candidate);
                }
            }
            Err(error) => return Err(error),
            Ok(_) => {}
        }
        candidate = dir.join(format!("{stem} ({suffix}){ext}"));
    }
    unreachable!("suffix range is unbounded")
}

fn download_file(dir: &Path, path: &Path) -> io::Result<PathBuf> {
    let dir = dir.canonicalize()?;
    let path = path.canonicalize()?;
    if path.starts_with(dir) && path.is_file() {
        Ok(path)
    } else {
        Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "outside Downloads or not a file",
        ))
    }
}

#[tauri::command]
pub(super) fn reveal_download(
    window: WebviewWindow,
    active: tauri::State<'_, DashboardOrigin>,
    scope: CommandScope<String>,
    id: Option<String>,
    path: Option<String>,
) -> Result<(), &'static str> {
    require_dashboard(&window, &active, &scope)?;
    let app = window.app_handle();
    let error = || {
        desktop_language(app).choose(
            "Could not show this file in Downloads.",
            "无法在“下载”中显示此文件。",
        )
    };
    let dir = app.path().download_dir().map_err(|_| error())?;
    let path = app.state::<Completed>().lookup(&id.or(path).ok_or_else(error)?).ok_or_else(error)?;
    let path = download_file(&dir, &path).map_err(|_| error())?;
    reveal_file(&path).map_err(|_| error())
}

#[cfg(windows)]
fn reveal_file(path: &Path) -> io::Result<()> {
    use std::os::windows::process::CommandExt;

    // Explorer expects a normal drive or UNC path, without the canonical verbatim prefix.
    let path = path.to_string_lossy();
    let target = if let Some(unc) = path.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{unc}")
    } else {
        path.strip_prefix(r"\\?\").unwrap_or(&path).to_owned()
    };
    if target.contains('"') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid Explorer path",
        ));
    }
    Command::new("explorer.exe")
        .raw_arg(format!("/select,\"{target}\""))
        .spawn()
        .map(|_| ())
}

#[cfg(target_os = "macos")]
fn reveal_file(path: &Path) -> io::Result<()> {
    Command::new("/usr/bin/open")
        .arg("-R")
        .arg(path)
        .spawn()
        .map(|_| ())
}

#[cfg(not(any(windows, target_os = "macos")))]
fn reveal_file(_path: &Path) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "unsupported desktop platform",
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reveal_only_resolves_completed_download_ids() {
        let records = Completed::default();
        let path = Path::new("example.pdf");
        let id = records.record(path);
        assert_eq!(records.lookup(&id).as_deref(), Some(path));
        assert!(records.lookup(r"\\server\file").is_none());
    }

    #[test]
    fn only_dashboard_origin_can_download() {
        let origin = std::sync::Arc::new(Mutex::new(Some(
            Url::parse("https://hub.example/").unwrap(),
        )));
        for url in [
            "https://hub.example/backup",
            "blob:https://hub.example/export-id",
        ] {
            assert!(allows_download(&origin, &Url::parse(url).unwrap()));
        }
        for url in [
            "https://elsewhere.example/backup",
            "blob:https://elsewhere.example/export-id",
            "blob:null/export-id",
        ] {
            assert!(!allows_download(&origin, &Url::parse(url).unwrap()));
        }
    }

    #[test]
    fn download_destination_avoids_existing_and_pending_names() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join("report.zip"), b"previous").unwrap();
        let pending = [(
            Url::parse("https://hub.example/download").unwrap(),
            dir.path().join("report (1).zip"),
        )];
        assert_eq!(
            available_path(dir.path(), "report.zip", &pending).unwrap(),
            dir.path().join("report (2).zip")
        );
        assert_eq!(
            safe_file_name(Path::new("folder/../bad..name.zip")),
            "bad_name.zip"
        );
        assert_eq!(safe_file_name(Path::new("NUL.txt")), "_NUL.txt");
    }

    #[test]
    fn reveal_requires_a_file_inside_downloads() {
        let root = tempfile::tempdir().unwrap();
        let dir = root.path().join("Downloads");
        fs::create_dir(&dir).unwrap();
        let inside = dir.join("report.zip");
        fs::write(&inside, []).unwrap();
        fs::write(root.path().join("private.zip"), []).unwrap();
        assert_eq!(
            download_file(&dir, &inside).unwrap(),
            inside.canonicalize().unwrap()
        );
        assert!(download_file(&dir, &dir.join("../private.zip")).is_err());
        assert!(download_file(&dir, &dir).is_err());
        #[cfg(unix)]
        {
            let link = dir.join("link.zip");
            std::os::unix::fs::symlink(root.path().join("private.zip"), &link).unwrap();
            assert!(download_file(&dir, &link).is_err());
        }
    }
}
