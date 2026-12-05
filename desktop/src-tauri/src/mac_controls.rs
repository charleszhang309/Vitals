use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fs::File;
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{self, Read};
use std::path::{Component, Path};
use std::sync::Mutex;

const MAX_BYTES: u64 = 65_536;
static WRITE_LOCK: Mutex<()> = Mutex::new(());

#[derive(Deserialize, Serialize)]
pub struct Folder {
    id: String,
    path: String,
    #[serde(skip_deserializing)]
    available: bool,
}

#[derive(Serialize)]
pub struct Controls {
    dnd_shortcut: String,
    folders: Vec<Folder>,
    revision: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ControlsPatch {
    dnd_shortcut: Option<String>,
    folders: Option<Vec<Folder>>,
    revision: Option<String>,
}

fn read_document(path: &Path) -> io::Result<(Value, String)> {
    let file = match File::open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            return Ok((json!({}), "missing".into()))
        }
        Err(error) => return Err(error),
    };
    let mut bytes = Vec::new();
    file.take(MAX_BYTES + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "oversized controls",
        ));
    }
    let document: Value = serde_json::from_slice(&bytes)?;
    if !document.is_object() || document.get("deck").is_some_and(|deck| !deck.is_object()) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid controls",
        ));
    }
    let mut hash = DefaultHasher::new();
    bytes.hash(&mut hash);
    Ok((document, format!("{:016x}", hash.finish())))
}

pub fn read(path: &Path) -> io::Result<Controls> {
    let (document, revision) = read_document(path)?;
    let mut folders = saved_folders(&document);
    for folder in &mut folders {
        folder.available = Path::new(&folder.path).is_dir();
    }
    Ok(Controls {
        dnd_shortcut: document["dnd_shortcut"]
            .as_str()
            .unwrap_or_default()
            .to_owned(),
        folders,
        revision,
    })
}

fn saved_folders(document: &Value) -> Vec<Folder> {
    document["deck"]["folders"]
        .as_array()
        .map_or_else(Vec::new, |rows| {
            rows.iter()
                .filter_map(|row| serde_json::from_value(row.clone()).ok())
                .collect()
        })
}

pub fn valid_id(id: &str) -> bool {
    let alphanumeric = |byte: u8| byte.is_ascii_lowercase() || byte.is_ascii_digit();
    id.len() <= 48
        && id.bytes().next().is_some_and(alphanumeric)
        && id
            .bytes()
            .all(|byte| alphanumeric(byte) || matches!(byte, b'-' | b'_'))
}

pub fn save(path: &Path, controls: ControlsPatch) -> io::Result<Controls> {
    let _guard = WRITE_LOCK
        .lock()
        .map_err(|_| io::Error::other("controls lock poisoned"))?;
    let (mut document, revision) = read_document(path)?;
    if controls.folders.is_some() && controls.revision.as_deref() != Some(revision.as_str()) {
        return Err(io::Error::new(
            io::ErrorKind::WouldBlock,
            "controls changed",
        ));
    }
    if let Some(folders) = controls.folders {
        let folders = validated_folders(folders, &saved_folders(&document))?;
        let root = document.as_object_mut().expect("checked controls object");
        root.entry("deck").or_insert_with(|| json!({}))["folders"] = Value::Array(
            folders
                .iter()
                .map(|folder| json!({"id": folder.id, "path": folder.path}))
                .collect(),
        );
    }
    if let Some(shortcut) = controls.dnd_shortcut {
        let shortcut = shortcut.trim();
        if shortcut.chars().count() > 256
            || shortcut.starts_with('-')
            || shortcut.chars().any(char::is_control)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid shortcut",
            ));
        }
        let root = document.as_object_mut().expect("checked controls object");
        if shortcut.is_empty() {
            root.remove("dnd_shortcut");
        } else {
            root.insert("dnd_shortcut".into(), json!(shortcut));
        }
    }
    if serde_json::to_vec(&document)?.len() as u64 >= MAX_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "oversized controls",
        ));
    }
    crate::settings::save_json_checked(path, &document, || {
        if read_document(path)?.1 != revision {
            return Err(io::Error::new(
                io::ErrorKind::WouldBlock,
                "controls changed",
            ));
        }
        Ok(())
    })?;
    read(path)
}

fn validated_folders(mut folders: Vec<Folder>, previous: &[Folder]) -> io::Result<Vec<Folder>> {
    let mut ids = HashSet::new();
    for folder in &mut folders {
        folder.id = folder.id.trim().to_owned();
        folder.path = folder.path.trim().to_owned();
    }
    if folders.len() > 64
        || folders.iter().any(|folder| {
            let path = Path::new(&folder.path);
            !valid_id(&folder.id)
                || !ids.insert(&folder.id)
                || !folder.path.starts_with('/')
                || folder.path.starts_with("//")
                || folder.path.chars().count() > 1024
                || folder.path.chars().any(char::is_control)
                || path.components().any(|part| part == Component::ParentDir)
        })
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid controls",
        ));
    }

    if folders.iter().any(|folder| {
        !previous
            .iter()
            .any(|saved| saved.id == folder.id && saved.path == folder.path)
            && !Path::new(&folder.path).is_dir()
    }) {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            "folder unavailable",
        ));
    }
    Ok(folders)
}

#[derive(Deserialize, Serialize)]
pub struct FolderChoice {
    id: String,
    name: String,
}

#[cfg(target_os = "macos")]
pub fn hub_folders(url: &tauri::Url) -> Vec<FolderChoice> {
    use std::process::{Command, Stdio};

    let Ok(endpoint) = url.join("/api/deck/catalog") else {
        return Vec::new();
    };
    // Use the saved Hub origin and the system TLS store. The public catalog contains IDs and names.
    let mut command = Command::new("/usr/bin/curl");
    if crate::enrollment::pin_destination(&mut command, &endpoint, true).is_err() {
        return Vec::new();
    }
    let Ok(mut child) = command
        .args([
            "--fail",
            "--silent",
            "--proto",
            "=https,http",
            "--max-time",
            "3",
            "--max-filesize",
            "262144",
            "--",
        ])
        .arg(endpoint.as_str())
        .stdout(Stdio::piped())
        .spawn()
    else {
        return Vec::new();
    };
    let mut output = Vec::new();
    let read = child
        .stdout
        .take()
        .expect("catalog pipe")
        .take(262_145)
        .read_to_end(&mut output);
    if !child.wait().is_ok_and(|status| status.success()) || read.is_err() || output.len() > 262_144
    {
        return Vec::new();
    }
    folder_choices(&output)
}

fn folder_choices(output: &[u8]) -> Vec<FolderChoice> {
    #[derive(Deserialize)]
    struct Catalog {
        folders: Vec<FolderChoice>,
    }
    serde_json::from_slice::<Catalog>(output).map_or_else(
        |_| Vec::new(),
        |catalog| {
            catalog
                .folders
                .into_iter()
                .filter(|folder| valid_id(&folder.id) && folder.name.chars().count() <= 64)
                .take(64)
                .collect()
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn updates_controls_without_discarding_other_options() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("macos-controls.json");
        std::fs::write(
            &path,
            r#"{"dnd_shortcut":"Old","deck":{"future":true},"other":42}"#,
        )
        .unwrap();
        let controls = serde_json::from_value(json!({
            "dnd_shortcut": " Focus ", "folders": [{"id":"work", "path":"/"}],
            "revision": read(&path).unwrap().revision,
        }))
        .unwrap();
        save(&path, controls).unwrap();
        let (saved, _) = read_document(&path).unwrap();
        assert_eq!(saved["other"], 42);
        assert_eq!(saved["deck"]["future"], true);
        assert_eq!(read(&path).unwrap().folders[0].id, "work");
        assert_eq!(saved["dnd_shortcut"], "Focus");
    }

    #[test]
    fn scalar_edit_preserves_new_folders_and_stale_list_is_rejected() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("macos-controls.json");
        std::fs::write(&path, r#"{"dnd_shortcut":"Old"}"#).unwrap();
        let before = serde_json::to_value(read(&path).unwrap()).unwrap();
        let revision = before["revision"].as_str().unwrap();
        std::fs::write(
            &path,
            r#"{"dnd_shortcut":"Old","deck":{"folders":[{"id":"work","path":"/Volumes/Unavailable/Projects"}]}}"#,
        ).unwrap();
        let scalar = serde_json::from_value(json!({"dnd_shortcut":"Focus"})).unwrap();
        let updated = serde_json::to_value(save(&path, scalar).unwrap()).unwrap();
        assert_eq!(updated["dnd_shortcut"], "Focus");
        assert_eq!(updated["folders"][0]["id"], "work");
        assert_eq!(updated["folders"][0]["available"], false);
        let retained = serde_json::from_value(json!({"folders": [
            {"id":"work", "path":"/Volumes/Unavailable/Projects"},
            {"id":"home", "path":"/"}
        ], "revision": updated["revision"]}))
        .unwrap();
        let retained = save(&path, retained).unwrap();
        assert_eq!(retained.folders.len(), 2);
        let missing = serde_json::from_value(json!({"folders": [
            {"id":"work", "path":"/Volumes/Unavailable/Other"}
        ], "revision": retained.revision}))
        .unwrap();
        assert_eq!(
            save(&path, missing).err().unwrap().kind(),
            io::ErrorKind::NotFound
        );
        let stale = serde_json::from_value(json!({"folders": [], "revision": revision})).unwrap();
        assert_eq!(
            save(&path, stale).err().unwrap().kind(),
            io::ErrorKind::WouldBlock
        );
        let removal =
            serde_json::from_value(json!({"folders": [], "revision": retained.revision})).unwrap();
        assert!(save(&path, removal).unwrap().folders.is_empty());
    }

    #[test]
    fn rejects_unsafe_paths_and_filters_invalid_hub_ids() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("macos-controls.json");
        for value in ["relative", "/a/../b", "//network/path"] {
            let controls = serde_json::from_value(json!({
                "dnd_shortcut":"", "folders":[{"id":"work", "path":value}],
                "revision": read(&path).unwrap().revision,
            }))
            .unwrap();
            assert_eq!(
                save(&path, controls).err().unwrap().kind(),
                io::ErrorKind::InvalidInput
            );
        }
        let choices = folder_choices(
            br#"{"folders":[{"id":"one","name":"One"},{"id":"../bad","name":"Bad"}]}"#,
        );
        assert_eq!(choices.len(), 1);
        assert_eq!(choices[0].id, "one");
    }
}
