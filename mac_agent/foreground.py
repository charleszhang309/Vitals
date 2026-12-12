"""NSWorkspace notifications on the same main run loop that dispatches AppleScript."""
from contextlib import contextmanager
from functools import lru_cache
import logging
from queue import Empty, Queue

logger = logging.getLogger(__name__)
PLAYER_NOTIFICATIONS = ("com.apple.Music.playerInfo", "com.spotify.client.PlaybackStateChanged")


@lru_cache(maxsize=1)
def player_observer_class():
    import objc
    from Foundation import NSObject

    class VitalsPlayerObserver(NSObject):
        @objc.typedSelector(b"v@:@")
        def playbackChanged_(self, note):
            self.changed()

    return VitalsPlayerObserver


@contextmanager
def observe_controls(sampler, media_changed, audio_changed):
    """Use the foreground run loop. No HAL or Cocoa callback waits for HTTP."""
    from Foundation import NSOperationQueue, NSTimer

    timers = {}
    closed = False
    queue = NSOperationQueue.mainQueue()

    def debounce(field, deliver):
        if closed:
            return
        if field in timers:
            timers.pop(field).invalidate()

        def fire(_):
            timers.pop(field, None)
            deliver()

        timers[field] = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.15, False, fire)

    observer = center = termination = None
    try:
        try:
            from Foundation import NSDistributedNotificationCenter
            center = NSDistributedNotificationCenter.defaultCenter()
            observer = player_observer_class().alloc().init()
            observer.changed = lambda: debounce("media", media_changed)
            for name in PLAYER_NOTIFICATIONS:
                center.addObserver_selector_name_object_(observer, "playbackChanged:", name, None)
            sampler.playback.observing = True
        except Exception as exc:
            # PyObjC maps native registration exceptions to bridge-specific exception classes.
            if observer is not None:
                center.removeObserver_(observer)
                observer = None
            logger.debug("Playback notifications unavailable (%s)", type(exc).__name__)
        try:
            from AppKit import NSWorkspace, NSWorkspaceApplicationKey, NSWorkspaceDidTerminateApplicationNotification

            def terminated(note):
                app = note.userInfo().get(NSWorkspaceApplicationKey)
                if app is not None and app.bundleIdentifier() in ("com.apple.Music", "com.spotify.client"):
                    debounce("media", media_changed)

            workspace_center = NSWorkspace.sharedWorkspace().notificationCenter()
            termination = workspace_center.addObserverForName_object_queue_usingBlock_(
                NSWorkspaceDidTerminateApplicationNotification, None, queue, terminated)
        except Exception as exc:
            logger.debug("Player termination notifications unavailable (%s)", type(exc).__name__)
        try:
            sampler.watch_audio(lambda: queue.addOperationWithBlock_(lambda: debounce("volume", audio_changed)))
        except (OSError, AttributeError, RuntimeError, TypeError, ValueError) as exc:
            sampler.stop_audio()
            logger.debug("CoreAudio notifications unavailable (%s)", type(exc).__name__)
        yield
    finally:
        closed = True
        sampler.stop_audio()
        sampler.playback.observing = False
        if observer is not None:
            center.removeObserver_(observer)
        if termination is not None:
            workspace_center.removeObserver_(termination)
        for timer in timers.values():
            timer.invalidate()


class MainInbox(Queue):
    """Wake the Cocoa run loop when a network worker enqueues commands."""
    wake = None

    def put_nowait(self, item):
        super().put_nowait(item)
        wake = self.wake
        if wake:
            wake()


@contextmanager
def observe_sleep(on_sleep, on_wake):
    try:
        from AppKit import NSWorkspace, NSWorkspaceDidWakeNotification, NSWorkspaceWillSleepNotification
    except ImportError:
        yield
        return

    center = NSWorkspace.sharedWorkspace().notificationCenter()
    observers = []
    try:
        for name, callback in ((NSWorkspaceWillSleepNotification, on_sleep), (NSWorkspaceDidWakeNotification, on_wake)):
            # Deliver on the posting thread so invalidation does not wait behind a command.
            observers.append(center.addObserverForName_object_queue_usingBlock_(
                name, None, None, lambda _, callback=callback: callback()))
        yield
    finally:
        for observer in observers:
            center.removeObserver_(observer)


@contextmanager
def observe_activations(publish):
    try:
        from AppKit import NSWorkspace, NSWorkspaceApplicationKey, NSWorkspaceDidActivateApplicationNotification
        from Foundation import NSBundle, NSOperationQueue, NSTimer
    except ImportError:
        yield False
        return

    workspace = NSWorkspace.sharedWorkspace()
    center = workspace.notificationCenter()
    queue = NSOperationQueue.mainQueue()
    own = {NSBundle.mainBundle().bundleIdentifier(), "org.vitals.desktop"}
    last = None
    timer = None
    closed = False

    def activate(app):
        nonlocal timer
        if closed or app is None:
            return
        identity = app.bundleIdentifier()
        if not identity or identity in own or len(identity) > 128:
            return
        name = (app.localizedName() or identity)[:200]
        if timer:
            timer.invalidate()

        def deliver(_):
            nonlocal last
            if not closed:
                last = identity
                publish({"app": identity, "name": name})

        if identity != last:
            timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.25, False, deliver)

    observer = center.addObserverForName_object_queue_usingBlock_(
        NSWorkspaceDidActivateApplicationNotification, None, queue,
        lambda note: activate(note.userInfo().get(NSWorkspaceApplicationKey)))
    try:
        activate(workspace.frontmostApplication())
        yield True
    finally:
        closed = True
        center.removeObserver_(observer)
        if timer:
            timer.invalidate()


@contextmanager
def observe(inbox, publish):
    try:
        from Foundation import NSDate, NSDefaultRunLoopMode, NSOperationQueue, NSRunLoop
    except ImportError:
        yield None
        return

    run_loop = NSRunLoop.currentRunLoop()
    queue = NSOperationQueue.mainQueue()

    def receive(timeout):
        deadline = NSDate.dateWithTimeIntervalSinceNow_(timeout)
        while True:
            try:
                return inbox.get_nowait()
            except Empty:
                if deadline.timeIntervalSinceNow() <= 0:
                    raise
                run_loop.runMode_beforeDate_(NSDefaultRunLoopMode, deadline)

    with observe_activations(publish) as enabled:
        if not enabled:
            yield None
            return
        inbox.wake = lambda: queue.addOperationWithBlock_(lambda: None)
        try:
            yield receive
        finally:
            inbox.wake = None
