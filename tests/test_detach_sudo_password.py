"""``--detach`` when sudo needs a password (#62).

Started in a new session, sudo has no terminal to ask on, and with its
output discarded the connection failed without a word.
"""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from openconnect_saml import app, sessions
from openconnect_saml.app import run_openconnect

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="sudo/doas are POSIX only")


def _auth_and_host():
    auth_info = MagicMock()
    auth_info.session_token = "test-cookie"
    auth_info.server_cert_hash = "sha256:abc"
    host = MagicMock()
    host.vpn_url = "https://vpn.example.com"
    return auth_info, host


class FakeOpenconnect:
    """Stands in for ``sudo openconnect --background --pid-file F``."""

    def __init__(self, returncode, daemon_pid=None):
        self.returncode = returncode
        self.daemon_pid = daemon_pid or os.getpid()
        self.calls = []

    def __call__(self, command_line, **kwargs):
        self.calls.append((command_line, kwargs))
        proc = MagicMock()
        proc.pid = 111  # the short-lived foreground process, not the daemon

        def communicate(input, timeout):
            assert input == b"test-cookie"
            if self.returncode == 0:
                pid_file = command_line[command_line.index("--pid-file") + 1]
                Path(pid_file).write_text(f"{self.daemon_pid}\n")
            proc.returncode = self.returncode

        proc.communicate.side_effect = communicate
        return proc


@posix_only
class TestDetachWithPasswordPrompt:
    def _run(self, fake, **kwargs):
        auth_info, host = _auth_and_host()
        with (
            patch.object(app.shutil, "which", return_value="/usr/bin/sudo"),
            patch.object(app.subprocess, "Popen", side_effect=fake),
        ):
            rc = run_openconnect(auth_info, host, None, "4.7.00136", [], detach=True, **kwargs)
        return rc

    def test_password_needed_starts_attached_and_lets_openconnect_background_itself(self):
        fake = FakeOpenconnect(returncode=0)
        pids = []
        rc = self._run(fake, on_pid=pids.append)
        assert rc == 0
        command_line, kwargs = fake.calls[0]
        assert "openconnect" in command_line
        assert "--background" in command_line and "--syslog" in command_line
        # sudo can prompt on the controlling terminal during startup.
        assert "start_new_session" not in kwargs
        assert kwargs["stdin"] == subprocess.PIPE
        assert pids == [fake.daemon_pid]

    def test_failed_start_is_reported_and_nothing_is_recorded(self):
        fake = FakeOpenconnect(returncode=1)
        pids = []
        with patch.object(app, "handle_connect") as on_connect:
            rc = self._run(fake, on_pid=pids.append, on_connect="true")
        assert rc == 1
        assert pids == []
        on_connect.assert_not_called()

    def test_no_sudo_also_records_the_background_pid(self):
        fake = FakeOpenconnect(returncode=0)
        pids = []
        assert self._run(fake, no_sudo=True, on_pid=pids.append) == 0
        assert fake.calls[0][0][0] == "openconnect"
        assert pids == [fake.daemon_pid]


class TestDisconnectWithoutPermission:
    @pytest.fixture(autouse=True)
    def _state(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    def test_record_is_kept_when_the_process_cannot_be_signalled(self, monkeypatch):
        sessions.record(sessions.Session(profile="work", server="vpn.example.com", pid=4242))

        def deny(pid, sig):
            raise PermissionError("root's process")

        monkeypatch.setattr(sessions.os, "kill", deny)
        assert sessions.kill("work") is False
        assert sessions.session_file("work").exists()

    def test_disconnect_says_it_is_still_connected(self, monkeypatch, capsys):
        from openconnect_saml import cli

        sessions.record(sessions.Session(profile="work", server="vpn.example.com", pid=4242))

        def deny(pid, sig):
            raise PermissionError("root's process")

        monkeypatch.setattr(sessions.os, "kill", deny)
        rc = cli._handle_disconnect_command(MagicMock(profile_name="work", all=False))
        assert rc == 1
        output = capsys.readouterr()
        assert "still active" in output.err
        assert "No active session" not in output.out
