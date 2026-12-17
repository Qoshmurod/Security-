"""Docker container check.

Talks to the Docker Engine API directly (one ``GET /containers/json?all=1``
per cycle), over the local unix socket or over TCP to a read-only socket
proxy.  No docker CLI and no extra Python package are needed.

Two modes:

* ``containers`` listed: every listed name (or glob) must match a container
  that is running and not unhealthy.  A stopped, restarting, dead or missing
  container is reported.
* ``containers`` empty: every container on the host is watched, but only for
  states that are always a problem: ``unhealthy``, ``restarting`` (a crash
  loop), ``dead``, and exited with an error code.  A container stopped
  cleanly (exit code 0, or 130/137/143 from Ctrl-C, ``docker stop`` or
  ``docker kill``) is left alone, because that is usually deliberate.

Access to the Docker socket is equivalent to root on the host, so this check
is off by default.  The README explains the safer socket-proxy setup.
"""

import fnmatch
import http.client
import json
import re
import socket
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

from .base import Check, CheckResult

API_PATH = "/containers/json?all=1"
# Problems reported for every container in "watch all" mode.
ALWAYS_BAD = ("restarting", "dead")
# Exit codes of a deliberate stop: clean exit, SIGINT, SIGKILL, SIGTERM.
CLEAN_EXIT_CODES = (0, 130, 137, 143)
_EXIT_RE = re.compile(r"^Exited \((-?\d+)\)")


class Container(NamedTuple):
    name: str
    state: str          # running, exited, restarting, paused, dead, created, removing
    status: str         # Docker's human text, e.g. "Up 3 hours (unhealthy)"
    health: str         # healthy, unhealthy, starting or "" when no healthcheck


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects to a unix socket path."""

    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.unix_path)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def parse_host(host: str) -> Tuple[str, str, int]:
    """Split a DOCKER_HOST style address into (kind, path_or_host, port).

    ``unix:///var/run/docker.sock`` -> ("unix", "/var/run/docker.sock", 0)
    ``tcp://127.0.0.1:2375`` or ``http://127.0.0.1:2375`` -> ("tcp", "127.0.0.1", 2375)
    """
    parts = urlsplit(host)
    if parts.scheme == "unix":
        path = parts.path or parts.netloc
        if not path.startswith("/"):
            raise ValueError("expected unix:///absolute/path.sock")
        return "unix", path, 0
    if parts.scheme in ("tcp", "http"):
        if not parts.hostname:
            raise ValueError("expected tcp://host:port")
        return "tcp", parts.hostname, parts.port or 2375
    raise ValueError("expected unix:///path.sock or tcp://host:port")


def _describe_os_error(exc: OSError, where: str) -> str:
    if isinstance(exc, PermissionError):
        return ("permission denied on %s: give the qorovul user access to the Docker "
                "socket or use a read-only socket proxy (see README)" % where)
    if isinstance(exc, (FileNotFoundError, ConnectionRefusedError)):
        return "Docker is not reachable at %s (is the Docker daemon running?)" % where
    return "%s: %s" % (where, exc.strerror or exc)


def fetch_containers(host: str, timeout: float) -> List[Dict[str, Any]]:
    """Return the raw container list from the Docker Engine API."""
    kind, target, port = parse_host(host)
    where = target if kind == "unix" else "%s:%d" % (target, port)
    if kind == "unix":
        conn = _UnixHTTPConnection(target, timeout)  # type: http.client.HTTPConnection
    else:
        conn = http.client.HTTPConnection(target, port, timeout=timeout)
    try:
        conn.request("GET", API_PATH, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read(8 * 1024 * 1024 + 1)
    except socket.timeout:
        raise RuntimeError("Docker API at %s did not answer within %gs" % (where, timeout))
    except OSError as exc:
        raise RuntimeError(_describe_os_error(exc, where))
    finally:
        conn.close()
    if resp.status != 200:
        raise RuntimeError("Docker API at %s answered HTTP %d" % (where, resp.status))
    if len(body) > 8 * 1024 * 1024:
        raise RuntimeError("Docker API at %s sent an oversized answer" % where)
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        raise RuntimeError("Docker API at %s did not return JSON" % where)
    if not isinstance(data, list):
        raise RuntimeError("Docker API at %s returned an unexpected answer" % where)
    return data


def parse_containers(raw: List[Dict[str, Any]]) -> List[Container]:
    """Turn the API's container list into Container records.

    The health status is taken from the ``Health`` field where the API
    provides it (Engine 28+) and from the ``(unhealthy)`` marker in the
    status text otherwise.
    """
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        names = item.get("Names") or []
        if not names:
            continue
        name = str(names[0]).lstrip("/")
        state = str(item.get("State") or "unknown").lower()
        status = str(item.get("Status") or "")
        health = ""
        h = item.get("Health")
        if isinstance(h, dict) and h.get("Status"):
            health = str(h["Status"]).lower()
        elif "(unhealthy)" in status:
            health = "unhealthy"
        elif "(healthy)" in status:
            health = "healthy"
        elif "(health: starting)" in status:
            health = "starting"
        out.append(Container(name, state, status, health))
    return out


def exit_code(c: Container) -> Optional[int]:
    """Exit code of an exited container, from Docker's status text."""
    if c.state != "exited":
        return None
    m = _EXIT_RE.match(c.status)
    return int(m.group(1)) if m else None


def describe_state(c: Container) -> str:
    """Short state text for messages, e.g. ``exited (1)`` or ``unhealthy``."""
    if c.state == "running" and c.health == "unhealthy":
        return "unhealthy"
    code = exit_code(c)
    if code is not None:
        return "exited (%d)" % code
    return c.state


def is_problem(c: Container) -> bool:
    """True for states that are a problem whether or not the container is listed."""
    if c.state in ALWAYS_BAD:
        return True
    if c.state == "running" and c.health == "unhealthy":
        return True
    code = exit_code(c)
    return code is not None and code not in CLEAN_EXIT_CODES


class DockerCheck(Check):
    """Alert when a Docker container is down, crash-looping or unhealthy."""

    name = "docker"

    def __init__(self, config: Dict[str, Any],
                 fetch: Optional[Callable[[str, float], List[Dict[str, Any]]]] = None) -> None:
        super().__init__(config)
        self.fetch = fetch or fetch_containers

    def cleared_message(self, key: str) -> str:
        return self.tr("docker.cleared", name=key.split(":", 1)[1])

    def _ignored(self, name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, pat) for pat in self.config["ignore"])

    def _result(self, c: Container, ok_states: Tuple[str, ...]) -> CheckResult:
        key = "docker:" + c.name
        state = describe_state(c)
        if c.state == "running" and c.health == "unhealthy":
            return CheckResult(key, False, self.config["unhealthy_severity"],
                               self.tr("docker.state", name=c.name, state=state))
        if c.state in ok_states:
            return CheckResult(key, True, "info",
                               self.tr("docker.state", name=c.name, state=state))
        return CheckResult(key, False, self.config["severity"],
                           self.tr("docker.state", name=c.name, state=state))

    def run(self) -> List[CheckResult]:
        containers = [c for c in parse_containers(
            self.fetch(self.config["host"], self.config["timeout"])) if not self._ignored(c.name)]
        wanted = self.config["containers"]
        results = []  # type: List[CheckResult]
        if not wanted:
            for c in containers:
                if is_problem(c):
                    results.append(self._result(c, ()))
                # Anything else is not reported, so a key that was failing clears.
            return results
        seen = set()
        for pattern in wanted:
            matched = [c for c in containers if fnmatch.fnmatchcase(c.name, pattern)]
            if not matched:
                results.append(CheckResult("docker:" + pattern, False, self.config["severity"],
                                           self.tr("docker.missing", name=pattern)))
                continue
            for c in matched:
                if c.name in seen:
                    continue
                seen.add(c.name)
                results.append(self._result(c, ("running",)))
        return results
