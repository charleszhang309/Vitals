import logging
import os
import stat
import subprocess

import pytest

from backend import host_session as host


def test_external_and_managed_publish_the_active_secret(tmp_path, monkeypatch, caplog):
    data_dir = tmp_path / "hub"
    path = data_dir / "host.secret"
    monkeypatch.delenv("VITALS_HOST_SECRET", raising=False)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        first = host.startup_sessions("::", 3993, data_dir)
        original = path.read_text()
        assert first.authenticates(original)
        second = host.startup_sessions("::", 3993, data_dir)
        rotated = path.read_text()
        assert second.authenticates(rotated) and not second.authenticates(original)
        monkeypatch.setenv("VITALS_HOST_SECRET", "managed-fixture")
        managed = host.startup_sessions("::", 3993, data_dir)
        assert path.read_text() == "managed-fixture" and managed.authenticates(path.read_text())
    assert all(secret not in caplog.text for secret in (original, rotated, "managed-fixture"))
    assert list(data_dir.iterdir()) == [path]
    if os.name == "nt":
        # Inspect the final file after replacement, including inherited rules.
        script = """
        $acl = Get-Acl -LiteralPath $env:VITALS_TEST_SECRET_PATH
        $sidType = [System.Security.Principal.SecurityIdentifier]
        $rules = @($acl.GetAccessRules($true, $true, $sidType))
        $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
        if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner($sidType) -ne $user -or
            $rules.Count -ne 1 -or $rules[0].IdentityReference -ne $user -or
            $rules[0].AccessControlType -ne 'Allow') { exit 1 }
        """
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                       env={**os.environ, "VITALS_TEST_SECRET_PATH": str(path)}, check=True)
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_failed_atomic_replace_keeps_previous_secret(tmp_path, monkeypatch):
    path = tmp_path / "host.secret"
    host.publish_secret(tmp_path, "previous")

    def fail_replace(staged, dest):
        assert dest == path and path.read_text() == "previous"
        assert staged.read_text() == "replacement"
        raise PermissionError

    monkeypatch.setattr(host.os, "replace", fail_replace)
    with pytest.raises(PermissionError):
        host.publish_secret(tmp_path, "replacement")
    assert list(tmp_path.iterdir()) == [path] and path.read_text() == "previous"


def test_sixteen_sessions_reuse_and_fifo_eviction():
    sessions = host.HostSessions()
    cookies = [sessions.redeem(sessions.issue(), None) for _ in range(16)]
    assert sessions.redeem(sessions.issue(), cookies[0]) == cookies[0]
    assert all(sessions.valid(cookie) for cookie in cookies)
    latest = sessions.redeem(sessions.issue(), None)
    assert sessions.valid(latest) and not sessions.valid(cookies[0])
    assert all(sessions.valid(cookie) for cookie in cookies[1:])
