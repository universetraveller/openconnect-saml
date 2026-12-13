"""Multi-session tracking for openconnect-saml.

Records which `openconnect` processes were started by us, keyed by
profile name. Lets ``openconnect-saml status`` enumerate every active
tunnel and ``openconnect-saml disconnect <profile>`` find and stop a
specific one without grepping the process list.

State lives in ``$XDG_STATE_HOME/openconnect-saml/sessions/<profile>.json``,
mode 0600. Each file contains:

- ``profile`` — profile name (or ``"default"``)
- ``server`` — VPN gateway URL / host
- ``user`` — username (no secrets ever)
- ``pid`` — pid of the controller, or of the tunnel for older/detached sessions
- ``started_at`` — ISO 8601 UTC timestamp
- ``interface`` — tunnel interface name when known (filled in best-effort)
- ``parent_pid`` — pid of the openconnect-saml supervisor (if detached)
- ``controlled`` — the recorded process accepts disconnect/logout requests
- ``elevation`` — sudo/doas used for a privileged detached tunnel
- ``reusable`` — disconnect without logging the VPN session out

For native detached tunnels the launch metadata and OpenConnect PID file
also survive the launcher. They allow recovery if the ordinary record is lost.
Stale records (pid no longer running) are pruned on read.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import structlog

logger = structlog.get_logger()

APP_NAME = "openconnect-saml"


def _state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return (Path(base) / APP_NAME / "sessions").resolve()


def _safe_name(profile: str) -> str:
    """Turn a profile name into a safe filename component."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", profile or "default")
    return cleaned or "default"


def session_file(profile: str) -> Path:
    return _state_dir() / f"{_safe_name(profile)}.json"


@dataclass
class Session:
    profile: str
    server: str
    user: str = ""
    pid: int = 0
    parent_pid: int = 0
    controlled: bool = False
    elevation: str = ""
    reusable: bool = False
    interface: str = ""
    pid_file: str = ""
    started_at: str = field(default_factory=lambda: datetime.now(tz=timezone.utc).isoformat())

    @classmethod
    def from_dict(cls, d: dict) -> Session:
        return cls(
            profile=str(d.get("profile", "default")),
            server=str(d.get("server", "")),
            user=str(d.get("user", "")),
            pid=int(d.get("pid", 0)),
            parent_pid=int(d.get("parent_pid", 0)),
            controlled=d.get("controlled") is True,
            elevation=str(d.get("elevation", "")),
            reusable=d.get("reusable") is True,
            interface=str(d.get("interface", "")),
            pid_file=str(d.get("pid_file", "")),
            started_at=str(d.get("started_at", "")),
        )


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or pid > 2**31 - 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Another user's process — still considered alive
        return True
    except OSError:
        # Windows: ``os.kill(missing_pid, 0)`` raises a generic
        # ``OSError: [WinError 87] The parameter is incorrect`` rather
        # than ``ProcessLookupError``. Treat that as "not alive" so
        # session records for stale PIDs get pruned instead of
        # propagating a confusing error.
        return False
    return True


class TrackingError(Exception):
    """Cannot establish exclusive ownership or verify a live tunnel."""


class ProfileBusy(Exception):
    """Another launcher or a running tunnel owns this profile."""


@contextlib.contextmanager
def claim(profile):
    """Serialize connect attempts before login, including foreground connections."""
    with contextlib.ExitStack() as stack:
        if os.name == "posix":
            import fcntl

            path = session_file(profile).with_suffix(".lock")
            try:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                lock = stack.enter_context(path.open("a"))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ProfileBusy(profile) from None
            except OSError as exc:
                raise TrackingError(str(exc)) from exc
        if next(_live_sessions(profile, strict=True), None):
            raise ProfileBusy(profile)
        yield


def _write(path, session):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        staged.write_text(json.dumps(asdict(session), separators=(",", ":")))
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def record(session: Session) -> Path:
    """Persist a session record. Creates the state directory if needed."""
    state_dir = _state_dir()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = session_file(session.profile)
    try:
        _write(path, session)
    except OSError as exc:
        logger.warning("Cannot persist session record", profile=session.profile, error=str(exc))
    return path


def _read(path):
    try:
        return Session.from_dict(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return None


@contextlib.contextmanager
def detached_pid_file(session):
    """Save launch details before the daemon can outlive its launcher."""
    if session is None:
        with tempfile.TemporaryDirectory(prefix="openconnect-saml-") as folder:
            path = Path(folder) / "pid"
            path.touch(mode=0o600)
            yield path
        return

    directory = _state_dir()
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".pid", delete=False) as tmp:
            path = Path(tmp.name)
    except OSError as exc:
        raise TrackingError(str(exc)) from exc
    session.pid_file = str(path)
    try:
        try:
            _write(path.with_suffix(".launch"), session)
        except OSError as exc:
            raise TrackingError(str(exc)) from exc
        yield path
    finally:
        if not _read_pid(path):
            _discard_launch(path)


def _read_pid(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return 0


def _discard_launch(path):
    with contextlib.suppress(OSError):
        path.with_suffix(".launch").unlink(missing_ok=True)
        path.unlink(missing_ok=True)


def _matches_tunnel(session):
    """Never adopt a process solely because it has a recorded PID or server."""
    try:
        result = subprocess.run(  # nosec
            ["ps", "-ww", "-p", str(session.pid), "-o", "comm=,args="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    fields = result.stdout.strip().split(None, 1)
    return (
        result.returncode == 0
        and len(fields) == 2
        and Path(fields[0]).name == "openconnect"
        and "--cookie-on-stdin" in fields[1].split()
        and fields[1].endswith(f" --background --pid-file {session.pid_file} --syslog")
    )


def _verified(sess, strict):
    if not sess.pid_file or _matches_tunnel(sess):
        return True
    if strict:
        raise TrackingError(f"Cannot verify existing VPN process {sess.pid}")
    logger.warning("Cannot verify detached VPN process", profile=sess.profile, pid=sess.pid)
    return False


def _live_sessions(profile=None, *, strict=False):
    directory = _state_dir()
    seen = set()
    for launch in directory.glob("*.launch"):
        sess = _read(launch)
        if not sess or (profile is not None and sess.profile != profile):
            continue
        path = launch.with_suffix(".pid")
        if sess.pid_file != str(path):
            continue
        sess.pid = _read_pid(path)
        if not _pid_alive(sess.pid):
            if sess.pid or not _pid_alive(sess.parent_pid):
                _discard_launch(path)
            continue
        seen.add(sess.profile)
        if _verified(sess, strict):
            yield sess

    paths = [session_file(profile)] if profile is not None else sorted(directory.glob("*.json"))
    for path in paths:
        sess = _read(path)
        if not sess or sess.profile in seen or (profile is not None and sess.profile != profile):
            continue
        if not _pid_alive(sess.pid):
            with contextlib.suppress(OSError):
                path.unlink()
        elif _verified(sess, strict):
            yield sess


def load(profile: str) -> Session | None:
    """Look up a live session, including a detached tunnel missing its JSON record."""
    return next(_live_sessions(profile), None)


def list_active() -> list[Session]:
    return sorted(_live_sessions(), key=lambda sess: sess.profile)


def remove(profile: str) -> bool:
    """Delete a session record (regardless of pid liveness). Returns True if existed."""
    path = session_file(profile)
    if path.exists():
        with contextlib.suppress(OSError):
            path.unlink()
        return True
    return False


def _signal_session(sess, sig, *, interactive=True):
    if sess.pid_file and not _matches_tunnel(sess):
        return False
    try:
        os.kill(sess.pid, sig)
        return True
    except PermissionError:
        if sess.elevation not in ("sudo", "doas"):
            return False
        command = [sess.elevation]
        if sess.elevation == "sudo":
            command.extend(["-p", "[sudo] Local system password for %u (not the VPN password): "])
        if not interactive or sig == getattr(signal, "SIGKILL", None):
            command.append("-n")
        return (
            subprocess.run(  # nosec - positive recorded PID, fixed kill executable
                [*command, "/bin/kill", f"-{int(sig)}", str(sess.pid)],
                check=False,
            ).returncode
            == 0
        )


def _wait_for_exit(pid, timeout):
    deadline = time.monotonic() + timeout
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return not _pid_alive(pid)


def kill(profile: str, *, timeout: float = 10.0, logout: bool = False) -> bool:
    """Request disconnect, or explicitly log out, and wait for cleanup.

    Controllers bound their own shutdown; never kill one while it is cleaning
    up the privileged child. Legacy sessions retain their SIGTERM behavior.
    """
    sess = load(profile)
    if not sess:
        return False
    try:
        sig = signal.SIGTERM
        if logout and sess.controlled:
            sig = signal.SIGUSR1
        elif not logout and sess.reusable and not sess.controlled and os.name == "posix":
            sig = signal.SIGHUP
        if not _signal_session(sess, sig):
            logger.warning(
                "Cannot signal the VPN process; session is still active", profile=profile
            )
            return False
    except ProcessLookupError:
        remove(profile)
        return False
    except PermissionError:
        logger.warning("Cannot signal the VPN process; session is still active", profile=profile)
        return False

    if not _wait_for_exit(sess.pid, timeout):
        if sess.controlled:
            logger.warning("VPN cleanup is still in progress", profile=profile)
            return False
        if sig == getattr(signal, "SIGHUP", None):
            logger.warning("VPN disconnect timed out; forcing logout", profile=profile)
            with contextlib.suppress(ProcessLookupError):
                if not _signal_session(sess, signal.SIGTERM, interactive=False):
                    return False
            _wait_for_exit(sess.pid, min(5, max(0, timeout)))
        # Still alive — escalate to SIGKILL on POSIX. On Windows ``signal``
        # has no ``SIGKILL`` and ``os.kill(pid, SIGTERM)`` is already an
        # unconditional ``TerminateProcess``, so the escalation step is a
        # no-op there. We just skip it instead of crashing on the missing
        # attribute.
        sigkill = getattr(signal, "SIGKILL", None)
        if sigkill is not None and _pid_alive(sess.pid):
            with contextlib.suppress(ProcessLookupError):
                if not _signal_session(sess, sigkill):
                    return False
            if not _wait_for_exit(sess.pid, 1):
                return False

    current = load(profile)
    if current and (current.pid, current.parent_pid) == (sess.pid, sess.parent_pid):
        remove(profile)
    return True
