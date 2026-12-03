"""Shared WASAPI endpoint cache. Native objects stay on one MTA worker."""

from collections import deque
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha256
import logging
from threading import Condition, Lock, Thread
from time import monotonic

from fastapi import HTTPException

try:
    from _ctypes import COMError
except ImportError:  # Importable by the non-Windows hub and mocked tests.
    class COMError(OSError):
        pass


ENDPOINT_ERRORS = (COMError, OSError)
ENDPOINT_TTL = 10
NOT_FOUND = -2147023728  # HRESULT_FROM_WIN32(ERROR_NOT_FOUND)
AUDIO_SHUTDOWN_TIMEOUT = 2
logger = logging.getLogger(__name__)


def device_key(native_id):
    return sha256(native_id.encode()).hexdigest()


@dataclass
class Endpoints:
    generation: int
    expires: float
    devices: dict
    unlisted_default: tuple | None = None
    session_retry_after: dict = field(default_factory=dict)


class AudioEndpoints:
    def __init__(self):
        from pycaw.constants import DEVICE_STATE, EDataFlow, ERole
        from pycaw.utils import AudioUtilities

        self.utilities = AudioUtilities
        self.render = EDataFlow.eRender.value
        self.capture = EDataFlow.eCapture.value
        self.default_role = ERole.eMultimedia.value
        self.switch_roles = [ERole.eConsole, ERole.eMultimedia]
        self.active = DEVICE_STATE.ACTIVE.value
        self.cache = {}
        self.lock = Lock()
        self.generation = 0
        self.notification = None
        self.open_enumerator()

    def open_enumerator(self):
        self.enumerator = self.utilities.GetDeviceEnumerator()
        try:
            from pycaw.callbacks import MMNotificationClient

            def changed(_client, *args):
                self.invalidate()

            class Notifications(MMNotificationClient):
                on_device_added = on_device_removed = on_device_state_changed = changed
                on_default_device_changed = on_property_value_changed = changed

            notification = Notifications()
            self.enumerator.RegisterEndpointNotificationCallback(notification)
            self.notification = notification
        except (ImportError, AttributeError, RuntimeError, *ENDPOINT_ERRORS) as error:
            logger.info("Audio endpoint notifications unavailable (%s), refreshing on demand", type(error).__name__)

    def invalidate(self):
        # COM can deliver notifications during a native call. Callbacks never
        # touch native objects or take a lock held across COM calls.
        with self.lock:
            self.generation += 1

    def endpoints(self, flow, *, refresh=False):
        if self.enumerator is None:
            self.open_enumerator()
        with self.lock:
            generation = self.generation
        snapshot = self.cache.get(flow)
        if refresh or snapshot is None or snapshot.generation != generation or monotonic() >= snapshot.expires:
            devices = {device_key(device.id): (device.FriendlyName, device)
                       for device in self.utilities.GetAllDevices(flow, self.active)}
            retry_after = {}
            if snapshot is not None and snapshot.generation == generation:
                retry_after = {key: deadline for key, deadline in snapshot.session_retry_after.items() if key in devices}
            snapshot = self.cache[flow] = Endpoints(
                generation, float("inf") if self.notification is not None else monotonic() + ENDPOINT_TTL,
                devices, session_retry_after=retry_after,
            )
        return snapshot

    def default_device(self, flow, snapshot, *, confirming=False):
        try:
            native = self.enumerator.GetDefaultAudioEndpoint(flow, self.default_role)
        except ENDPOINT_ERRORS as error:
            if isinstance(error, COMError) and getattr(error, "hresult", None) == NOT_FOUND:
                if confirming:
                    raise
                return None
            self.close_enumerator()
            raise
        if native is None:
            return None
        key = device_key(native.GetId())
        cached = snapshot.devices.get(key)
        if cached is not None:
            return cached[1]
        if snapshot.unlisted_default is None or snapshot.unlisted_default[0] != key:
            snapshot.unlisted_default = (key, self.utilities.CreateDevice(native))
        return snapshot.unlisted_default[1]

    def switch(self, native_id):
        self.utilities.SetDefaultDevice(native_id, self.switch_roles)
        self.invalidate()

    def close_enumerator(self):
        enumerator, notification = self.enumerator, self.notification
        self.notification = self.enumerator = None
        if notification is not None:
            with suppress(*ENDPOINT_ERRORS):
                enumerator.UnregisterEndpointNotificationCallback(notification)

    def close(self):
        self.cache.clear()
        self.close_enumerator()


@dataclass(frozen=True)
class AudioFailure:
    status: int | None
    detail: str


NATIVE_FAILURE = AudioFailure(None, "Windows audio native operation failed")
IMPORT_FAILURE = AudioFailure(None, "Windows audio dependencies are unavailable")
SHUTDOWN_FAILURE = AudioFailure(503, "Windows 默认音频设备不可用")


class AudioWorker:
    def __init__(self):
        # comtypes initializes its importing thread. Import it before starting
        # the worker so we can explicitly select and own the worker's apartment.
        from comtypes import COINIT_MULTITHREADED, CoInitializeEx, CoUninitialize

        self.initialize = CoInitializeEx
        self.uninitialize = CoUninitialize
        self.flags = COINIT_MULTITHREADED
        self.cache = None
        self.condition = Condition()
        self.pending = deque()
        self.active = None
        self.stopping = False
        self.thread = Thread(target=self.work, name="vitals-wasapi", daemon=True)
        self.thread.start()

    def submit(self, operation, args):
        future = Future()
        with self.condition:
            self.pending.append((future, operation, args))
            self.condition.notify()
        return future

    def work(self):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.stopping or self.pending)
                    if self.stopping:
                        return
                    future, operation, args = self.pending.popleft()
                    self.active = future
                result = self.run(operation, args)
                with self.condition:
                    if self.active is not None:
                        future.set_result(result)
                        self.active = None
        finally:
            self.close_cache()

    def run(self, operation, args):
        initialized = False
        try:
            if self.cache is None:
                self.initialize(self.flags)
                initialized = True
                self.cache = AudioEndpoints()
            return operation(self.cache, *args)
        except HTTPException as error:
            return AudioFailure(error.status_code, str(error.detail))
        except ImportError:
            return IMPORT_FAILURE
        except BaseException as error:
            logger.debug("Windows audio operation failed (%s)", type(error).__name__)
            return NATIVE_FAILURE
        finally:
            if initialized and self.cache is None:
                self.uninitialize()

    def close_cache(self):
        if self.cache is not None:
            try:
                self.cache.close()
            except Exception as error:
                logger.debug("Windows audio cleanup failed (%s)", type(error).__name__)
            finally:
                self.cache = None
                self.uninitialize()

    def stop(self):
        with self.condition:
            self.stopping = True
            while self.pending:
                future, _, _ = self.pending.popleft()
                future.set_result(SHUTDOWN_FAILURE)
            self.condition.notify()

    def wait_for_stop(self):
        self.thread.join(AUDIO_SHUTDOWN_TIMEOUT)
        with self.condition:
            if self.active is not None:
                # Release the request thread even if the native call never returns.
                self.active.set_result(SHUTDOWN_FAILURE)
                self.active = None


_worker = None
_worker_lock = Lock()
_stopping = False


@contextmanager
def audio_session():
    global _stopping
    with suppress(ImportError, *ENDPOINT_ERRORS):
        # Import on the hub thread before any request or capability worker.
        import comtypes  # noqa: F401
    with _worker_lock:
        _stopping = False
    try:
        yield
    finally:
        close_audio()


def run_audio(operation, *args):
    global _worker
    with _worker_lock:
        if _stopping:
            result = SHUTDOWN_FAILURE
            future = None
        else:
            if _worker is None:
                _worker = AudioWorker()
            future = _worker.submit(operation, args)
    if future is not None:
        result = future.result()
    if isinstance(result, AudioFailure):
        if result.status is not None:
            raise HTTPException(result.status, result.detail)
        if result is IMPORT_FAILURE:
            raise ImportError(result.detail)
        raise OSError(result.detail)
    return result


def stop_audio():
    global _worker, _stopping
    with _worker_lock:
        _stopping = True
        worker, _worker = _worker, None
        if worker is not None:
            worker.stop()
    return worker


def close_audio():
    worker = stop_audio()
    if worker is not None:
        worker.wait_for_stop()
