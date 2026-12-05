"""Build the Windows source dashboard when its Vite inputs change."""

from desktop.scripts.check_frontend import verify_assets
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess


def input_digest(frontend):
    inputs = [frontend / name for name in ("index.html", "package.json", "package-lock.json", "vite.config.js")]
    for directory in ("public", "src"):
        inputs.extend(path for path in (frontend / directory).rglob("*") if path.is_file())
    digest = sha256()
    for path in sorted(inputs):
        digest.update(path.relative_to(frontend).as_posix().encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def ensure_dashboard(root):
    frontend = root / "frontend"
    output = root / "backend/static"
    stamp = output / ".source-digest"
    current = input_digest(frontend)
    if (output / "index.html").is_file() and stamp.is_file() and stamp.read_text() == current:
        try:
            verify_assets(output)
        except (OSError, ValueError):
            pass
        else:
            return
    npm = shutil.which("npm.cmd")
    if not npm:
        raise SystemExit("Node.js with npm is required to rebuild the dashboard.")
    subprocess.run([npm, "ci"], cwd=frontend, check=True)
    subprocess.run([npm, "run", "build"], cwd=frontend, check=True)
    verify_assets(output)
    stamp.write_text(current, encoding="ascii")


if __name__ == "__main__":
    ensure_dashboard(Path(__file__).resolve().parent)
