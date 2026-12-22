"""Contained Codex stdio transport. Never forward diagnostics or RPC errors."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock
import tomllib


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DISABLE = ("apps", "plugins", "computer_use", "hooks", "memories", "multi_agent", "browser_use", "in_app_browser")


class Failure(Exception):
    def __init__(self, code="protocol_error"):
        self.code = code
        super().__init__(code)


def environment():
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("_PYI_", "_MEIPASS", "PYINSTALLER_", "VITALS_", "RUST_LOG", "CODEX_LOG"))}
    bundle = getattr(sys, "_MEIPASS", None)
    paths = [Path(p.strip('"')) for p in os.get_exec_path(env) if p]
    env["PATH"] = os.pathsep.join(str(p) for p in paths if p.is_absolute()
                                  and not (bundle and p.is_relative_to(bundle)))
    return env


def binaries(env):
    paths = [Path(p) for p in os.get_exec_path(env) if p]
    if env.get("APPDATA"):
        paths.append(Path(env["APPDATA"]) / "npm")
    arch = "arm64" if env.get("PROCESSOR_ARCHITECTURE", "").lower() == "arm64" else "x64"
    target = ("aarch64" if arch == "arm64" else "x86_64") + "-pc-windows-msvc"
    for folder in paths:
        base = folder / "node_modules/@openai/codex"
        for package in (base / f"node_modules/@openai/codex-win32-{arch}",
                        base.parent / f"codex-win32-{arch}", base):
            yield package / "vendor" / target / "bin/codex.exe"
            yield package / "vendor" / target / "codex/codex.exe"
    for folder in paths:
        yield folder / "codex.exe"
    if os.name == "nt":
        import winreg
        key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as packages:
                for index in range(winreg.QueryInfoKey(packages)[0]):
                    name = winreg.EnumKey(packages, index)
                    if name.lower().startswith("openai.codex_"):
                        with winreg.OpenKey(packages, name) as package:
                            yield Path(winreg.QueryValueEx(package, "PackageRootFolder")[0]) / "app/resources/codex.exe"
        except OSError:
            pass
        store = Path(env.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        yield from store.glob("OpenAI.Codex_*/app/resources/codex.exe")


def probe(exe, *args):
    return subprocess.run([str(exe), *args], cwd=exe.parent, env=environment(), timeout=5, check=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=NO_WINDOW).stdout.decode("utf-8")


def locate():
    seen = set()
    for path in binaries(environment()):
        if path in seen:
            continue
        seen.add(path)
        try:
            exe = path.resolve(strict=True)
            if exe.name.lower() != "codex.exe" or not exe.is_file():
                continue
            with exe.open("rb") as stream:
                if stream.read(2) != b"MZ":
                    continue
        except (OSError, RuntimeError):
            continue
        try:
            version = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)", probe(exe, "--version").strip())
            if version and tuple(map(int, version.groups())) >= (0, 179, 0):
                return exe
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        raise Failure("codex_version")
    raise Failure("codex_missing")


def server_args(exe):
    # Validate the optional setting with the installed CLI before launching.
    optional = ["-c", "agents.enabled=false"]
    try:
        listing = probe(exe, *optional, "features", "list")
    except subprocess.CalledProcessError:
        optional = []
        listing = probe(exe, "features", "list")
    features = {line.split()[0] for line in listing.splitlines() if line.strip()}
    if not features:
        raise Failure("codex_version")
    args = [str(exe), "app-server", "--listen", "stdio://", *optional]
    for feature in DISABLE:
        if feature in features:
            args.extend(["--disable", feature])
    for value in ("notify=[]", 'history.persistence="none"', 'approval_policy="on-request"',
                  'sandbox_mode="read-only"', 'web_search="disabled"', "sandbox_workspace_write.network_access=false",
                  "sandbox_workspace_write.exclude_tmpdir_env_var=true", "sandbox_workspace_write.exclude_slash_tmp=true",
                  "sandbox_workspace_write.writable_roots=[]"):
        args.extend(["-c", value])
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        with (home / "config.toml").open("rb") as stream:
            names = tuple(tomllib.load(stream).get("mcp_servers", {}).keys())
    except FileNotFoundError:
        names = ()
    for name in names:
        key = name if re.fullmatch(r"[a-zA-Z0-9_-]+", name) else (
            json.dumps(name, ensure_ascii=False).replace("\x7f", "\\u007f"))
        args.extend(["-c", f"mcp_servers.{key}.enabled=false"])
    return args


class Job:
    """The child is suspended until contained. Its descendants cannot break away."""
    live = set()
    lock = Lock()

    @classmethod
    def contains(cls, process):
        with cls.lock:
            for job in cls.live:
                member = wintypes.BOOL()
                if not job.kernel.IsProcessInJob(process, job.handle, ctypes.byref(member)):
                    raise ctypes.WinError(ctypes.get_last_error())
                if member.value:
                    return True
        return False

    def __init__(self, *, git=False):
        class Basic(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD),
                        ("sizes", ctypes.c_size_t * 2), ("count", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2)]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.handle = wintypes.HANDLE(self.kernel.CreateJobObjectW(None, None))
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if git:
            # JOB_OBJECT_LIMIT_ACTIVE_PROCESS | JOB_OBJECT_LIMIT_JOB_MEMORY.
            # Git for Windows can launch a second executable through cmd/git.exe.
            limits.basic.flags |= 0x8 | 0x200
            limits.basic.count = 4
            limits.memory[1] = 512 * 1024 * 1024
        if not self.handle or not self.kernel.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise Failure("containment_failed")

    def attach(self, process):
        child = wintypes.HANDLE(int(process._handle))
        with self.lock:
            self.live.add(self)
        if (not self.kernel.AssignProcessToJobObject(self.handle, child)
                or ctypes.WinDLL("ntdll").NtResumeProcess(child)):
            raise Failure("containment_failed")

    def close(self):
        with self.lock:
            self.live.discard(self)
            if self.handle:
                self.kernel.CloseHandle(self.handle)
                self.handle = None


def child_pipe():
    # A nonblocking write either fits in the pipe or fails closed. Never queue
    # an approval in an executor after its final authorization check.
    if os.name != "nt":
        return os.pipe()
    import msvcrt
    from asyncio.windows_utils import pipe
    reader, writer = pipe(overlapped=(False, False), bufsize=512 * 1024)
    return (msvcrt.open_osfhandle(reader, os.O_RDONLY | os.O_BINARY),
            msvcrt.open_osfhandle(writer, os.O_WRONLY | os.O_BINARY))


def spawn(args, cwd):
    job = Job() if os.name == "nt" else None
    process = None
    try:
        reader, writer = child_pipe()
        with os.fdopen(reader, "rb") as source:
            sink = os.fdopen(writer, "wb", buffering=0)
            os.set_blocking(writer, False)
            process = subprocess.Popen(args, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       cwd=cwd, env=environment(), creationflags=NO_WINDOW | (4 if job else 0))
            process.stdin = sink
        if job:
            job.attach(process)
        return process, job
    except Exception:
        if job:
            job.close()
        if process:
            process.kill()
        raise


class Server:
    def __init__(self, event, lost):
        self.event, self.lost = event, lost
        self.closed = False
        self.process = self.job = None
        self.waiting = {}
        self.serial = 0
        self.write_lock = asyncio.Lock()

    async def start(self, exe):
        try:
            args = await asyncio.to_thread(server_args, exe)
            if self.closed:
                raise Failure()
            self.process, self.job = await asyncio.to_thread(spawn, args, exe.parent)
            if self.closed:
                self.kill()
                raise Failure()
            # Both operations may block for the lifetime of this task.
            self.io = ThreadPoolExecutor(max_workers=2, thread_name_prefix="codex-stdio")
            self.reader = asyncio.create_task(self.read())
            self.watcher = asyncio.create_task(self.watch())
            await self.call("initialize", {"clientInfo": {"name": "vitals", "version": "1"},
                                           "capabilities": {"experimentalApi": True}})
            await self.send({"method": "initialized"})
            await self.check_mcp()
        except Exception as error:
            self.close()
            raise Failure(error.code if isinstance(error, Failure) else "server_start") from None

    async def check_mcp(self, thread_id=None):
        params = {"threadId": thread_id} if thread_id else {}
        for _ in range(100):
            page = await self.call("mcpServerStatus/list", params)
            if not isinstance(page["data"], list) or any(
                    row["tools"] not in ({}, []) or row.get("toolsError") for row in page["data"]):
                raise Failure("mcp_tools")
            if page["nextCursor"] is None:
                return
            if not isinstance(page["nextCursor"], str) or not page["nextCursor"]:
                break
            params["cursor"] = page["nextCursor"]
        raise Failure("mcp_tools")

    def kill(self):
        if self.job:
            self.job.close()
        elif self.process:
            self.process.kill()

    def close(self, code="protocol_error"):
        if self.closed:
            return
        self.closed = True
        self.kill()
        for future, _ in self.waiting.values():
            if not future.done():
                future.set_exception(Failure(code))
        self.waiting.clear()
        self.lost(self, code)

    async def send(self, message, *, guard=None, committed=None):
        try:
            payload = json.dumps(message, ensure_ascii=False).encode() + b"\n"
            async with asyncio.timeout(5):
                async with self.write_lock:
                    if guard:
                        await guard()
                    if self.closed:
                        raise Failure()
                    if self.process.stdin.write(payload) != len(payload):
                        raise Failure()
                    if committed:
                        committed()
        except (OSError, TimeoutError, ValueError, Failure):
            self.close()
            raise Failure() from None

    async def call(self, method, params, *, bind=None, guard=None, committed=None):
        self.serial += 1
        key = self.serial
        future = asyncio.get_running_loop().create_future()
        self.waiting[key] = (future, bind)
        try:
            async with asyncio.timeout(30):
                await self.send({"method": method, "params": params, "id": key}, guard=guard, committed=committed)
                return await future
        except TimeoutError:
            self.close()
            raise Failure() from None
        finally:
            self.waiting.pop(key, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def watch(self):
        # A descendant can keep stdout open after the server has exited.
        await asyncio.get_running_loop().run_in_executor(self.io, self.process.wait)
        self.close("server_exit")

    def read_message(self):
        line = self.process.stdout.readline(4 * 1024 * 1024)
        if not line.endswith(b"\n"):
            # A turn diff is a replaceable notification. Drain a large JSON
            # string without relaxing the framing limit for requests or replies.
            match = re.search(rb'"diff"\s*:\s*"', line[:4096])
            if not match or len(line) < 4 * 1024 * 1024:
                raise EOFError
            start = match.end()
            prefix = line[:start]
            end = line.rfind(b"\\n", start)
            while end > start and line[end - 1] == 92:
                end = line.rfind(b"\\n", start, end)
            if end > start:
                prefix += line[start:end + 2]
            chunk = line[start:]
            while True:
                closing = re.search(rb'(?<!\\)(?:\\\\)*"', chunk)
                if closing:
                    tail = chunk[closing.end() - 1:]
                    if not tail.endswith(b"\n"):
                        tail += self.process.stdout.readline(4096)
                    if len(tail) > 4096 or not tail.endswith(b"\n"):
                        raise EOFError
                    message = json.loads(prefix + tail)
                    if message.get("method") != "turn/diff/updated" or "id" in message:
                        raise EOFError
                    message["params"]["_truncated"] = True
                    return message
                if chunk.endswith(b"\n"):
                    raise EOFError
                escaped = (len(chunk) - len(chunk.rstrip(b"\\"))) % 2
                chunk = self.process.stdout.readline(65536)
                if not chunk:
                    raise EOFError
                if escaped:
                    chunk = b"\\" + chunk
        return json.loads(line)

    async def read(self):
        try:
            while not self.closed:
                message = await asyncio.get_running_loop().run_in_executor(self.io, self.read_message)
                if self.closed:
                    break
                if "method" in message:
                    await self.event(self, message)
                    continue
                future, bind = self.waiting[message["id"]]
                if "error" in message:
                    future.set_exception(Failure("rpc_error"))
                else:
                    result = message["result"]
                    if not isinstance(result, dict):
                        raise Failure()
                    # Bind the turn before any following request can be dispatched.
                    if bind:
                        bind(result)
                    future.set_result(result)
                del bind, future
        except EOFError:
            self.close("server_exit")
        except Failure as error:
            self.close(error.code)
        except Exception:
            self.close()
        finally:
            self.close()
            self.io.shutdown(wait=False)
            await asyncio.to_thread(self.process.stdout.close)
            await asyncio.to_thread(self.process.stdin.close)
