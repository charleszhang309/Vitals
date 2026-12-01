"""NSWorkspace notifications on the same main run loop that dispatches AppleScript."""
from contextlib import contextmanager
from queue import Empty, Queue


class MainInbox(Queue):
    """Wake the Cocoa run loop when a network worker enqueues commands."""
    wake = None

    def put_nowait(self, item):
        super().put_nowait(item)
        wake = self.wake
        if wake:
            wake()


@contextmanager
def observe(inbox, publish):
    try:
        from AppKit import NSWorkspace, NSWorkspaceApplicationKey, NSWorkspaceDidActivateApplicationNotification
        from Foundation import NSBundle, NSDate, NSDefaultRunLoopMode, NSOperationQueue, NSRunLoop, NSTimer
    except ImportError:
        yield None
        return

    workspace = NSWorkspace.sharedWorkspace()
    center = workspace.notificationCenter()
    queue = NSOperationQueue.mainQueue()
    run_loop = NSRunLoop.currentRunLoop()
    own = {NSBundle.mainBundle().bundleIdentifier(), "org.vitals.desktop"}
    last = None
    timer = None

    def activate(app):
        nonlocal timer
        if app is None:
            return
        identity = app.bundleIdentifier()
        if not identity or identity in own or len(identity) > 128:
            return
        name = (app.localizedName() or identity)[:200]
        if timer:
            timer.invalidate()

        def deliver(_):
            nonlocal last
            last = identity
            publish({"app": identity, "name": name})

        if identity != last:
            timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.25, False, deliver)

    observer = center.addObserverForName_object_queue_usingBlock_(
        NSWorkspaceDidActivateApplicationNotification, None, queue,
        lambda note: activate(note.userInfo().get(NSWorkspaceApplicationKey)))
    inbox.wake = lambda: queue.addOperationWithBlock_(lambda: None)

    def receive(timeout):
        deadline = NSDate.dateWithTimeIntervalSinceNow_(timeout)
        while True:
            try:
                return inbox.get_nowait()
            except Empty:
                if deadline.timeIntervalSinceNow() <= 0:
                    raise
                run_loop.runMode_beforeDate_(NSDefaultRunLoopMode, deadline)

    try:
        activate(workspace.frontmostApplication())
        yield receive
    finally:
        inbox.wake = None
        center.removeObserver_(observer)
        if timer:
            timer.invalidate()
