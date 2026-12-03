"""Use the agent's NSWorkspace observer on the Mac hub's main run loop."""

from concurrent.futures import Future
from contextlib import ExitStack
from datetime import datetime, timezone
import logging
import signal
from threading import Thread

from mac_agent.foreground import observe_activations


logger = logging.getLogger(__name__)


class MacForeground:
    def __init__(self, loop, publish, on_main_thread):
        self.loop = loop
        self.publish = publish
        self.on_main_thread = on_main_thread
        self.resources = ExitStack()
        self.closed = False

    def activated(self, value):
        def deliver():
            if not self.closed:
                self.publish({**value, "at": datetime.now(timezone.utc).isoformat()})

        self.loop.call_soon_threadsafe(deliver)

    def start(self):
        try:
            self.on_main_thread(lambda: self.resources.enter_context(observe_activations(self.activated)))
        except Exception as error:
            logger.info("macOS 前台应用通知暂不可用（%s）", type(error).__name__)

    def close(self):
        self.closed = True
        try:
            self.on_main_thread(self.resources.close)
        except Exception as error:
            logger.info("macOS 前台应用通知关闭失败（%s）", type(error).__name__)


def run_hub_server(server, listeners):
    try:
        from CoreFoundation import CFRunLoopGetMain, CFRunLoopRun, CFRunLoopStop
        from PyObjCTools import AppHelper, MachSignals
    except ImportError:
        server.run(sockets=listeners)
        return

    def on_main_thread(function):
        result = Future()

        def invoke():
            try:
                result.set_result(function())
            except Exception as error:
                result.set_exception(error)

        AppHelper.callAfter(invoke)
        return result.result()

    captured_signals = []

    def stop_server(signum):
        captured_signals.append(signum)
        server.handle_exit(signum, None)

    outcome = Future()
    run_loop = CFRunLoopGetMain()

    def serve():
        try:
            outcome.set_result(server.run(sockets=listeners))
        except BaseException as error:
            outcome.set_exception(error)
        finally:
            AppHelper.callAfter(CFRunLoopStop, run_loop)

    # AppKit receives workspace notifications on the main run loop. Uvicorn
    # keeps its own asyncio loop, with signals delivered through a Mach port.
    server.config.app.state.mac_foreground_dispatch = on_main_thread
    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {signum: signal.getsignal(signum) for signum in signals}
    worker = Thread(target=serve, name="vitals-hub")
    try:
        for signum in signals:
            MachSignals.signal(signum, stop_server)
        AppHelper.callAfter(worker.start)
        CFRunLoopRun()
        worker.join()
        outcome.result()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    for signum in reversed(captured_signals):
        signal.raise_signal(signum)
