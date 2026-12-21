#!/bin/bash
set -euo pipefail

scripts="$(cd "$(dirname "$0")" && pwd)"
desktop="$(dirname "$scripts")"
project="$(dirname "$desktop")"
python="$project/.venv/bin/python"
export PATH="$HOME/.cargo/bin:$PATH"

if [[ "$(uname -s)" != Darwin ]]; then
    printf '%s\n' '请在 macOS 上构建 Vitals.app。' >&2
    exit 1
fi
local_identity="$("$scripts/create_signing_identity.sh" --find)" || local_identity=
if [[ ${APPLE_SIGNING_IDENTITY+x} != x && -n "$local_identity" ]]; then
    APPLE_SIGNING_IDENTITY="$local_identity"
fi
export APPLE_SIGNING_IDENTITY="${APPLE_SIGNING_IDENTITY:--}"
if [[ "$APPLE_SIGNING_IDENTITY" == "-" && ( -n "${VITALS_RELEASE_TAG:-}" || "${GITHUB_REF_TYPE:-}" == tag ) ]]; then
    printf '%s\n' '发布带标签的版本需要有效的签名身份。请设置 APPLE_SIGNING_IDENTITY。' >&2
    exit 1
fi
if [[ "$APPLE_SIGNING_IDENTITY" == 'Vitals Local Signing' && -z "$local_identity" ]]; then
    printf '%s\n' 'The verified Vitals Local Signing identity is unavailable; refusing a release build.' >&2
    exit 1
fi
local_signing=false
if [[ -n "$local_identity" ]] && [[ "$APPLE_SIGNING_IDENTITY" == "$local_identity" || "$APPLE_SIGNING_IDENTITY" == 'Vitals Local Signing' ]]; then
    APPLE_SIGNING_IDENTITY="$local_identity"
    local_signing=true
fi

target="$(rustc -vV | awk '/^host: / { print $2 }')"
case "$target" in
    aarch64-apple-darwin) arch=arm64 ;;
    x86_64-apple-darwin) arch=x86_64 ;;
    *) printf '%s\n' '请使用 macOS 原生 Rust 工具链。' >&2; exit 1 ;;
esac

if [[ ! -x "$python" ]]; then
    "${VITALS_PYTHON:-python3}" -m venv "$project/.venv"
fi
if [[ "$("$python" -c 'import platform; print(platform.machine())')" != "$arch" ]]; then
    printf '%s\n' 'Python 的架构必须与 Rust 工具链一致。请使用同架构的 Python 虚拟环境。' >&2
    exit 1
fi

# Remove the local account path from Rust source locations in the release binary.
if [[ ${CARGO_ENCODED_RUSTFLAGS+x} == x ]]; then
    IFS=$'\x1f' read -r -a rustflags <<< "$CARGO_ENCODED_RUSTFLAGS"
else
    read -r -a rustflags <<< "${RUSTFLAGS:-}"
fi
rustflags+=("--remap-path-prefix=$HOME=/vitals-build" "--remap-path-prefix=$project=/vitals-source")
export CARGO_ENCODED_RUSTFLAGS="$(IFS=$'\x1f'; printf '%s' "${rustflags[*]}")"

build="$desktop/.build/$target"
static="$build/static"
binaries="$desktop/src-tauri/binaries"
mkdir -p "$build" "$binaries"

npm --prefix "$project/frontend" ci
npm --prefix "$project/frontend" run build -- --outDir "$static"
cp "$project/frontend/node_modules/glisse/LICENSE" "$static/glisse-LICENSE.txt"
"$python" "$scripts/check_frontend.py" "$static"
"$python" -m pip install pyinstaller==6.22.3 -r "$project/backend/requirements.txt" -r "$project/mac_agent/requirements.txt"

pyinstaller=(
    --noconfirm --onefile --console --name vitals-hub --target-architecture "$arch"
    --paths "$project" --distpath "$build/frozen" --workpath "$build/work" --specpath "$build"
    --add-data "$static:backend/static" --add-data "$project/backend/agent.md:backend"
    --add-data "$project/plugins/obs-studio/manifest.json:plugins/obs-studio"
    --add-data "$project/plugins/obs-studio/plugin.py:plugins/obs-studio"
    --add-data "$project/plugins/davinci-resolve/manifest.json:plugins/davinci-resolve"
    --add-data "$project/plugins/davinci-resolve/plugin.py:plugins/davinci-resolve"
    --add-data "$project/plugins/vscode-cursor/manifest.json:plugins/vscode-cursor"
    --add-data "$project/plugins/vscode-cursor/plugin.py:plugins/vscode-cursor"
    --add-data "$project/plugins/music-plus/manifest.json:plugins/music-plus"
    --add-data "$project/plugins/music-plus/plugin.py:plugins/music-plus"
    --hidden-import caldav.davclient --collect-submodules uvicorn --hidden-import mac_agent.agent
    --osx-entitlements-file "$desktop/src-tauri/Entitlements.plist"
)
if [[ "$APPLE_SIGNING_IDENTITY" != "-" && "$local_signing" == false ]]; then
    pyinstaller+=(--codesign-identity "$APPLE_SIGNING_IDENTITY")
fi
"$python" -m PyInstaller "${pyinstaller[@]}" "$scripts/sidecar_entry.py"
"$build/frozen/vitals-hub" --check-caldav
/usr/bin/install -m 755 "$build/frozen/vitals-hub" "$binaries/vitals-hub-$target"

npm --prefix "$desktop" ci
tauri=(build --target "$target")
if [[ "$APPLE_SIGNING_IDENTITY" == "-" || "$local_signing" == true ]]; then
    # Both local signing modes lack a Developer ID team. Tauri signs the final
    # Sidecar and app together, with library validation compatible with the
    # ad-hoc Python libraries extracted by the local Sidecar.
    tauri+=(--config '{"bundle":{"macOS":{"hardenedRuntime":false}}}')
fi
# Tauri can create the drag-to-Applications image without controlling Finder.
CI=true npm --prefix "$desktop" run tauri -- "${tauri[@]}" -- --locked

target_dir="$(cargo metadata --locked --no-deps --format-version 1 --manifest-path "$desktop/src-tauri/Cargo.toml" |
    "$python" -c 'import json, sys; print(json.load(sys.stdin)["target_directory"])')"
"$python" "$scripts/check_macos_privacy.py" "$target_dir/$target/release/bundle/macos/Vitals.app" "$project"
