"""Exercise the Mac notification lifecycle without starting Cocoa or requesting permissions."""
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from mac_agent.foreground import MainInbox, observe, observe_sleep


def application(identity, name):
    return SimpleNamespace(bundleIdentifier=lambda: identity, localizedName=lambda: name)


def test_sleep_and_wake_observers_use_workspace_center_and_remove_tokens(monkeypatch):
    center = Mock()
    center.addObserverForName_object_queue_usingBlock_.side_effect = ["sleep-token", "wake-token"]
    workspace = SimpleNamespace(notificationCenter=lambda: center)
    kit = SimpleNamespace(NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace),
                          NSWorkspaceWillSleepNotification="sleep", NSWorkspaceDidWakeNotification="wake")
    monkeypatch.setitem(sys.modules, "AppKit", kit)
    sleep, wake = Mock(), Mock()
    with observe_sleep(sleep, wake):
        sleep_call, wake_call = center.addObserverForName_object_queue_usingBlock_.call_args_list
        assert sleep_call.args[:3] == ("sleep", None, None)
        assert wake_call.args[:3] == ("wake", None, None)
        sleep_call.args[3](None)
        wake_call.args[3](None)
        sleep.assert_called_once_with()
        wake.assert_called_once_with()
    assert [call.args for call in center.removeObserver_.call_args_list] == [("sleep-token",), ("wake-token",)]


def test_activation_uses_main_queue_and_cancels_transient_changes(monkeypatch):
    queue, center, timers = Mock(), Mock(), []
    workspace = SimpleNamespace(notificationCenter=lambda: center,
                                frontmostApplication=lambda: application("com.example.One", "One"))
    appkit = SimpleNamespace(NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace),
                             NSWorkspaceApplicationKey="app", NSWorkspaceDidActivateApplicationNotification="activate")

    def schedule(delay, repeats, callback):
        assert delay == 0.25 and not repeats
        timer = Mock()
        timers.append((timer, callback))
        return timer

    foundation = SimpleNamespace(NSBundle=SimpleNamespace(mainBundle=lambda: application("org.vitals.desktop", "Vitals")),
                                 NSDate=Mock(), NSDefaultRunLoopMode="default", NSRunLoop=Mock(),
                                 NSOperationQueue=SimpleNamespace(mainQueue=lambda: queue),
                                 NSTimer=SimpleNamespace(scheduledTimerWithTimeInterval_repeats_block_=schedule))
    monkeypatch.setitem(sys.modules, "Foundation", foundation)
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    inbox, published = MainInbox(), []
    with observe(inbox, published.append) as receive:
        event, sender, delivery_queue, notify = center.addObserverForName_object_queue_usingBlock_.call_args.args
        assert (event, sender, delivery_queue) == ("activate", None, queue)
        notify(SimpleNamespace(userInfo=lambda: {"app": application("org.vitals.desktop", "Vitals")}))
        assert len(timers) == 1
        notify(SimpleNamespace(userInfo=lambda: {"app": application("com.example.Two", "Two")}))
        timers[0][0].invalidate.assert_called_once()
        timers[1][1](None)
        assert published == [{"app": "com.example.Two", "name": "Two"}]
        inbox.put_nowait(["command"])
        queue.addOperationWithBlock_.assert_called_once()
        assert receive(3) == ["command"]
    center.removeObserver_.assert_called_once()
    timers[-1][0].invalidate.assert_called_once()
    assert inbox.wake is None
    notify(SimpleNamespace(userInfo=lambda: {"app": application("com.example.Three", "Three")}))
    timers[-1][1](None)
    assert len(timers) == 2 and len(published) == 1
