"""Run the Vitals Mac agent in the logged-in user's session."""

from pathlib import Path
import sys

if __package__ in ("", None):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if __name__ == "__main__" and sys.argv[1:] == ["--claude-hook"]:
    from mac_agent.claude_hook import main as claude_hook_main

    raise SystemExit(claude_hook_main())

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
import os
import plistlib
from queue import Empty
import re
import signal
import socket
import subprocess
from threading import Event, Lock, Thread, Timer
from time import monotonic, time
from uuid import UUID, uuid4

import httpx
import psutil

from mac_agent.api import CONFIG_PATH, Config, DesktopAuth
from mac_agent import clipboard_transfer, keyboard_policy, screenshot, native_bridge, scene_control
from mac_agent.clipboard import notify, push
from mac_agent.macos import Caffeinate, Sampler, execute_command
from mac_agent.playback import MEDIA_ACTIONS
from mac_agent.native import osascript_per_minute
from mac_agent.quick_controls import PLAYERS, QuickControls, ScriptError
from mac_agent.reminders import sync_once
from mac_agent.scene_clock import SceneCommandRejected, scene_now
from mac_agent.screenshot import ScreenRecordingDenied, capture_mac
from mac_agent.state import load_state, save_state, single_instance, state_directory
from mac_agent.version import APP_VERSION
from mac_agent.foreground import MainInbox, observe, observe_controls, observe_sleep

HEARTBEAT_SECONDS = 3
REMINDERS_SECONDS = 30
STREAM_BACKOFF = (1, 2, 5)
STREAM_KEEPALIVE_SECONDS = 20
COMMAND_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SCENE_EPOCH = re.compile(r"[a-f0-9]{32}")
RECEIPT_TTL = 48 * 3600
REFRESH_ACTIONS = {"volume_set", "volume_mute", "audio_device_set", "input_volume_set", "input_volume_mute",
                   "input_audio_device_set", "media_play_pause", "media_next", "media_previous", "caffeinate_toggle",
                   "keep_awake"}
FAILURES = (httpx.HTTPError, OSError, RuntimeError, ValueError, TypeError, KeyError, psutil.Error,
            subprocess.SubprocessError)
logger = logging.getLogger(__name__)


class SceneInbox(MainInbox):
    """Share the advertised Hub clock and scene ordering across both transports."""

    def __init__(self):
        super().__init__()
        self.scene_lock = Lock()
        self.epoch = None
        self.generation = 0
        self.retired_epochs = set()
        self.latest_exchange = float("-inf")
        self.clock_samples = deque()
        self.hub_offset = None
        self.clock_reset_at = float("-inf")
        self.clock_generation = 0
        self.sleeping = False

    def invalidate_clock(self, *, sleeping=False):
        with self.scene_lock:
            self.sleeping = sleeping
            self.clock_reset_at = scene_now()
            self.clock_generation += 1
            self.clock_samples.clear()
            self.hub_offset = None

    def observe_response(self, headers, sent_at, received_at):
        hub_time = headers.get("X-Vitals-Hub-Time-Ms", "")
        self.observe_hub(headers.get("X-Vitals-Scene-Epoch"),
                         int(hub_time) if re.fullmatch(r"[0-9]{1,16}", hub_time) else None, sent_at, received_at)

    def observe_hub(self, epoch, hub_time_ms, sent_at, received_at):
        if not isinstance(epoch, str) or not SCENE_EPOCH.fullmatch(epoch):
            return
        with self.scene_lock:
            if self.sleeping or sent_at < self.clock_reset_at:
                return
            if epoch != self.epoch:
                if epoch in self.retired_epochs or sent_at < self.latest_exchange:
                    return
                if self.epoch is not None:
                    self.retired_epochs.add(self.epoch)
                self.epoch, self.generation = epoch, 0
                self.clock_samples.clear()
            self.latest_exchange = max(self.latest_exchange, sent_at)
            rtt = received_at - sent_at
            # Midpoint sampling bounds offset error to ±1 s for RTTs up to 2 s.
            # Use the lowest RTT from the last minute and add no deadline grace.
            if type(hub_time_ms) is int and hub_time_ms > 0 and 0 <= rtt <= 2:
                offset = hub_time_ms / 1000 - (sent_at + received_at) / 2
                self.clock_samples.append((rtt, received_at, offset))
            cutoff = max(received_at, self.latest_exchange) - 60
            self.clock_samples = deque(sample for sample in self.clock_samples if sample[1] > cutoff)
            best = min(self.clock_samples, key=lambda sample: (sample[0], -sample[1]), default=None)
            self.hub_offset = best[2] if best is not None else None

    def put_nowait(self, commands):
        stamped = []
        with self.scene_lock:
            for command in commands:
                if isinstance(command, dict) and "scene_generation" in command:
                    command = {**command, "_scene_received": None}
                    epoch, generation, deadline = (command.get(key) for key in (
                        "scene_epoch", "scene_generation", "scene_deadline_ms"))
                    identifier = command.get("id")
                    if self.hub_offset is not None and isinstance(epoch, str) and epoch != self.epoch:
                        command["_scene_received"] = "stale"
                    elif (self.hub_offset is not None and epoch == self.epoch
                            and type(generation) is int and generation > 0
                            and type(deadline) is int and 0 < deadline < 2**53
                            and isinstance(identifier, str) and COMMAND_ID.fullmatch(identifier)):
                        self.generation = max(self.generation, generation)
                        command["_scene_received"] = (epoch, generation, deadline, self.clock_generation)
                stamped.append(command)
        super().put_nowait(stamped)

    def check(self, command):
        stamp = command.get("_scene_received")
        with self.scene_lock:
            if stamp is None or self.hub_offset is None:
                raise SceneCommandRejected("expired")
            if stamp == "stale":
                raise SceneCommandRejected("stale")
            epoch, generation, deadline, clock_generation = stamp
            if clock_generation != self.clock_generation:
                raise SceneCommandRejected("expired")
            if epoch != self.epoch or generation < self.generation:
                raise SceneCommandRejected("stale")
            remaining = deadline / 1000 - self.hub_offset - scene_now()
            if remaining <= 0:
                raise SceneCommandRejected("expired")
            return remaining


def app_version() -> str:
    if getattr(sys, "frozen", False):
        # The packaged agent runs as Vitals.app/Contents/MacOS/vitals-hub.
        contents = Path(sys.executable).parent.parent
        try:
            with (contents / "Info.plist").open("rb") as stream:
                info = plistlib.load(stream)
            if isinstance(info, dict):
                version = info.get("CFBundleShortVersionString")
                if isinstance(version, str) and 0 < len(version) <= 32:
                    return version
        except (OSError, ValueError, plistlib.InvalidFileException):
            pass
    return APP_VERSION


class AudioRefresh:
    """Retry a skipped restore until its fresh volume reaches the Hub or attempts run out."""

    MAX_ATTEMPTS = 3

    def __init__(self, wake=None):
        self._lock = Lock()
        self._pending = None
        self._attempts = 0
        self._wake = wake

    def request(self):
        with self._lock:
            self._pending = object()
            self._attempts = 0
        if self._wake is not None:
            self._wake.set()

    def pending(self):
        with self._lock:
            return self._pending

    def finish_attempt(self, request, refreshed):
        with self._lock:
            if self._pending is not request:
                return
            if refreshed:
                self._pending = None
                return
            self._attempts += 1
            if self._attempts < self.MAX_ATTEMPTS:
                return
            self._pending = None
        logger.warning("Scene audio refresh failed after %d heartbeat attempts", self.MAX_ATTEMPTS)


class AiTaskPublication:
    """Coordinate heartbeat delivery without sharing its lock with the collector."""

    process_epoch = uuid4().hex

    def __init__(self, config, refresh_hint):
        self.device_id, self.device_name = config.device_id, config.device_name
        self.refresh_hint = refresh_hint
        self.lock = Lock()
        self.settings = None
        self.hook_policy = None
        self.collector = self.runner = None
        self.closed = False
        self.tasks = []
        self.hooks = None
        self.seq = 0
        self.acknowledged = None
        self.last_wake = float("-inf")
        self.prompt = False
        self.wake_timer = None

    @property
    def enabled(self):
        return self.runner is not None

    def _wake(self, now):
        self.last_wake = now
        self.prompt = True
        self.refresh_hint.set()

    def _cancel_wake(self):
        if self.wake_timer is not None:
            self.wake_timer.cancel()
            self.wake_timer = None

    def _changed(self):
        self.seq += 1
        if self.refresh_hint is None:
            return
        now = monotonic()
        deadline = self.last_wake + 2
        if now >= deadline:
            self._cancel_wake()
            self._wake(now)
        elif self.wake_timer is None:
            def deferred_wake():
                with self.lock:
                    if self.wake_timer is timer:
                        self.wake_timer = None
                        self._wake(monotonic())

            timer = self.wake_timer = Timer(deadline - now, deferred_wake)
            timer.daemon = True
            timer.start()

    def _collect(self, source, tasks):
        with self.lock:
            if self.collector is not source or self.settings is None:
                return
            tasks = [task for task in tasks if self.settings[0 if task["tool"] == "codex" else 1]]
            if tasks != self.tasks:
                self.tasks = tasks
                self._changed()

    def apply(self, value):
        # Calls from the heartbeat publisher are serialized. The collector only
        # takes this object's lock, which is released before stopping its thread.
        if self.closed:
            return
        if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
            if self.enabled:
                self.stop()
            return

        from mac_agent.claude_hooks import HookReconciler

        if self.hook_policy is None:
            self.hook_policy = HookReconciler()
        enabled = value["enabled"]
        hooks = self.hook_policy.reconcile(enabled and value.get("claude_hooks") is True, monotonic())
        if not enabled:
            if self.enabled:
                self.stop()
            return

        from mac_agent.ai_tasks import AiTaskCollector, AiTaskRunner

        retention = value.get("retention_hours")
        retention = min(72, max(1, retention)) if type(retention) is int else 12
        settings = value.get("codex", True) is True, value.get("claude_code", True) is True, retention
        initial = not self.enabled
        options_changed = settings != self.settings
        with self.lock:
            old_tasks = self.tasks
            self.settings = settings
            self.tasks = [task for task in old_tasks if settings[0 if task["tool"] == "codex" else 1]]
            if initial or old_tasks != self.tasks or self.hooks != hooks:
                self.hooks = hooks
                self._changed()
        options = dict(zip(("codex", "claude_code", "retention_hours"), settings))
        if initial:
            collector = AiTaskCollector(device_id=self.device_id, device_name=self.device_name, **options)
            self.collector = collector
            self.runner = AiTaskRunner(collector, lambda tasks: self._collect(collector, tasks))
            self.runner.start()
        elif options_changed:
            self.collector.configure(**options)

    def payload(self):
        if not self.enabled:
            return None
        with self.lock:
            self.prompt = False
            if self.seq != self.acknowledged:
                self._cancel_wake()
                return {"tasks": self.tasks, "hooks": self.hooks, "seq": self.seq, "epoch": self.process_epoch}
        return None

    def delivered(self, ack):
        if not self.enabled:
            return
        with self.lock:
            self.acknowledged = ack if type(ack) is int else None

    def stop(self):
        with self.lock:
            runner, collector = self.runner, self.collector
            self.collector = self.runner = None
            self._cancel_wake()
            self.tasks = []
            self.hooks = self.settings = None
            self.prompt = False
        if runner is not None:
            try:
                runner.stop()
            finally:
                collector.close()


class SnapshotPublisher:
    def __init__(self, client, config, caffeinate, inbox, playback=None, media_worker=None, refresh_hint=None):
        self.client = client
        self.path = f"/api/agents/{config.device_id}"
        self.device_name = config.device_name
        self.agent_version = app_version()
        self.caffeinate = caffeinate
        self.inbox = inbox
        self.snapshot = {}
        self.reminders = None
        self.playback = playback
        self.media_worker = media_worker
        self.pending_artwork = None
        self.lock = Lock()
        self.generation = 0
        self.changed = {}
        self.native = native_bridge.NativeSnapshot()
        self.live = True
        self.interval = HEARTBEAT_SECONDS
        self.ai_tasks = AiTaskPublication(config, refresh_hint)

    def close_ai_tasks(self):
        with self.lock:
            self.ai_tasks.closed = True
            self.ai_tasks.stop()

    def revision(self):
        with self.lock:
            return self.generation

    def defer_idle_volume(self, invalidate_volume):
        with self.lock:
            if self.live:
                return False
            invalidate_volume()
            self.snapshot.pop("volume", None)
            self.snapshot.pop("volume_checked_at", None)
            self.generation += 1
            self.changed["volume"] = self.generation
            self.changed["volume_checked_at"] = self.generation
            return True

    def _post(self):
        if self.playback is not None:
            self.snapshot["media"] = self.playback.current()
        native = self.native.latest()
        payload = {
            **native,
            "name": self.device_name, "os": "macos",
            "timestamp": datetime.now(timezone.utc).isoformat(), **self.snapshot,
            "agent_version": self.agent_version,
            "reminders": self.reminders,
            "permissions": {**keyboard_policy.status(), "screen_recording": screenshot.screen_recording_allowed()},
            "capabilities": ["screenshot", "deck_keyboard", "open_url", "keep_awake", "clipboard_set", "clipboard",
                             "scene_control_v2", "scene_commands_v1", *native["capabilities"]],
        }
        ai_tasks = self.ai_tasks.payload()
        if ai_tasks is not None:
            payload["ai_tasks"] = ai_tasks
        sent_at = scene_now()
        try:
            response = self.client.post(self.path + "/heartbeat", headers={"X-Vitals-Adaptive": "1"}, json=payload)
            received_at = scene_now()
            response.raise_for_status()
            reply = response.json()
            commands = reply["commands"]
            if not isinstance(commands, list):
                raise ValueError("Heartbeat commands must be an array")
        except Exception:
            self.ai_tasks.delivered(None)
            raise
        self.ai_tasks.delivered(reply.get("ai_tasks_ack"))
        self.ai_tasks.apply(reply.get("ai_tasks_config"))
        self.live = response.headers.get("X-Vitals-Sample-Detail") != "idle"
        self.interval = 25 if not self.live and response.headers.get("X-Vitals-Sample-Interval") == "25" else HEARTBEAT_SECONDS
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("Heartbeat live=%s interval=%ds osascript_per_minute=%d",
                         self.live, self.interval, osascript_per_minute())
        if isinstance(self.inbox, SceneInbox):
            self.inbox.observe_response(response.headers, sent_at, received_at)
        if commands:
            self.inbox.put_nowait(commands)
        return reply.get("artwork_needed") is True

    def hardware(self, snapshot, revision, artwork):
        # Samples are gathered outside this lock. Rebase any controls that were
        # already published while the full hardware sample was being collected.
        with self.lock:
            volume_published = "volume" in snapshot and self.changed.get("volume", 0) <= revision
            for field, generation in self.changed.items():
                if generation > revision and field in snapshot:
                    if field in self.snapshot:
                        snapshot[field] = self.snapshot[field]
                    else:
                        del snapshot[field]
            if self.caffeinate is not None:
                snapshot["caffeinate"] = self.caffeinate.active()
            self.snapshot.update(snapshot)
            needs_artwork = self._post()
            version = (self.snapshot.get("media") or {}).get("artwork_version")
        if needs_artwork and artwork is not None and version and self.media_worker is not None:
            if self.pending_artwork is None or self.pending_artwork.done():
                self.pending_artwork = self.media_worker.submit(self._upload_artwork, artwork, version)
        return volume_published

    def _upload_artwork(self, artwork, version):
        try:
            contents = artwork.bytes_for(version)
            if contents:
                response = self.client.post(self.path + "/artwork", params={"version": version},
                                            headers={"Content-Type": "image/jpeg"}, content=contents)
                if response.status_code != 409:
                    response.raise_for_status()
        except Exception as exc:
            logger.warning("封面上传失败：%s", type(exc).__name__)

    def control(self, updates, *, passive=False):
        with self.lock:
            if "volume" in updates:
                updates = {"volume_checked_at": self.snapshot.get("volume_checked_at"), **updates,
                           "volume": {**(self.snapshot.get("volume") or {}), **updates["volume"]}}
            if media := updates.get("media"):
                current = self.snapshot.get("media") or {}
                if media.get("track_id") == current.get("track_id"):
                    updates = {**updates, "media": {**media, "artwork_version": current.get("artwork_version")}}
            self.generation += 1
            self.changed.update(dict.fromkeys(updates, self.generation))
            self.snapshot.update(updates)
            if not passive or self.live:
                self._post()


def command_events(lines, refresh_hint=None):
    event = None
    data = []
    for line in lines:
        if not line:
            if event == "command" and data:
                try:
                    command = json.loads("\n".join(data))
                except json.JSONDecodeError:
                    logger.debug("忽略格式错误的 SSE 指令")
                else:
                    if isinstance(command, dict):
                        yield command
            event, data = None, []
        elif line == ": viewer" and refresh_hint is not None:
            refresh_hint.set()
        elif not line.startswith(":"):
            field, separator, value = line.partition(":")
            if separator and field == "event":
                event = value.removeprefix(" ")
            elif separator and field == "data":
                data.append(value.removeprefix(" "))


def listen_commands(config, stopped, inbox, refresh_hint=None):
    path = f"/api/agents/{config.device_id}/commands/stream"
    retry = 0
    with config.client(timeout=httpx.Timeout(5, read=26)) as client:
        while not stopped.is_set():
            connected_at = None
            try:
                sent_at = scene_now()
                with client.stream("GET", path, headers={"Accept": "text/event-stream"}) as response:
                    response.raise_for_status()
                    if not response.headers.get("content-type", "").startswith("text/event-stream"):
                        raise ValueError("指令流响应格式不正确")
                    connected_at = scene_now()
                    if isinstance(inbox, SceneInbox):
                        inbox.observe_response(response.headers, sent_at, connected_at)
                    logger.info("SSE 指令流已连接")
                    for command in command_events(response.iter_lines(), refresh_hint):
                        if stopped.is_set():
                            return
                        logger.debug("SSE 收到指令 %s", command.get("id"))
                        inbox.put_nowait([command])
                        retry = 0
            except (httpx.HTTPError, OSError, ValueError) as exc:
                # Older or restarting centers continue dispatching via heartbeat.
                logger.debug("指令流暂不可用（%s）", type(exc).__name__)
            if refresh_hint is not None:
                refresh_hint.set()
            if connected_at is not None and scene_now() - connected_at >= STREAM_KEEPALIVE_SECONDS:
                retry = 0
            stopped.wait(STREAM_BACKOFF[retry])
            retry = min(retry + 1, len(STREAM_BACKOFF) - 1)


def process_screenshot(client, device_id, command_id, payload):
    from PIL import Image

    try:
        if payload != {} or str(UUID(command_id)) != command_id:
            return
    except ValueError:
        return

    route = f"/api/agents/{device_id}/commands/{command_id}/screenshot"
    try:
        response = client.post(route + "/start")
        if response.status_code != 204:
            return
    except httpx.HTTPError:
        return

    try:
        media_type, contents = capture_mac()
        response = client.post(route, content=contents, headers={"Content-Type": media_type})
        if response.status_code not in (404, 410):
            response.raise_for_status()
        return
    except ScreenRecordingDenied:
        code = "permission"
    except (httpx.HTTPError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, Image.DecompressionBombError):
        code = "capture"
    try:
        client.post(route + "/error/" + code)
    except httpx.HTTPError:
        pass


class AppSyncWorker:
    def __init__(self, inventory, icons):
        self.inventory = inventory
        self.icons = icons
        self.lock = Lock()
        self.active = set()
        self.icon_job = None  # Replaced only by the catalog executor.

    def submit(self, client, config, command):
        command_id = command["id"]
        deadline = monotonic() + native_bridge.APP_SYNC_SECONDS
        with self.lock:
            if command_id in self.active:
                return
            self.active.add(command_id)
        try:
            self.inventory.submit(self.collect, client, config.device_id, command, deadline)
        except BaseException:
            with self.lock:
                self.active.discard(command_id)
            raise

    def finish(self, client, base, command_id, route, split, *, ok, report=True):
        try:
            if not ok and split:
                native_bridge.upload_inventory(client, route, "failed", None, monotonic() + 3)
        except Exception as error:
            logger.debug("App inventory failure notification failed: %s", type(error).__name__)
        finally:
            try:
                if report:
                    self.report(client, base, command_id, ok)
            finally:
                with self.lock:
                    self.active.discard(command_id)

    @staticmethod
    def report(client, base, command_id, ok):
        try:
            reply = client.post(f"{base}/commands/{command_id}/result", json={"ok": ok}, timeout=3)
            if reply.status_code not in (404, 409):
                reply.raise_for_status()
        except Exception as error:
            logger.debug("App inventory receipt failed: %s", type(error).__name__)

    def collect(self, client, device_id, command, deadline):
        command_id = command["id"]
        base = f"/api/agents/{device_id}"
        route = f"{base}/apps/{command_id}"
        split = command.get("apps_upload_version") == native_bridge.APPS_UPLOAD_VERSION
        delegated = ok = False
        try:
            if monotonic() >= deadline:
                return
            apps, icon = native_bridge.collect_apps(command.get("payload", {}))
            if split:
                ok = native_bridge.upload_inventory(client, route, "apps", {"apps": apps, "icons": {}}, deadline)
                if not ok:
                    return
            if self.icon_job is not None:
                previous_id, previous, cancelled = self.icon_job
                self.icon_job = None
                cancelled.set()
                if previous.cancel():
                    with self.lock:
                        self.active.discard(previous_id)
            if split and not apps:
                return
            cancelled = Event()
            job = self.icons.submit(self.upload_icons, client, base, command_id, route, split, apps, icon, deadline, cancelled)
            self.icon_job = command_id, job, cancelled
            delegated = True
            if split:
                self.report(client, base, command_id, True)
        except Exception as error:
            ok = False
            logger.debug("App catalog collection failed: %s", type(error).__name__)
        finally:
            if not delegated:
                self.finish(client, base, command_id, route, split, ok=ok)

    def upload_icons(self, client, base, command_id, route, split, apps, icon, deadline, cancelled):
        ok = False
        try:
            icons = native_bridge.collect_app_icons(icon, apps, min(monotonic() + 20, deadline - 4), cancelled=cancelled)
            if cancelled.is_set():
                return
            ok = native_bridge.upload_inventory(
                client, route, "icons" if split else "combined", {"apps": apps, "icons": icons}, deadline,
                cancelled=cancelled,
            )
        except Exception as error:
            logger.debug("App icon upload failed: %s", type(error).__name__)
        finally:
            superseded = cancelled.is_set()
            self.finish(client, base, command_id, route, split, ok=ok or superseded, report=not split and not superseded)


class ReceiptJournal:
    """One command worker owns the journal under the agent's single-instance lock."""

    def __init__(self, directory):
        self.path = directory / "command-receipts.json"
        self.receipts = load_state(self.path, {})
        self._index()

    def _index(self):
        self.pending = {key: value for key, value in self.receipts.items() if not value["reported"]}
        self.expires = min((value["time"] + RECEIPT_TTL for value in self.receipts.values()), default=float("inf"))

    def timeout(self):
        # Cocoa needs a finite run-loop deadline even when the journal is empty.
        return max(0, min(HEARTBEAT_SECONDS if self.pending else RECEIPT_TTL, self.expires - time()))

    def expire(self):
        now = time()
        if now >= self.expires:
            self.receipts = {key: value for key, value in self.receipts.items() if now - value["time"] < RECEIPT_TTL}
            self._index()
            self.save()

    def reserve(self, command_id, receipt):
        self.receipts[command_id] = self.pending[command_id] = receipt
        self.expires = min(self.expires, receipt["time"] + RECEIPT_TTL)
        self.save()

    def save(self):
        save_state(self.path, self.receipts)


def process_commands(client, config, commands, directory, caffeinate, quick, publisher, media_refresh,
                     invalidate_volume=None, scene_inbox=None, app_sync=None, audio_refresh=None,
                     sample_volume_update=None, journal=None):
    if journal is None:
        journal = ReceiptJournal(directory)
    journal.expire()

    def send_clipboard():
        push(client)
        notify("push")

    def report(command_id, receipt, readback=None):
        if field := receipt.get("pending_volume"):
            try:
                if readback is None:
                    if sample_volume_update is None:
                        return
                    readback, _ = sample_volume_update(force=True)
                if (readback.get("volume") or {}).get(field) is None:
                    return
                publisher.control(readback)
            except FAILURES as exc:
                logger.warning("即时心跳失败，将在定时心跳重试：%s", exc)
                return
            del receipt["pending_volume"]
        route = f"/api/agents/{config.device_id}/commands/{command_id}/result"
        result = receipt["result"]
        if result.get("code") == "unconfirmed" and receipt.get("scene_unconfirmed_receipt") is not True:
            # A receipt saved by an earlier agent may also lack the command's marker.
            result = {"ok": False, "message": "播放器未确认场景动作"}
        try:
            client.post(route, json=result).raise_for_status()
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
            if 400 <= status < 500 and status not in (401, 408, 429):
                logger.warning("指令 %s 回报被拒绝，已丢弃（HTTP %s）", command_id, status)
            else:
                logger.warning("指令 %s 回报失败，将重试：%s", command_id, exc)
                return
        # Preserve the command ID to prevent replay even if delivery was rejected.
        receipt["reported"] = True
        journal.save()
        del journal.pending[command_id]

    retried = list(journal.pending.items())
    for command in commands:
        if not isinstance(command, dict):
            continue
        command_id = command.get("id")
        if not isinstance(command_id, str) or not COMMAND_ID.fullmatch(command_id):
            logger.warning("忽略没有有效 ID 的指令")
            continue
        action = command.get("action")

        def check_fresh():
            if "scene_generation" in command or action == "scene_write":
                if scene_inbox is None:
                    raise ValueError("场景指令缺少接收记录")
                return scene_inbox.check(command)

        if command.get("action") == "screenshot":
            process_screenshot(client, config.device_id, command_id, command.get("payload", {}))
            continue
        if action == "apps_sync" and app_sync is not None:
            app_sync.submit(client, config, command)
            continue
        if action == "scene_read":
            # Read-only, so no replay journal or on-disk copy of the snapshot.
            try:
                check_fresh()
                value = scene_control.read(command["payload"]["field"])
                result = {"ok": True, "value": value}
            except SceneCommandRejected as exc:
                result = {"ok": False, "code": exc.code}
            except FAILURES:
                result = {"ok": False, "message": "无法读取场景状态"}
            try:
                client.post(f"/api/agents/{config.device_id}/commands/{command_id}/result", json=result).raise_for_status()
            except httpx.HTTPError:
                logger.warning("未能回报场景状态：%s", command_id)
            continue
        if command_id in journal.receipts:
            continue
        receipt = {"time": time(), "reported": False,
                   "result": {"ok": False, "message": "执行时进程中断，结果未知"}}
        journal.reserve(command_id, receipt)
        update = None
        try:
            if not isinstance(action, str):
                raise ValueError("action 必须是字符串")
            params = command.get("payload", {})
            started = monotonic()
            freshness = {"check_fresh": check_fresh} if "scene_generation" in command else {}
            if action in MEDIA_ACTIONS and publisher is not None:
                displayed = (publisher.snapshot.get("media") or {}).get("player")
                freshness["preferred_player"] = next((source for _, name, source in PLAYERS if name == displayed), "")
            try:
                check_fresh()
                if action == "clipboard_set" and "kind" in params:
                    try:
                        clipboard_transfer.receive(params, client, config.device_id, command_id)
                    except Exception:
                        raise RuntimeError("剪贴板写入失败") from None
                elif action == "scene_write":
                    update = scene_control.write(params, check_fresh=check_fresh)
                elif action in {"app_launch", "brightness_get", "brightness", "appearance", "dnd", "open_folder"}:
                    update = native_bridge.dispatch(action, params, client, config, command_id, **freshness)
                elif action == "deck_keyboard":
                    update = execute_command(action, params, keyboard_identity=(
                        keyboard_policy.hub_id(config.server_url), config.device_id), **freshness)
                else:
                    update = execute_command(action, params, caffeinate=caffeinate, clipboard_push=send_clipboard,
                                             quick=quick, **freshness)
            except ScriptError as exc:
                if exc.number != -1743 or action == "scene_write":
                    raise
                # A denied Apple event was never delivered. Keep support for
                # systems that granted Automation to osascript only.
                logger.debug("进程内 AppleScript 权限受限，使用 osascript")
                check_fresh()
                update = execute_command(action, params, caffeinate=caffeinate, clipboard_push=send_clipboard, **freshness)
            logger.debug("指令 %s %s 本机执行耗时 %.1f ms", command_id, action, 1000 * (monotonic() - started))
            receipt["result"] = {"ok": True, "message": "已完成"}
            if action == "scene_write":
                if update == scene_control.AUDIO_DEVICE_CHANGED:
                    receipt["result"]["message"] = scene_control.AUDIO_DEVICE_CHANGED
                    update = False
                elif update and update.pop("partial", False):
                    # The Hub needs the valid readback even when only some setters succeeded.
                    receipt["result"]["message"] = scene_control.PARTIAL_AUDIO_WRITE
                receipt["result"]["value"] = update
            elif action == "keep_awake":
                receipt["result"]["value"] = update["caffeinate"]
            elif action in {"brightness", "brightness_get"}:
                receipt["result"]["value"] = update
            elif action in {"appearance", "dnd"} and type(update["value"]) is bool:
                receipt["result"]["value"] = update["value"]
        except SceneCommandRejected as exc:
            receipt["result"] = {"ok": False, "code": exc.code}
            if exc.code == "unconfirmed" and command.get("scene_unconfirmed_receipt") is True:
                receipt["scene_unconfirmed_receipt"] = True
        except FAILURES as exc:
            receipt["result"] = {"ok": False, "message": "剪贴板写入失败" if action == "clipboard_set" else str(exc)[:500]}
        readback = None
        if action in {"volume_set", "input_volume_set", "volume_mute", "input_volume_mute"} and update:
            # Beta Hubs start the next relative step when they receive success.
            # Journal the setter once, then retry only its readback and receipt.
            receipt["pending_volume"] = ("input_" if action.startswith("input_") else "") + (
                "muted" if action.endswith("_mute") else "percent")
            readback, update = update, None
        journal.save()
        if readback and invalidate_volume is not None:
            invalidate_volume()
        if action == "scene_write" and receipt["result"].get("code") == "unconfirmed" and media_refresh is not None:
            media_refresh.set()
        skipped_audio = (action == "scene_write" and receipt["result"]["ok"] and update is False
                         and params["field"] in scene_control.AUDIO_FIELDS)
        if action == "scene_write" and receipt["result"]["ok"] and not skipped_audio:
            try:
                field = params["field"]
                if field == "media":
                    if update:
                        media_refresh.set()
                else:
                    if invalidate_volume is not None:
                        invalidate_volume()
                    current = scene_control.read(field)
                    if current is not None:
                        publisher.control({"volume": {field: scene_control.audio_level(field, current["value"])}})
            except FAILURES as exc:
                logger.warning("场景控制状态更新失败：%s", type(exc).__name__)
        report(command_id, receipt, readback)
        if skipped_audio and audio_refresh is not None:
            audio_refresh.request()
        if receipt["result"]["ok"] and action in REFRESH_ACTIONS:
            try:
                if update is not None:
                    if "volume" in update and invalidate_volume is not None:
                        invalidate_volume()
                    publisher.control(update)
                elif action in MEDIA_ACTIONS:
                    media_refresh.set()
            except FAILURES as exc:
                logger.warning("即时心跳失败，将在定时心跳重试：%s", exc)
    for command_id, receipt in retried:
        report(command_id, receipt)


def command_worker(client, config, directory, caffeinate, stopped, inbox, quick, publisher, media_refresh, receive=None,
                   invalidate_volume=None, audio_refresh=None, sample_volume_update=None):
    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="vitals-app-icons") as icons,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="vitals-app-catalog") as inventory):
        app_sync = AppSyncWorker(inventory, icons)
        journal = None
        while not stopped.is_set():
            try:
                timeout = journal.timeout() if journal is not None else HEARTBEAT_SECONDS
                commands = (receive or inbox.get)(timeout=timeout)
            except Empty:
                commands = []
            if stopped.is_set():
                break
            if not commands and journal is not None and not journal.pending and time() < journal.expires:
                continue
            try:
                if journal is None:
                    journal = ReceiptJournal(directory)
                process_commands(client, config, commands, directory, caffeinate, quick, publisher, media_refresh,
                                 invalidate_volume, scene_inbox=inbox if isinstance(inbox, SceneInbox) else None,
                                 app_sync=app_sync, audio_refresh=audio_refresh, sample_volume_update=sample_volume_update,
                                 journal=journal)
            except FAILURES as exc:
                # After an interrupted write, only the durable state is authoritative.
                journal = None
                logger.warning("处理指令失败：%s", exc)


def hardware_heartbeats(publisher, sampler, listener, stopped, refresh_hint, audio_refresh=None, media_refresh=None):
    while not stopped.is_set():
        started = monotonic()
        refresh_hint.clear()
        live = publisher.live
        refresh_request = audio_refresh.pending() if audio_refresh is not None else None
        refreshed = False
        try:
            revision = publisher.revision()
            if media_refresh is not None:
                media_refresh.heartbeat(live)
            snapshot = sampler.sample(include_volume=refresh_request is None) if live else sampler.sample_idle()
            if refresh_request is not None:
                # Fold all skipped writes into the ordinary heartbeat, including in idle mode.
                update, unstable_scopes = sampler.sample_volume_update(force=True)
                snapshot.update(update)
            volume_published = publisher.hardware(snapshot, revision, sampler.playback)
            if refresh_request is not None:
                refreshed = volume_published and not unstable_scopes
            if listener.ident is None and not stopped.is_set():
                listener.start()
            if not live and publisher.live:
                sampler.invalidate_volume()
                continue
        except Exception as exc:
            logger.warning("心跳失败：%s", type(exc).__name__)
            publisher.interval = HEARTBEAT_SECONDS
        finally:
            if refresh_request is not None:
                audio_refresh.finish_attempt(refresh_request, refreshed)
        next_sample = started + publisher.interval
        if publisher.interval > HEARTBEAT_SECONDS:
            refresh_hint.wait(max(0, next_sample - monotonic()))
        elif publisher.ai_tasks.enabled is True:
            while refresh_hint.wait(max(0, next_sample - monotonic())):
                refresh_hint.clear()
                if publisher.ai_tasks.prompt or stopped.is_set() or monotonic() >= next_sample:
                    break
        else:
            stopped.wait(max(0, next_sample - monotonic()))


def start_heartbeats(workers, publisher, sampler, listener, stopped, refresh_hint, audio_refresh, media_refresh):
    def run(restart=False):
        if restart and stopped.wait(HEARTBEAT_SECONDS):
            return
        hardware_heartbeats(publisher, sampler, listener, stopped, refresh_hint, audio_refresh, media_refresh)

    def completed(future):
        if stopped.is_set():
            return
        error = None if future.cancelled() else future.exception()
        logger.warning("心跳任务意外退出，将重启（%s）", type(error).__name__ if error else "exit")
        workers.submit(run, True).add_done_callback(completed)

    workers.submit(run).add_done_callback(completed)


class PlaybackNotifications:
    """Coalesce refresh requests on the agent's single playback executor."""

    def __init__(self, sender, publisher, playback, deferred):
        self.sender = sender
        self.publisher = publisher
        self.playback = playback
        self.deferred = deferred
        self.lock = Lock()
        self.pending = None
        self.requests = set()
        playback.submit_retry = self.submit_retry

    def submit_retry(self, retry):
        with self.lock:
            if self.sender is not None:
                self.sender.submit(retry)

    def close(self):
        with self.lock:
            self.sender = None
            if self.pending is not None:
                self.pending.cancel()

    def heartbeat(self, live):
        if self.deferred.is_set():
            self.deferred.clear()
            self._request("deferred")
        elif live and (not self.playback.observing or monotonic() >= self.playback.next_read):
            self._request("regular")

    def set(self):
        self._request("command")

    def changed(self):
        if not self.publisher.live:
            self.deferred.set()
            return
        self._request("notification")

    def _request(self, kind):
        with self.lock:
            if self.sender is None:
                return
            if kind == "regular" and self.pending is not None and not self.pending.done():
                return
            self.requests.add(kind)
            # Keep one trailing read for changes that arrive during the current read.
            if self.pending is None or self.pending.running() or self.pending.done():
                self.pending = self.sender.submit(self._refresh)

    def _refresh(self):
        with self.lock:
            requests, self.requests = self.requests, set()
        if not requests:
            return
        try:
            if "command" in requests:
                self.publisher.control({"media": self.playback.sample(force=True)})
            elif "notification" in requests and "deferred" not in requests:
                publish_notified_media(self.publisher, self.playback, self.deferred)
            else:
                self.playback.sample(force="deferred" in requests)
        except Exception as exc:
            logger.warning("播放状态即时心跳失败：%s", type(exc).__name__)


def publish_notified_media(publisher, playback, deferred):
    if not publisher.live:
        deferred.set()
        return
    try:
        publisher.control({"media": playback.sample(force=True)}, passive=True)
    except Exception as exc:
        logger.warning("播放状态即时心跳失败：%s", type(exc).__name__)


def publish_notified_volume(publisher, sampler):
    # Drop stale audio from outgoing heartbeats until the next live sample.
    if publisher.defer_idle_volume(sampler.invalidate_volume):
        return
    try:
        update, _ = sampler.sample_volume_update(force=True)
        if update["volume"] is not None:
            publisher.control(update)
    except Exception as exc:
        logger.warning("Audio notification refresh failed (%s)", type(exc).__name__)


def sync_reminders(config, directory, stopped, publisher):
    name = config.reminders_list and config.reminders_list.strip()[:200]
    status = {"list_name": name, "last_success_at": None, "last_error": None, "item_count": None}
    publisher.reminders = status.copy()
    with config.client() as client:
        while not stopped.is_set():
            try:
                status["item_count"] = sync_once(client, config, directory)
            except FAILURES as exc:
                status["last_error"] = ("hub" if isinstance(exc, httpx.HTTPError) else
                                        "apple" if isinstance(exc, (subprocess.SubprocessError, ScriptError)) else "sync")
                logger.warning("提醒事项失败：%s", type(exc).__name__)
            else:
                status.update(last_success_at=datetime.now(timezone.utc).isoformat(), last_error=None)
            publisher.reminders = status.copy()
            stopped.wait(REMINDERS_SECONDS)


def wake_on_stop(stopped, inbox, refresh_hint, media_refresh=None):
    # Shutdown can come from a signal, desktop EOF or credential revocation.
    stopped.wait()
    refresh_hint.set()
    if media_refresh is not None:
        media_refresh.set()
    inbox.put_nowait([])


def run_agent(config, directory, stopped):
    sampler = Sampler()
    refresh_hint = Event()
    inbox, audio_refresh = SceneInbox(), AudioRefresh(refresh_hint)
    listener = Thread(target=listen_commands, args=(config, stopped, inbox, refresh_hint), name="vitals-command-stream", daemon=True)
    # AppleScript must run on the main thread. Warm the scripting engine so
    # the first wall-clock delay is paid at startup instead of on a command.
    quick = QuickControls()
    try:
        quick.volume()
    except ScriptError as exc:
        logger.debug("AppleScript 预热失败：%s", exc)
    with (closing(Caffeinate()) as caffeinate, config.client(timeout=3) as client,
          ThreadPoolExecutor(max_workers=1) as media_worker, ThreadPoolExecutor(max_workers=4) as workers):
        publisher = SnapshotPublisher(client, config, caffeinate, inbox, sampler.playback, media_worker, refresh_hint)
        media_refresh = PlaybackNotifications(media_worker, publisher, sampler.playback, Event())
        try:
            workers.submit(wake_on_stop, stopped, inbox, refresh_hint)
            workers.submit(publisher.native.collect, stopped, lambda: publisher.live)
            start_heartbeats(workers, publisher, sampler, listener, stopped, refresh_hint, audio_refresh, media_refresh)
            workers.submit(sync_reminders, config, directory, stopped, publisher)
            with ThreadPoolExecutor(max_workers=1) as sender:
                pending = None

                def publish(value):
                    nonlocal pending
                    if pending is not None:
                        pending.cancel()
                    pending = sender.submit(publisher.control, {"foreground_app": value}, passive=True)

                def on_wake():
                    inbox.invalidate_clock()
                    refresh_hint.set()

                with (observe_sleep(lambda: inbox.invalidate_clock(sleeping=True), on_wake),
                      observe(inbox, publish) as receive):
                    controls = (observe_controls(sampler, media_refresh.changed,
                                                 lambda: sender.submit(publish_notified_volume, publisher, sampler))
                                if receive is not None else nullcontext())
                    with controls:
                        command_worker(client, config, directory, caffeinate, stopped, inbox, quick, publisher,
                                       media_refresh, receive, sampler.invalidate_volume, audio_refresh, sampler.sample_volume_update)
        finally:
            stopped.set()
            publisher.close_ai_tasks()
            media_refresh.close()


def desktop_config(source):
    line = source.readline(16_384)
    if not line.endswith(b"\n"):
        raise ValueError("无法读取 Vitals 桌面代理设置")
    data = json.loads(line)
    if not isinstance(data, dict):
        raise ValueError("配置必须是 JSON 对象")
    if not data.get("device_name"):
        data["device_name"] = socket.gethostname().strip().removesuffix(".local")[:200] or "Mac"
    return Config.from_data(data)


def watch_desktop(source, stopped):
    try:
        os.read(source.fileno(), 1)
    finally:
        stopped.set()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--sample", action="store_true", help="采集一次本机快照，不联网")
    modes.add_argument("--sync-reminders-once", action="store_true", help="同步提醒事项一次")
    modes.add_argument("--check-config", action="store_true", help="校验配置，不联网")
    modes.add_argument("--desktop-stdio", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--log-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    handlers = None
    if args.log_file:
        from logging.handlers import RotatingFileHandler
        handlers = [RotatingFileHandler(args.log_file, maxBytes=5 * 1024 * 1024, backupCount=1, encoding="utf-8")]
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    # HTTP client debug traces add no information needed for routine agent diagnostics.
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if sys.platform != "darwin":
        parser.exit(1, "Vitals Mac agent 需要 macOS\n")
    try:
        if args.sample:
            sampler = Sampler(allow_artwork_download=False)
            snapshot = {**sampler.sample(), "media": sampler.playback.sample()}
            print(json.dumps({"caffeinate": False, **snapshot}, ensure_ascii=False, indent=2))
            return 0
        config = desktop_config(sys.stdin.buffer) if args.desktop_stdio else Config.load(args.config)
        if args.check_config:
            return 0
        directory = state_directory(config)
        with single_instance(directory):
            if args.sync_reminders_once:
                with config.client() as client:
                    sync_once(client, config, directory)
            else:
                stopped = Event()
                for signal_type in (signal.SIGTERM, signal.SIGINT):
                    signal.signal(signal_type, lambda *_: stopped.set())
                revoked = Event()
                def pairing_stopped():
                    revoked.set()
                    stopped.set()
                if args.desktop_stdio:
                    rejected, stale = Event(), Event()

                    def request_enrollment():
                        rejected.set()
                        stopped.set()

                    def reload_saved_bearer():
                        stale.set()
                        stopped.set()

                    config = replace(config, auth=DesktopAuth(config.token, request_enrollment, pairing_stopped, reload_saved_bearer))
                    Thread(target=watch_desktop, args=(sys.stdin.buffer, stopped), daemon=True).start()
                else:
                    config.auth.on_revoked = pairing_stopped
                logger.info("Vitals Mac agent 已启动 (%s)", config.device_id)
                run_agent(config, directory, stopped)
                if revoked.is_set():
                    return 78 if args.desktop_stdio else 0
                if args.desktop_stdio and rejected.is_set():
                    return 77  # A scoped missing-enrollment response authorizes recovery.
                if args.desktop_stdio and stale.is_set():
                    return 79
    except FAILURES as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
