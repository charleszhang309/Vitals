use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fs::File;
use std::io::{self, Read};
use std::path::{Component, Path};

const MAX_BYTES: u64 = 65_536;

#[derive(Deserialize, Serialize)]
pub struct Folder {
    id: String,
    path: String,
}

#[derive(Deserialize, Serialize)]
pub struct Controls {
    dnd_shortcut: String,
    folders: Vec<Folder>,
}

fn read_document(path: &Path) -> io::Result<Value> {
    let file = match File::open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(json!({})),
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
    Ok(document)
}

pub fn read(path: &Path) -> io::Result<Controls> {
    let document = read_document(path)?;
    let folders = document["deck"]["folders"]
        .as_array()
        .map_or_else(Vec::new, |rows| {
            rows.iter()
                .filter_map(|row| serde_json::from_value(row.clone()).ok())
                .collect()
        });
    Ok(Controls {
        dnd_shortcut: document["dnd_shortcut"]
            .as_str()
            .unwrap_or_default()
            .to_owned(),
        folders,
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

pub fn save(path: &Path, mut controls: Controls) -> io::Result<Controls> {
    controls.dnd_shortcut = controls.dnd_shortcut.trim().to_owned();
    let mut ids = HashSet::new();
    for folder in &mut controls.folders {
        folder.id = folder.id.trim().to_owned();
        folder.path = folder.path.trim().to_owned();
    }
    if controls.dnd_shortcut.chars().count() > 256
        || controls.dnd_shortcut.starts_with('-')
        || controls.dnd_shortcut.chars().any(char::is_control)
        || controls.folders.len() > 64
        || controls.folders.iter().any(|folder| {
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

    let mut document = read_document(path)?;
    let root = document.as_object_mut().expect("checked controls object");
    if controls.dnd_shortcut.is_empty() {
        root.remove("dnd_shortcut");
    } else {
        root.insert("dnd_shortcut".into(), json!(controls.dnd_shortcut));
    }
    root.entry("deck").or_insert_with(|| json!({}))["folders"] = json!(controls.folders);
    if serde_json::to_vec(&document)?.len() as u64 >= MAX_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "oversized controls",
        ));
    }
    crate::settings::save_json(path, &document)?;
    Ok(controls)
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
    let Ok(mut child) = Command::new("/usr/bin/curl")
        .args([
            "--disable",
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
            "dnd_shortcut": " Focus ", "folders": [{"id":"work", "path":"/Users/mac/Documents"}]
        }))
        .unwrap();
        save(&path, controls).unwrap();
        let saved = read_document(&path).unwrap();
        assert_eq!(saved["other"], 42);
        assert_eq!(saved["deck"]["future"], true);
        assert_eq!(read(&path).unwrap().folders[0].id, "work");
        assert_eq!(saved["dnd_shortcut"], "Focus");
    }

    #[test]
    fn rejects_unsafe_paths_and_filters_invalid_hub_ids() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("macos-controls.json");
        for value in ["relative", "/a/../b", "//network/path"] {
            let controls = serde_json::from_value(json!({
                "dnd_shortcut":"", "folders":[{"id":"work", "path":value}]
            }))
            .unwrap();
            assert!(save(&path, controls).is_err());
        }
        let choices = folder_choices(
            br#"{"folders":[{"id":"one","name":"One"},{"id":"../bad","name":"Bad"}]}"#,
        );
        assert_eq!(choices.len(), 1);
        assert_eq!(choices[0].id, "one");
    }
}
