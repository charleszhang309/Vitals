"""Read-only project snapshots. All work for one request shares a deadline."""
import ctypes
from functools import lru_cache
from hashlib import blake2s, sha1, sha256
import os
from pathlib import Path
import re
import secrets
import shutil
from contextlib import closing, suppress
import stat
import subprocess
from threading import Thread
import time

from .codex_changes import MAX_FILES, MAX_FILE, blocks, names, secret, unquote
from .codex_client import Job, NO_WINDOW, environment
from .codex_requests import Display, displayed, visible


MAX_OUTPUT = 2 * 1024 * 1024
MAX_CONFIG = 256 * 1024


class Unavailable(Exception):
    def __init__(self, reason="unsafe_repo"):
        self.reason = reason
        super().__init__(reason)


def fields(raw):
    start = 0
    while (end := raw.find(b"\0", start)) >= 0:
        yield raw[start:end]
        start = end + 1


def reserved(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return bool(re.fullmatch(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])",
                             part.partition(".")[0].rstrip(), re.I) or re.search(r'[<>:"|?*\x00-\x1f]', part))


def checked(path):
    """Inspect components without resolving even the first reparse point."""
    if (not path.is_absolute() or ".." in path.parts or str(path).startswith(("//", "\\\\"))
            or os.name == "nt" and (not re.fullmatch("[A-Za-z]:", path.drive)
                                    or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3 or ":" in str(path)[2:]
                                    or any(p.endswith((" ", ".")) or reserved(p)
                                           for p in path.parts[1:]))):
        raise Unavailable()
    here = Path(path.anchor)
    for part in path.parts[1:]:
        here /= part
        try:
            info = here.lstat()
        except (FileNotFoundError, NotADirectoryError):
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Unavailable()
    return path


@lru_cache(maxsize=1)
def executables(search):
    result = []
    for entry in search.split(os.pathsep):
        base = Path(entry.strip('"'))
        if not base.is_absolute():
            continue
        try:
            exe = checked(base / ("git.exe" if os.name == "nt" else "git"))
            if exe.is_file():
                result.append(exe.resolve(strict=True))
        except (OSError, ValueError, Unavailable):
            continue
    return tuple(result)


def read_file(path, limit=MAX_CONFIG):
    try:
        checked(path).lstat()
    except FileNotFoundError:
        return None
    with open_regular(path) as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise Unavailable()
    return raw


def metadata(path, limit=MAX_CONFIG):
    raw = read_file(path, limit)
    if raw is None:
        return None
    if b"\0" in raw:
        raise Unavailable()
    try:
        return raw.decode("utf-8-sig").rstrip("\r\n")
    except UnicodeError:
        raise Unavailable() from None


def local_target(base, value):
    value = (value or "").replace("\\", "/")
    if (not value or value.startswith(("//", "~", "%", '"')) or re.match(r"^[a-zA-Z]:(?!/)", value)
            or os.name == "nt" and value.startswith("/") or "\n" in value or "\r" in value):
        raise Unavailable()
    return checked(Path(os.path.normpath(base / value)))


def preflight(folder):
    checked(folder)
    for root in (folder, *folder.parents):
        dot = checked(root / ".git")
        if dot.exists():
            break
    else:
        raise Unavailable("not_a_repo")
    gitdir = shared = dot
    if dot.is_file():
        prefix, _, target = metadata(dot).partition(": ")
        if prefix != "gitdir":
            raise Unavailable()
        gitdir = local_target(root, target)
        shared = local_target(gitdir, metadata(gitdir / "commondir"))
        if (gitdir.parent != shared / "worktrees"
                or local_target(gitdir, metadata(gitdir / "gitdir")) != dot):
            raise Unavailable()
    elif not dot.is_dir() or metadata(dot / "commondir") is not None:
        raise Unavailable()
    objects = checked(shared / "objects")
    if not objects.is_dir() or not checked(shared / "refs").is_dir():
        raise Unavailable()
    for name in ("alternates", "http-alternates"):
        if checked(objects / "info" / name).exists():
            raise Unavailable()
    for entry in objects.iterdir():
        if re.fullmatch("pack|info|[a-f0-9]{2}", entry.name, re.I):
            if not checked(entry).is_dir():
                raise Unavailable()
    return root, gitdir, shared


def ref_name(value):
    if (not value.startswith("refs/") or len(value) > 1024 or ".." in value or "@{" in value
            or re.search(r'[\x00-\x20\x7f~^:?*\\\[]', value)
            or any(not p or p.startswith(".") or p.endswith((".", ".lock")) for p in value.split("/"))):
        raise Unavailable()
    return value


def resolve_head(gitdir, shared, config, width):
    def oid(value):
        if not re.fullmatch(f"[a-fA-F0-9]{{{width}}}", value) or not value.strip("0"):
            raise Unavailable()
        return value.lower()

    packed = None

    def resolve(name):
        nonlocal packed
        value = metadata(shared / ref_name(name))
        if value is not None:
            return oid(value)
        if packed is None:
            packed = metadata(shared / "packed-refs", 4 * 1024 * 1024) or ""
        for line in packed.splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            value, space, key = line.partition(" ")
            if not space:
                raise Unavailable()
            if key == name:
                return oid(value)
        return None

    head = metadata(gitdir / "HEAD") or ""
    if not head.startswith("ref: refs/heads/"):
        return oid(head), None, None
    branch = head[len("ref: refs/heads/"):]
    commit = resolve(head[5:])
    remote = config.get(f"branch.{branch}.remote", "")
    merge = config.get(f"branch.{branch}.merge", "")
    upstream = None
    if commit and merge.startswith("refs/heads/") and re.fullmatch(r"\.|[\w-][\w.-]{0,254}", remote):
        try:
            ref_name(merge)
            upstream = resolve(merge if remote == "." else f"refs/remotes/{remote}/{merge[11:]}")
        except (OSError, ValueError, Unavailable):
            pass
    return commit, branch, upstream


CORE = ("autocrlf", "eol", "ignorecase", "symlinks", "filemode", "precomposeunicode", "longpaths")
BOOL = {"yes": "true", "on": "true", "1": "true", "true": "true",
        "no": "false", "off": "false", "0": "false", "false": "false", "": "false"}


def minimal_config(config, fmt):
    lines = ["[core]", "bare=false", f"repositoryformatversion={int(fmt == 'sha256')}"]
    for key in CORE:
        raw = config.get("core." + key)
        if raw is None:
            continue
        raw = raw.lower()
        if key == "eol":
            value = raw if raw in ("lf", "crlf", "native") else None
        elif key == "autocrlf" and raw == "input":
            value = raw
        else:
            value = BOOL.get(raw)
        if value is None:
            raise Unavailable()
        lines.append(f"{key}={value}")
    if fmt == "sha256":
        lines.extend(["[extensions]", "objectformat=sha256"])
    lines.extend(["[diff]", "autoRefreshIndex=false"])
    return "\n".join(lines) + "\n"


def windows_directory(path, create):
    """Set a protected inheritable ACL at creation, including on Python 3.12."""
    from ctypes import byref, c_void_p, wintypes
    from .host_secret_windows import SecurityAttributes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)

    def require(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    # TOKEN_USER begins with the current account SID (maximum 68 bytes).
    token = ctypes.create_string_buffer(128)
    size = wintypes.DWORD()
    require(security.GetTokenInformation(wintypes.HANDLE(-4), 1, token, len(token), byref(size)))
    user = c_void_p.from_buffer(token)
    descriptor = c_void_p()
    if create:
        sid = wintypes.LPWSTR()
        require(security.ConvertSidToStringSidW(user, byref(sid)))
        try:
            sddl = f"O:{sid.value}D:P(A;OICI;FA;;;{sid.value})"
            require(security.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, byref(descriptor), None))
            attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
            require(kernel.CreateDirectoryW(str(path), byref(attributes)))
        finally:
            kernel.LocalFree(descriptor)
            kernel.LocalFree(sid)
        return

    owner, acl, ace = c_void_p(), c_void_p(), c_void_p()
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION.
    error = security.GetNamedSecurityInfoW(str(path), 1, 5, byref(owner), None, byref(acl), None, byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        # Require one inheritable ACCESS_ALLOWED_ACE for the process user.
        # ACL.AceCount is at byte 4, ACCESS_ALLOWED_ACE.SidStart at byte 8.
        if (not owner or not security.EqualSid(user, owner) or not acl
                or ctypes.c_ushort.from_address(acl.value + 4).value != 1
                or not security.GetAce(acl, 0, byref(ace))
                or ctypes.string_at(ace, 2) != bytes((0, 3))
                or not security.EqualSid(user, c_void_p(ace.value + 8))):
            raise PermissionError
    finally:
        kernel.LocalFree(descriptor)


def mkdir_private(path):
    if os.name == "nt":
        windows_directory(path, True)
    else:
        path.mkdir(mode=0o700)


def verify_private(path):
    info = checked(path).lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise PermissionError
    if os.name == "nt":
        windows_directory(path, False)
    elif info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError
    return info


def cleanup_stale(base):
    cutoff = time.time() - 600
    with suppress(Exception):
        for old in base.iterdir():
            if not re.fullmatch(r"snapshot-[a-f0-9]{32}", old.name):
                continue
            with suppress(Exception):
                if verify_private(old).st_mtime >= cutoff:
                    continue
                # A crash can precede lease creation. A locked lease always wins.
                with suppress(FileNotFoundError):
                    with checked(old / "lease").open("r+b") as lease:
                        lock(lease)
                shutil.rmtree(old)


def private_directory(root, base):
    if base.is_relative_to(root):
        raise Unavailable()
    try:
        checked(base)
        with suppress(FileExistsError):
            mkdir_private(base)
        verify_private(base)
        cleanup_stale(base)
        path = base / ("snapshot-" + secrets.token_hex(16))
        mkdir_private(path)
        try:
            verify_private(path)
        except BaseException:
            with suppress(OSError):
                path.rmdir()
            raise
        return path
    except (OSError, Unavailable):
        raise Unavailable("failed") from None


def lock(lease):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)


class Git:
    def __init__(self, folder, deadline, base):
        self.folder = folder
        self.deadline = deadline
        self.env = {k: v for k, v in environment().items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
                        GIT_ALLOW_PROTOCOL="", GIT_ATTR_NOSYSTEM="1", LC_ALL="C")
        self.root, gitdir, shared = preflight(folder)
        self.identity = folder.stat()
        self.exe = next((p for p in executables(self.env.get("PATH", ""))
                         if not p.is_relative_to(self.root) and not p.is_relative_to(shared)), None)
        if not self.exe:
            raise Unavailable("git_missing")
        self.private = private_directory(self.root, base)
        self.lease = None
        try:
            self.lease = (self.private / "lease").open("xb")
            lock(self.lease)
            self.prepare(gitdir, shared)
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            if self.lease:
                self.lease.close()
        finally:
            # Windows can briefly retain the cwd of a terminated job member.
            for delay in (0, .01, .05, .1):
                if delay:
                    time.sleep(delay)
                try:
                    shutil.rmtree(self.private)
                    return
                except FileNotFoundError:
                    return
                except PermissionError:
                    if delay == .1:
                        raise

    def settings(self, *scope):
        args = ["config", *scope, "--no-includes", "-z"]
        owner = scope[0] in ("--system", "--global")
        if owner:
            args.extend(["--get-regexp", r"^core\.(" + "|".join(CORE) + "|excludesfile)$"])
        else:
            args.append("--list")
        raw, _ = self.run(*args, strict=True, owner=owner)
        result = {}
        for record in fields(raw):
            key, sep, value = record.partition(b"\n")
            if not key.startswith((b"core.", b"branch.", b"extensions.")):
                continue
            name = key.decode()
            if (name in ("core.excludesfile", "core.repositoryformatversion")
                    or name.removeprefix("core.") in CORE or name.startswith("extensions.")
                    or name.startswith("branch.") and name.endswith((".remote", ".merge"))):
                result[name] = value.decode() if sep else "true"
        return result

    def repo_settings(self, path):
        data = read_file(path)
        if not data:
            return {}
        copy = self.private / "source"
        copy.write_bytes(data)
        return self.settings("--file", str(copy))

    def prepare(self, gitdir, shared):
        private = self.private
        for name in ("refs", "objects/info", "info", "hooks"):
            (private / name).mkdir(parents=True)
        empty = private / "empty"
        empty.touch()
        self.args = [str(self.exe), "--no-pager", "--literal-pathspecs",
                     f"--git-dir={private}", f"--work-tree={self.root}"]
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(empty), GIT_CONFIG_SYSTEM=str(empty))
        self.env.update(TMP=str(private), TEMP=str(private), TMPDIR=str(private))
        config = self.settings("--system")
        owner = self.settings("--global")
        config.update(owner)
        home = Path(self.env.get("HOME") or Path.home())
        default = Path(self.env.get("XDG_CONFIG_HOME") or home / ".config") / "git/ignore"
        excludes = owner.get("core.excludesfile")
        ignore = default
        if excludes:
            ignore = home / excludes[2:] if excludes.startswith("~/") else Path(excludes)
        if ignore.is_relative_to(self.root):
            raise Unavailable()
        (private / "ignore").write_bytes(read_file(ignore, MAX_OUTPUT) or b"")
        self.env.update(HOME=str(private), XDG_CONFIG_HOME=str(private))
        local = self.repo_settings(shared / "config")
        worktree_config = BOOL.get(local.get("extensions.worktreeconfig", "").lower())
        if worktree_config is None:
            raise Unavailable()
        if worktree_config == "true":
            local.update(self.repo_settings(gitdir / "config.worktree"))
        for key in local:
            if key.startswith("extensions.") and key not in (
                    "extensions.worktreeconfig", "extensions.objectformat", "extensions.partialclone"):
                raise Unavailable()
        config.update(local)
        if config.get("core.repositoryformatversion", "0") not in ("0", "1"):
            raise Unavailable()
        fmt = config.get("extensions.objectformat", "sha1").lower()
        if fmt not in ("sha1", "sha256"):
            raise Unavailable()
        width = 64 if fmt == "sha256" else 40
        self.commit, self.branch, self.upstream = resolve_head(gitdir, shared, config, width)
        self.base = self.commit or (sha256 if width == 64 else sha1)(b"tree 0\0").hexdigest()
        (private / "HEAD").write_text((self.commit or "ref: refs/heads/unborn") + "\n", newline="\n")
        (private / "config").write_text(minimal_config(config, fmt), newline="\n")
        (private / "info/exclude").write_bytes(read_file(shared / "info/exclude", MAX_OUTPUT) or b"")
        objects = (shared / "objects").as_posix()
        if "\n" in objects or "\r" in objects:
            raise Unavailable()
        (private / "objects/info/alternates").write_bytes((objects + "\n").encode())
        def copy(name):
            # Git rechecks entries at least as new as the index. Keep its time,
            # taken before reading, so a same-size edit right after a commit is seen.
            source = gitdir / name
            try:
                stamp = checked(source).lstat().st_mtime_ns
            except FileNotFoundError:
                return None
            data = read_file(source, 64 * 1024 * 1024)
            if data is not None:
                (private / name).write_bytes(data)
                os.utime(private / name, ns=(stamp, stamp))
            return data

        index = copy("index")
        if index is not None:
            # A split index names its shared base by the binary checksum
            # immediately following the link extension's size.
            for match in re.finditer(b"link\x00", index):
                self.remaining()
                start = match.start() + 8
                size = int.from_bytes(index[start - 4:start], "big")
                if size < width // 2 or start + size > len(index) - width // 2:
                    continue
                name = "sharedindex." + index[start:start + width // 2].hex()
                if copy(name):
                    break
        self.args.extend(["-c", f"core.excludesFile={private / 'ignore'}",
                          "-c", f"core.attributesFile={empty}", "-c", "diff.autoRefreshIndex=false"])
        self.prefix = self.folder.relative_to(self.root).as_posix()
        self.signature = sha256(self.base.encode())
        if index is not None:
            self.signature.update(index)

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise Unavailable("timeout")
        return seconds

    def run(self, *args, strict=False, owner=False):
        command = self.args
        env = self.env
        if args[0] == "config":
            command = self.args[:3]
            env = dict(env, GIT_CEILING_DIRECTORIES=str(self.private.parent))
            if owner:
                for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
                    env.pop(key)
        elif not os.path.samestat(self.identity, checked(self.folder).stat()):
            raise Unavailable()
        self.remaining()
        job = Job(git=True) if os.name == "nt" else None
        process = reader = None
        data = bytearray()

        def drain():
            while chunk := process.stdout.read(65536):
                data.extend(chunk)
                if len(data) > MAX_OUTPUT:
                    process.kill()
                    break

        try:
            process = subprocess.Popen([*command, *args], cwd=self.private, env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       creationflags=NO_WINDOW | (4 if job else 0))
            if job:
                job.attach(process)
            reader = Thread(target=drain, daemon=True)
            reader.start()
            code = process.wait(self.remaining())
            reader.join(self.remaining())
            if reader.is_alive():
                raise Unavailable("timeout")
            if len(data) > MAX_OUTPUT:
                if strict:
                    raise Unavailable()
                return bytes(data[:MAX_OUTPUT]), True
            if code and not (owner and code == 1):
                raise Unavailable("unsafe_repo" if strict else "failed")
            return bytes(data), False
        except subprocess.TimeoutExpired:
            raise Unavailable("timeout") from None
        finally:
            if job:
                job.close()
            if process:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                if reader:
                    reader.join(.1)
                process.stdout.close()

    def relative(self, raw):
        value = raw.decode()
        if len(value) > 4096 or "\\" in value or ":" in value or value.startswith("/") or ".." in value.split("/"):
            raise Unavailable()
        path = self.root / value
        if not path.is_relative_to(self.folder):
            raise Unavailable()
        checked(path)
        return path.relative_to(self.folder).as_posix()

    def status(self, baseline=False):
        raw, cut = self.run("status", "--porcelain=v2", "-z", "--untracked-files=all",
                            "--ignore-submodules=all", "--renames", "--", self.prefix)
        self.signature.update(raw)
        records = fields(raw)
        rows = []
        info = dict(branch=visible(self.branch), detached=self.branch is None,
                    ahead=None, behind=None, truncated=cut)
        if self.upstream and not baseline:
            try:
                result, _ = self.run("rev-list", "--left-right", "--count",
                                     self.commit + "..." + self.upstream, strict=True)
                info["ahead"], info["behind"] = map(int, result.split())
            except (ValueError, Unavailable):
                self.remaining()
        for index, line in enumerate(records):
            if index >= MAX_FILES:
                info["truncated"] = True
                break
            old = None
            if line.startswith(b"? "):
                value, change = line[2:], "add"
            elif line[:1] in (b"1", b"2", b"u"):
                parts = line.split(b" ", {49: 8, 50: 9, 117: 10}[line[0]])
                value = parts[-1]
                xy = parts[1]
                if line.startswith(b"2"):
                    old = next(records, None)
                    if old is None:
                        info["truncated"] = True
                        break
                    change = "rename"
                else:
                    change = "delete" if b"D" in xy else "add" if b"A" in xy else "update"
            else:
                info["truncated"] = True
                continue
            try:
                path = self.relative(value)
                previous = self.relative(old) if old else None
            except (Unavailable, OSError, UnicodeError):
                info["truncated"] = True
                continue
            hidden = secret(str(self.folder / path)) or bool(previous and secret(str(self.folder / previous)))
            rows.append(dict(path=path, old_path=previous, change=change,
                             untracked=line.startswith(b"? "), secret=hidden))
        return info, rows

    def diff(self, paths=None):
        specs = [(self.folder / p).relative_to(self.root).as_posix() for p in paths] if paths else [self.prefix]
        return self.run("diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--no-color",
                        "--default-prefix", "--find-renames", "--patch" if paths else "--numstat",
                        "-z", self.base, "--", *specs)

    def counts(self):
        raw, cut = self.diff()
        self.signature.update(raw)
        records = fields(raw)
        counts = {}
        for index, line in enumerate(records):
            if index >= MAX_FILES:
                cut = True
                break
            if line.startswith(b"Unmerged path "):
                continue
            plus, minus, name = line.split(b"\t", 2)
            old = None
            if not name:
                old, name = next(records, None), next(records, None)
                if not name:
                    cut = True
                    break
            try:
                path = self.relative(name)
                previous = self.relative(old) if old else None
            except (Unavailable, OSError, UnicodeError):
                cut = True
                continue
            counts[path] = (None, None, True, previous) if plus == b"-" else (int(plus), int(minus), False, previous)
        return counts, cut


def open_regular(path):
    checked(path)
    if os.name == "nt":
        import msvcrt
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = wintypes.HANDLE
        # OPEN_EXISTING | FILE_FLAG_OPEN_REPARSE_POINT
        handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x00200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise Unavailable()
        try:
            buf = ctypes.create_unicode_buffer(32768)
            n = kernel.GetFinalPathNameByHandleW(wintypes.HANDLE(handle), buf, len(buf), 0)
            if not 0 < n < len(buf) or Path(buf.value.removeprefix("\\\\?\\")) != path:
                raise Unavailable()
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            kernel.CloseHandle(wintypes.HANDLE(handle))
            raise
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    source = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, path.lstat())
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise Unavailable()
        return source
    except BaseException:
        source.close()
        raise


def untracked(path):
    with open_regular(path) as source:
        data = source.read(MAX_FILE + 1)
    cut = len(data) > MAX_FILE
    if b"\0" in data:
        return "", True, cut, None
    lines = data[:MAX_FILE].decode(errors="replace").split("\n")
    if not lines[-1]:
        lines.pop()
    text = ""
    if lines:
        text = f"@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + line + "\n" for line in lines)
        if not cut and not data.endswith(b"\n"):
            text += "\\ No newline at end of file\n"
    return text, False, cut, None if cut else len(lines)


def patch_block(git, row, block):
    header, _, body = block.partition("\n")
    old = (git.folder / (row["old_path"] or row["path"])).relative_to(git.root).as_posix()
    new = (git.folder / row["path"]).relative_to(git.root).as_posix()
    if len(header) > 32768 or names(header) != (old, new):
        raise ValueError
    if any(secret(p) for p in (old, new, str(git.root / old), str(git.root / new))):
        raise ValueError
    # Validate every secondary name too. Never interpret +/- hunk content
    # as a header. /dev/null denotes the missing side of an add/delete.
    start = 0
    while start < len(body):
        end = body.find("\n", start)
        line = body[start:end if end >= 0 else None]
        if line.startswith("@@ "):
            return body[start:], False
        if line.startswith(("Binary files ", "GIT binary patch")):
            return "", True
        for prefix, expected in (("rename from ", old), ("rename to ", new),
                                 ("--- ", "a/" + old), ("+++ ", "b/" + new)):
            if line.startswith(prefix):
                name = unquote(line[len(prefix):].removesuffix("\t"))
                if name != expected and not (prefix in ("--- ", "+++ ") and name == "/dev/null"):
                    raise ValueError
        if end < 0:
            break
        start = end + 1
    return "", False


def signature(git, row):
    # Include worktree bytes even for same-size edits with restored timestamps.
    # Status carries the index object IDs, base and both sides of a rename.
    digest = git.signature.copy()
    digest.update(repr(row).encode())
    if row["secret"]:
        return digest.digest()
    path = checked(git.folder / row["path"])
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        if row["change"] != "delete":
            raise Unavailable()
        return digest.digest()
    if stat.S_ISDIR(info.st_mode) and row["change"] == "delete":
        return digest.digest()
    with open_regular(path) as source:
        digest.update(str((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)).encode())
        while chunk := source.read(256 * 1024):
            git.remaining()
            digest.update(chunk)
    return digest.digest()


def preview(git, row, key, fingerprint):
    display = Display()
    path = row["path"]
    if row["secret"]:
        raise Unavailable("secret")
    if fingerprint is None:
        raise Unavailable()
    if row["untracked"]:
        text, binary, cut, _ = untracked(git.folder / path)
    else:
        paths = [path] + ([row["old_path"]] if row["old_path"] else [])
        raw, cut = git.diff(paths)
        stream = blocks(raw.decode(errors="replace"))
        cut |= bool(next(stream))
        binary = False
        hunks = []
        for block in stream:
            try:
                hunk, is_binary = patch_block(git, row, block)
            except (ValueError, IndexError):
                cut = True
                continue
            binary |= is_binary
            hunks.append(hunk)
        text = "".join(hunks)
    if signature(git, row) != fingerprint:
        raise Unavailable("unknown")
    text, clipped = displayed(text, MAX_FILE, display)
    return dict(id=key, path=display(path), diff=text, truncated=cut or clipped,
                binary=binary, has_escapes=display.has_escapes)


def snapshot(folder, salt, before=None, file_id=None, *, base, baseline=False, timeout=5):
    try:
        with closing(Git(folder, time.monotonic() + timeout, base)) as git:
            result = collect(git, salt, before, file_id, baseline)
            if not os.path.samestat(git.identity, checked(folder).stat()):
                raise Unavailable()
            git.remaining()
            return result
    except OSError:
        raise Unavailable("failed") from None


def collect(git, salt, before, file_id, baseline):
    folder = git.folder
    info, rows = git.status(baseline)
    if baseline:
        return None if info["truncated"] else {p for row in rows for p in (row["path"], row["old_path"]) if p}
    counts = {}
    if any(not row["untracked"] for row in rows):
        counts, cut = git.counts()
        info["truncated"] |= cut
    remaining = MAX_OUTPUT
    files = []
    for row in rows:
        git.remaining()
        path = row["path"]
        default = None if info["truncated"] else 0
        added, removed, binary, previous = counts.get(path, (default, default, False, None))
        if previous and not row["untracked"]:
            row.update(change="rename", old_path=previous, secret=row["secret"] or secret(previous))
        old = row["old_path"]
        try:
            fingerprint = signature(git, row)
        except (Unavailable, OSError):
            git.remaining()
            fingerprint = None
            info["truncated"] = True
        key = blake2s(fingerprint or repr(row).encode(), key=salt, digest_size=16).hexdigest()
        if file_id is not None:
            if key == file_id:
                return preview(git, row, key, fingerprint)
            continue
        row["id"] = key
        if row["secret"] or row["untracked"]:
            added = removed = None
        if row["untracked"] and not row["secret"]:
            if remaining > 0:
                try:
                    text, binary, cut, added = untracked(folder / path)
                except (Unavailable, OSError):
                    info["truncated"] = True
                    continue
                remaining -= MAX_FILE if binary else len(text.encode())
                removed = 0 if added is not None else None
                info["truncated"] |= cut
            else:
                info["truncated"] = True
        files.append(dict(row, path=visible(path), old_path=visible(old), added=added, removed=removed,
                          binary=binary, before_task=None if before is None else path in before or old in before))
    if file_id is not None:
        raise Unavailable("unknown")
    return dict(scope="project", available=True, reason=None, files=files, **info)


def unavailable(reason):
    return dict(scope="project", available=False, reason=reason, branch=None, detached=False,
                ahead=None, behind=None, files=[], truncated=False)
