"""Read Mac telemetry and execute the fixed set of Vitals commands."""

from functools import lru_cache
from datetime import datetime, timezone
import ctypes as C
from ipaddress import ip_address, ip_network
import json
import logging
import os
import plistlib
import re
import socket
import subprocess
from threading import Lock, Timer
from time import monotonic

import psutil

from .core_audio import AudioPropertyError, CoreAudio, OutputListener, VOLUME_SELECTORS, audio_properties
from .deck_url import validate_url
from .desktop_input import dispatch_input
from .native import apple, javascript, native
from .playback import MEDIA_ACTIONS, MEDIA_SCRIPT, Playback
from .scene_clock import SceneCommandRejected, script_budget

logger = logging.getLogger(__name__)
PMSET = "/usr/bin/pmset"
POWER_ACTIONS = {"display_lock": "displaysleepnow", "sleep": "sleepnow",
                 "lock": "displaysleepnow", "display_sleep": "displaysleepnow"}
TAILNETS = (ip_network("100.64.0.0/10"), ip_network("fd7a:115c:a1e0::/48"))
AUDIO_PATHS = ("/opt/homebrew/bin/SwitchAudioSource", "/usr/local/bin/SwitchAudioSource")


def parse_battery(output: str) -> dict | None:
    match = re.search(r"(\d{1,3})%;[ \t]*([^\r\n]+)", output)
    if not match:
        return None
    percent, detail = int(match[1]), match[2].lower()
    if percent > 100 or "present: false" in detail:
        return None
    if "discharging" in detail:
        state = "discharging"
    elif "not charging" in detail:
        state = "not_charging"
    elif "charging" in detail:
        state = "charging"
    elif "charged" in detail:
        state = "charged"
    else:
        state = "unknown"
    remaining = re.search(r"(\d+):([0-5]\d)\s+remaining", detail)
    return {"percent": percent, "charging": state == "charging", "state": state,
            "minutes_left": int(remaining[1]) * 60 + int(remaining[2]) if remaining else None}


def parse_volume(output: str) -> dict:
    percent = re.search(r"output volume:\s*(\d+)", output)
    muted = re.search(r"output muted:\s*(true|false)", output)
    return {"percent": int(percent[1]) if percent else None, "muted": muted[1] == "true" if muted else None}


def parse_input_volume(output: str) -> int | None:
    match = re.search(r"input volume:\s*(\d+)\b", output)
    if match:
        percent = int(match[1])
        if 0 <= percent <= 100:
            return percent
    return None


@lru_cache(maxsize=1)
def core_audio():
    return CoreAudio()


def audio_tool():
    return next((path for path in AUDIO_PATHS if os.path.isfile(path) and os.access(path, os.X_OK)), None)


def current_audio_device(tool, direction):
    item = json.loads(native(tool, "-c", "-t", direction, "-f", "json"))
    uid = item.get("uid") if isinstance(item, dict) else None
    return uid if isinstance(uid, str) and 0 < len(uid) <= 256 else None


def audio_devices(tool, direction):
    rows = native(tool, "-a", "-t", direction, "-f", "json").splitlines()
    devices = {}
    for row in rows:
        if not row.strip():
            continue
        item = json.loads(row)
        if not isinstance(item, dict):
            continue
        uid, name, number = item.get("uid"), item.get("name"), str(item.get("id", ""))
        if (isinstance(uid, str) and 0 < len(uid) <= 256 and isinstance(name, str)
                and name.strip() and number.isascii() and number.isdigit()):
            devices[uid] = (name.strip()[:200], number)
    return devices


def audio_device_snapshot(tool, direction, device):
    devices = (read_optional(f"audio {direction} devices", lambda: audio_devices(tool, direction)) or {}) if tool else {}
    selected = next((uid for uid, (_, number) in devices.items() if number == str(device)), None)
    return selected, [{"id": uid, "name": value[0]} for uid, value in list(devices.items())[:64]]


def read_input_mute():
    return read_optional("input mute", lambda: core_audio().input_mute())


def default_audio_devices():
    return read_optional("default audio devices", lambda: core_audio().default_devices())


class AudioInventory:
    """Keep expensive device listings until defaults change or the short TTL expires."""
    def __init__(self):
        self.key = self.rows = None
        self.expires = 0

    def devices(self, tool, defaults=None):
        if defaults is None and tool:
            defaults = default_audio_devices()
        defaults = defaults or (None, None)
        key = (tool, defaults)
        now = monotonic()
        if self.rows is None or key != self.key or now >= self.expires:
            self.rows = tuple(audio_device_snapshot(tool, direction, device)
                              for direction, device in zip(("output", "input"), defaults))
            self.expires = now + (30 if None not in defaults else 3)
            self.key = key
        return self.rows


def input_level(device=None):
    audio = core_audio()
    if device is None:
        device = audio.read(1, "dIn ", "glob", C.c_uint32())
    reading = next(audio_properties(audio, device, "inpt", VOLUME_SELECTORS, C.c_float), None)
    if reading is not None:
        levels = reading[1]
        return round(100 * sum(levels.values()) / len(levels))


def output_settings(device):
    audio = core_audio()
    level = next(audio_properties(audio, device, "outp", VOLUME_SELECTORS, C.c_float), None)
    mute = next(audio_properties(audio, device, "outp", ("mute",), C.c_uint32), None)
    return {"percent": round(100 * sum(level[1].values()) / len(level[1])) if level else None,
            "muted": all(mute[1].values()) if mute else None}


def volume(inventory=None, settings=None, defaults=None) -> dict | None:
    output_device, input_device = defaults or (None, None)
    raw_settings = None
    if settings is None:
        if output_device:
            settings = read_optional("output volume", lambda: output_settings(output_device))
        elif output_device is None and input_device is None:
            raw_settings = read_optional("volume settings", lambda: apple("get volume settings")) or ""
            settings = parse_volume(raw_settings)
        if settings is None:
            settings = {"percent": None, "muted": None}
    if input_device:
        input_percent = read_optional("input volume", lambda: input_level(input_device))
        input_muted = read_optional("input mute", lambda: core_audio().input_mute(device=input_device))
    elif input_device is None and output_device is None:
        input_percent = parse_input_volume(raw_settings) if raw_settings is not None else read_optional("input volume", input_level)
        input_muted = read_input_mute()
    else:
        input_percent = input_muted = None
    tool = audio_tool()
    (selected, devices), (input_selected, inputs) = (inventory or AudioInventory()).devices(tool, defaults)
    if not devices and None in settings.values() and not inputs and input_percent is None and input_muted is None:
        return None
    return {**settings, "device_id": selected, "devices": devices, "input_device_id": input_selected,
            "input_devices": inputs, "input_percent": input_percent, "input_muted": input_muted}


def set_audio_device(params, direction, *, check_fresh=None):
    uid = params.get("device_id")
    if params.keys() != {"device_id"} or not isinstance(uid, str) or not 0 < len(uid) <= 256:
        raise ValueError("音频设备切换需要有效的 device_id")
    tool = audio_tool()
    if tool is None:
        raise RuntimeError("未安装 SwitchAudioSource")
    label = "输入" if direction == "input" else "输出"
    device = audio_devices(tool, direction).get(uid)
    if device is None:
        raise ValueError(f"找不到该音频{label}设备")
    if check_fresh is not None:
        check_fresh()
    native(tool, "-t", direction, "-i", device[1])
    if current_audio_device(tool, direction) != uid:
        raise RuntimeError(f"系统未切换到所选音频{label}设备")


class Caffeinate:
    def __init__(self):
        self.process = None
        self.timer = None
        self.minutes = 0
        self.lock = Lock()

    def active(self):
        with self.lock:
            return self.process is not None and self.process.poll() is None

    def _stop(self, *, check_fresh=None):
        if self.process is not None and self.process.poll() is None:
            if check_fresh is not None:
                check_fresh()
            # Once termination starts, finish stopping this process even if the scene expires.
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = None
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.minutes = 0

    def _start(self, *flags):
        self.process = subprocess.Popen(
            ["/usr/bin/caffeinate", *flags],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def _set_deadline(self, minutes):
        if self.timer is not None:
            self.timer.cancel()
        self.minutes = minutes
        self.timer = None
        if minutes:
            def expire():
                with self.lock:
                    if self.timer is timer:
                        self._stop()

            timer = Timer(minutes * 60, expire)
            timer.daemon = True
            self.timer = timer
            timer.start()

    def set(self, action="toggle", minutes=0, *, check_fresh=None):
        if action not in ("toggle", "on", "off") or type(minutes) is not int or not 0 <= minutes <= 720:
            raise ValueError("Deck 动作参数无效")
        with self.lock:
            active = self.process is not None and self.process.poll() is None
            if active:
                if action == "on":
                    if minutes != self.minutes:
                        if check_fresh is not None:
                            check_fresh()
                        self._set_deadline(minutes)
                    return True
                self._stop(check_fresh=check_fresh)
                return False
            self.process = None
            self._set_deadline(0)
            if action == "off":
                return False
            if check_fresh is not None:
                check_fresh()
            self._start("-di", "-w", str(os.getpid()))
            self._set_deadline(minutes)
            return True

    def toggle(self):
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                self._stop()
            else:
                self._set_deadline(0)
                self._start("-dimsu", "-w", str(os.getpid()))

    def close(self):
        with self.lock:
            self._stop()


def open_url(url):
    subprocess.run(["open", validate_url(url)], check=True, timeout=10)


def set_clipboard(text):
    if not isinstance(text, str) or not 1 <= len(text) <= 20000:
        raise ValueError("剪贴板内容为空或过长")
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=10,
                   env={**os.environ, "LC_ALL": "en_US.UTF-8"})


def execute_command(action: str, params: dict, *, caffeinate=None, clipboard_push=None, quick=None,
                    keyboard_identity=("local", "hub"), check_fresh=None, preferred_player=""):
    if not isinstance(params, dict):
        raise ValueError("params 必须是对象")
    freshness = {"check_fresh": check_fresh} if check_fresh is not None else {}
    if action == "deck_keyboard":
        if not params.keys() <= {"preset", "shortcut", "text"}:
            raise ValueError("无效的 Deck 键盘指令")
        dispatch_input("macos", audit_hub=keyboard_identity[0], audit_device=keyboard_identity[1], **params, **freshness)
    elif action == "open_url":
        if params.keys() != {"url"}:
            raise ValueError("Deck 网址无效")
        open_url(params["url"])
    elif action == "clipboard_set":
        if params.keys() != {"text"}:
            raise ValueError("Deck 动作参数无效")
        set_clipboard(params["text"])
    elif action == "keep_awake" and caffeinate is not None:
        if not params.keys() <= {"action", "minutes"}:
            raise ValueError("Deck 动作参数无效")
        return {"caffeinate": caffeinate.set(**params, **freshness)}
    elif action == "volume_set":
        percent = params.get("percent")
        if params.keys() != {"percent"} or type(percent) is not int or not 0 <= percent <= 100:
            raise ValueError("volume_set 需要 0–100 的整数 percent")
        script = f"set volume output volume {percent}"
        if quick:
            return {"volume": quick.volume(percent=percent)}
        apple(script)
        return {"volume": parse_volume(apple("get volume settings"))}
    elif action == "volume_mute":
        muted = params.get("muted")
        if params.keys() != {"muted"} or type(muted) is not bool:
            raise ValueError("volume_mute 需要布尔值 muted")
        script = "set volume with output muted" if muted else "set volume without output muted"
        if quick:
            return {"volume": quick.volume(muted=muted)}
        apple(script)
        return {"volume": parse_volume(apple("get volume settings"))}
    elif action == "audio_device_set":
        set_audio_device(params, "output", **freshness)
        if quick:
            return {"volume": {**quick.volume(), "device_id": params["device_id"]}}
        return {"volume": {**parse_volume(apple("get volume settings")), "device_id": params["device_id"]}}
    elif action == "input_volume_set":
        percent = params.get("percent")
        if params.keys() != {"percent"} or type(percent) is not int or not 0 <= percent <= 100:
            raise ValueError("input_volume_set 需要 0–100 的整数 percent")
        apple(f"set volume input volume {percent}")
        current = parse_input_volume(apple("get volume settings"))
        if current is None:
            raise RuntimeError("当前输入设备不支持麦克风音量控制")
        return {"volume": {"input_percent": current}}
    elif action == "input_volume_mute":
        muted = params.get("muted")
        if params.keys() != {"muted"} or type(muted) is not bool:
            raise ValueError("input_volume_mute 需要布尔值 muted")
        return {"volume": {"input_muted": core_audio().input_mute(muted=muted)}}
    elif action == "input_audio_device_set":
        set_audio_device(params, "input", **freshness)
        percent = read_optional("input volume", lambda: parse_input_volume(apple("get volume settings")))
        return {"volume": {"input_device_id": params["device_id"], "input_percent": percent,
                           "input_muted": read_input_mute()}}
    elif params:
        raise ValueError(f"{action} 不接受参数")
    elif action in MEDIA_ACTIONS:
        if quick:
            quick.media(action, preferred=preferred_player, **freshness)
        else:
            result = javascript(MEDIA_SCRIPT, MEDIA_ACTIONS[action], "", preferred_player, *script_budget(check_fresh))
            if result.strip() == "expired":
                raise SceneCommandRejected("expired")
    elif action in POWER_ACTIONS:
        if check_fresh is not None:
            check_fresh()
        native(PMSET, POWER_ACTIONS[action])
    elif action == "shutdown":
        apple('tell application id "com.apple.systemevents" to shut down')
    elif action == "caffeinate_toggle" and caffeinate is not None:
        caffeinate.toggle()
        return {"caffeinate": caffeinate.active()}
    elif action == "clipboard_push" and clipboard_push is not None:
        clipboard_push()
    else:
        raise ValueError(f"不支持的指令 {action}")


def top_memory_processes() -> list[dict]:
    processes = []
    for process in psutil.process_iter(["pid", "name", "memory_info"], ad_value=None):
        try:
            info = process.info
            if info["pid"] and info["name"] and info["memory_info"] and info["memory_info"].rss:
                processes.append({"pid": info["pid"], "name": info["name"][:200], "rss_bytes": info["memory_info"].rss})
        except (OSError, psutil.Error):
            continue
    return sorted(processes, key=lambda entry: (-entry["rss_bytes"], entry["pid"]))[:5]


def read_optional(label, read):
    try:
        return read()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, plistlib.InvalidFileException) as exc:
        logger.debug("%s unavailable: %s", label, exc)
        return None


def external_disk(mountpoint):
    info = plistlib.loads(native("/usr/sbin/diskutil", "info", "-plist", mountpoint, timeout=2).encode())
    protocol = info.get("BusProtocol", "").casefold()
    return (info.get("Internal") is False and bool(protocol)
            and not any(kind in protocol for kind in ("disk image", "virtual")))


class Disks:
    def __init__(self):
        self.external = {}

    def read(self):
        disks = []
        candidates = {}
        now = monotonic()
        for part in psutil.disk_partitions():
            mount = part.mountpoint
            if mount != "/":
                if (not re.fullmatch(r"/Volumes/[^/]+", mount) or mount.casefold() == "/volumes/recovery"
                        or len(mount) > 200 or not re.fullmatch(r"/dev/disk\d+(?:s\d+)*", part.device)):
                    continue
                key = (part.device, mount)
                valid, expiry = self.external.get(key, (False, 0))
                if now >= expiry:
                    valid = read_optional("external disk", lambda: external_disk(mount))
                    expiry = now + 30
                candidates[key] = valid, expiry
                if not valid:
                    continue
            try:
                usage = psutil.disk_usage(mount)
            except (OSError, psutil.Error):
                continue
            disks.append({"name": "Macintosh HD" if mount == "/" else mount.removeprefix("/Volumes/"),
                          "mountpoint": mount, "free_bytes": usage.free, "total_bytes": usage.total})
        self.external = candidates
        return sorted(disks, key=lambda disk: (disk["mountpoint"] != "/", disk["mountpoint"]))[:48]


def battery_details():
    info = read_optional("battery registry", lambda: plistlib.loads(
        native("/usr/sbin/ioreg", "-r", "-n", "AppleSmartBattery", "-a").encode())) or []
    data = info[0] if info else {}
    profiler = read_optional("battery profiler", lambda: json.loads(
        native("/usr/sbin/system_profiler", "SPPowerDataType", "-json", timeout=4))) or {}
    health = next((item["sppower_battery_health_info"] for item in profiler.get("SPPowerDataType", [])
                   if "sppower_battery_health_info" in item), {})
    cycles = health.get("sppower_battery_cycle_count", data.get("CycleCount"))
    capacity = re.fullmatch(r"(\d{1,3})\s*%", str(health.get("sppower_battery_health_maximum_capacity", "")))
    if capacity:
        percent = min(100, int(capacity[1]))
    else:
        full, design = data.get("AppleRawMaxCapacity"), data.get("DesignCapacity")
        percent = round(min(100, 100 * full / design), 1) if full and design else None
    raw = data.get("Temperature")
    temperature = round(raw / 10 - 273.15, 1) if isinstance(raw, (float, int)) and 2300 <= raw <= 3700 else None
    return {"cycle_count": cycles if type(cycles) is int and cycles >= 0 else None,
            "health_percent": percent, "temperature_c": temperature}


def active_interfaces():
    stats = psutil.net_if_stats()
    interfaces = []
    for name, records in psutil.net_if_addrs().items():
        if name not in stats or not stats[name].isup:
            continue
        addresses = []
        for record in records:
            if record.family not in (socket.AF_INET, socket.AF_INET6):
                continue
            try:
                address = ip_address(record.address.split("%", 1)[0])
            except ValueError:
                continue
            if not (address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast):
                addresses.append(address)
        if addresses:
            tailscale = (name.startswith("utun") or "tailscale" in name.casefold()) and any(
                ip in network for ip in addresses for network in TAILNETS)
            interfaces.append({"name": name, "addresses": [str(ip) for ip in addresses[:16]], "tailscale": tailscale})
    return interfaces[:32]


class AgentPlayback(Playback):
    def _sample(self, start):
        # Both sample() and the retry timer enter here under the playback lock.
        try:
            return super()._sample(start)
        except Exception as exc:
            logger.warning("播放状态采集失败：%s", type(exc).__name__)
            return None


class Sampler:
    def __init__(self, *, allow_artwork_download=True):
        self.disks = Disks()
        self.playback = AgentPlayback(allow_download=allow_artwork_download)
        self.battery_health = {}
        self.battery_expires = 0
        self.previous_net = None
        self.cpu_cores = {"physical_cores": psutil.cpu_count(logical=False), "logical_cores": psutil.cpu_count()}
        self.audio_inventory = AudioInventory()
        self.audio_lock = Lock()
        self.output_listener = None
        self.cached_volume = None
        self.volume_checked_at = None
        self.volume_refresh_scopes = frozenset()
        self.volume_expires = 0
        self.details_at = float("-inf")
        self.details = {}
        self.cpu_name = read_optional("CPU name", lambda: native("/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string").strip())
        psutil.cpu_percent()

    def sample_idle(self):
        """Keep cheap counters live. The publisher retains the last detailed snapshot."""
        memory = psutil.virtual_memory()
        return {
            "cpu": {"name": self.cpu_name, **self.cpu_cores, "usage_percent": psutil.cpu_percent()},
            "memory": {"used_bytes": memory.total - memory.available, "available_bytes": memory.available,
                       "total_bytes": memory.total, "percent": memory.percent},
        }

    def sample_hardware(self, *, detail_interval=3):
        net = psutil.net_io_counters()
        now = monotonic()
        sent_rate = received_rate = None
        if net is not None and self.previous_net:
            previous, sampled_at = self.previous_net
            if now > sampled_at:
                sent_rate = round(max(0, net.bytes_sent - previous.bytes_sent) / (now - sampled_at), 1)
                received_rate = round(max(0, net.bytes_recv - previous.bytes_recv) / (now - sampled_at), 1)
        self.previous_net = (net, now) if net is not None else None
        if now - self.details_at >= detail_interval:
            battery = read_optional("battery", lambda: parse_battery(native(PMSET, "-g", "batt")))
            if battery is not None:
                if now >= self.battery_expires:
                    self.battery_health = battery_details()
                    self.battery_expires = now + 300
                battery.update(self.battery_health)
            self.details = {"battery": battery, "top_processes": top_memory_processes(), "interfaces": active_interfaces()}
            self.details_at = now
        return {
            **self.sample_idle(),
            "top_processes": self.details["top_processes"],
            "disks": self.disks.read(),
            "network": {"total_upload_bytes": net.bytes_sent if net else None,
                        "total_download_bytes": net.bytes_recv if net else None,
                        "upload_bytes_per_sec": sent_rate, "download_bytes_per_sec": received_rate,
                        "interfaces": self.details["interfaces"]},
            "battery": self.details["battery"],
        }

    def watch_audio(self, changed):
        with self.audio_lock:
            self.output_listener = OutputListener(core_audio(), changed)
            # Arm the default-device listener even if the initial device has fixed volume.
            self._read_volume()

    def stop_audio(self):
        with self.audio_lock:
            if self.output_listener:
                self.output_listener.close()
                self.output_listener = None

    def _read_volume(self):
        scopes = ("output", "input")
        for _ in range(2):
            before = default_audio_devices() or (None, None)
            settings = None
            if self.output_listener:
                settings = read_optional("output listener", self.output_listener.snapshot)
            sampled_output = self.output_listener.device if settings is not None else None
            snapshot = volume(self.audio_inventory, settings, before)
            after = default_audio_devices() or (None, None)
            changed_scopes = {scope for scope, previous, current in zip(scopes, before, after)
                              if previous is not None and current is not None and previous != current}
            if before[0] is not None and isinstance(sampled_output, int) and sampled_output != before[0]:
                changed_scopes.add("output")
            if not changed_scopes:
                break
        unverified_scopes = {scope for scope, previous, current in zip(scopes, before, after)
                             if previous is None or current is None}
        if before == after == (None, None) and audio_tool() is None:
            unverified_scopes.clear()
        # Clear controls for confirmed device changes or absent devices.
        for scope, prefix, device in zip(scopes, ("", "input_"), after):
            if device == 0 or scope in changed_scopes:
                if snapshot is None:
                    snapshot = {}
                snapshot.update(dict.fromkeys(prefix + field for field in ("device_id", "percent", "muted")))
        self.cached_volume = snapshot
        self.volume_checked_at = datetime.now(timezone.utc).isoformat() if snapshot is not None else None
        self.volume_refresh_scopes = frozenset(changed_scopes | unverified_scopes)
        self.volume_expires = monotonic() + (30 if settings is not None and not changed_scopes else 0)
        return snapshot, self.volume_refresh_scopes

    def sample_volume_update(self, *, force=False):
        """Capture volume and its native read time together under the audio lock."""
        with self.audio_lock:
            if not force and monotonic() < self.volume_expires:
                volume, scopes = self.cached_volume, self.volume_refresh_scopes
            else:
                volume, scopes = self._read_volume()
            return {"volume": volume, "volume_checked_at": self.volume_checked_at}, scopes

    def sample_volume(self, *, force=False):
        update, _ = self.sample_volume_update(force=force)
        return update["volume"]

    def invalidate_volume(self):
        with self.audio_lock:
            self.volume_expires = 0

    def sample(self, *, include_volume=True):
        snapshot = self.sample_hardware()
        if include_volume:
            update = read_optional("volume", self.sample_volume_update)
            snapshot.update(update[0] if update else {"volume": None, "volume_checked_at": None})
        # SnapshotPublisher merges the playback cache at post time.
        return snapshot
