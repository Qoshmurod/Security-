"""Docker container check: API parsing, both watch modes and the socket transport."""

import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from qorovul.checks import REGISTRY
from qorovul.checks.docker import (DockerCheck, describe_state, fetch_containers,
                                   parse_containers, parse_host)
from qorovul.config import ConfigError, validate
from qorovul.i18n import get_translator


def section(**overrides):
    return validate({"checks": {"docker": overrides}}, env={})["checks"]["docker"]


def ctr(name, state="running", status=None, health=None):
    if status is None:
        status = {"running": "Up 2 hours", "exited": "Exited (0) 5 minutes ago",
                  "restarting": "Restarting (1) 3 seconds ago"}.get(state, state)
    item = {"Names": ["/" + name], "State": state, "Status": status}
    if health is not None:
        item["Health"] = {"Status": health}
    return item


def run(raw, **cfg):
    check = DockerCheck(section(enabled=True, **cfg), fetch=lambda host, timeout: raw)
    return [(r.key, r.ok, r.severity, r.message) for r in check.run()]


# ------------------------------------------------------------------ config

def test_disabled_by_default():
    cfg = validate({}, env={})
    assert cfg["checks"]["docker"]["enabled"] is False
    assert REGISTRY["docker"] is DockerCheck


def test_defaults():
    s = section()
    assert s["host"] == "unix:///var/run/docker.sock"
    assert s["confirm_cycles"] == 2          # compose recreating a container is not an incident
    assert (s["severity"], s["unhealthy_severity"]) == ("critical", "warning")


@pytest.mark.parametrize("host", ["ftp://x", "unix://relative.sock", "tcp://", ""])
def test_bad_host_rejected(host):
    with pytest.raises(ConfigError, match="checks.docker.host"):
        section(host=host)


def test_container_names_lose_leading_slash():
    assert section(containers=["/web", "db-*"])["containers"] == ["web", "db-*"]


@pytest.mark.parametrize("host,expected", [
    ("unix:///var/run/docker.sock", ("unix", "/var/run/docker.sock", 0)),
    ("tcp://127.0.0.1:2375", ("tcp", "127.0.0.1", 2375)),
    ("http://localhost:2376", ("tcp", "localhost", 2376)),
    ("tcp://10.0.0.5", ("tcp", "10.0.0.5", 2375)),
])
def test_parse_host(host, expected):
    assert parse_host(host) == expected


# ------------------------------------------------------------------ parsing

def test_parse_health_from_field_and_from_status_text():
    cs = parse_containers([
        ctr("a", health="unhealthy"),
        ctr("b", status="Up 3 hours (unhealthy)"),
        ctr("c", status="Up 3 hours (healthy)"),
        ctr("d", status="Up 5 seconds (health: starting)"),
        ctr("e"),
        {"Names": [], "State": "running"},          # skipped
        "garbage",                                   # skipped
    ])
    assert [(c.name, c.health) for c in cs] == [
        ("a", "unhealthy"), ("b", "unhealthy"), ("c", "healthy"), ("d", "starting"), ("e", "")]


def test_describe_state():
    [a, b, c, d] = parse_containers([
        ctr("a", "exited", "Exited (137) 2 hours ago"), ctr("b", health="unhealthy"),
        ctr("c", "restarting"), ctr("d", "exited", "Exited (-1) now")])
    assert [describe_state(x) for x in (a, b, c, d)] == [
        "exited (137)", "unhealthy", "restarting", "exited (-1)"]


# ------------------------------------------------------------------ listed mode

def test_listed_containers():
    raw = [ctr("web"), ctr("db", "exited", "Exited (1) 10 seconds ago"),
           ctr("cache", health="unhealthy"), ctr("other", "exited")]
    assert run(raw, containers=["web", "db", "cache", "gone"]) == [
        ("docker:web", True, "info", "container web is running"),
        ("docker:db", False, "critical", "container db is exited (1)"),
        ("docker:cache", False, "warning", "container cache is unhealthy"),
        ("docker:gone", False, "critical", "no container named gone"),
    ]


def test_listed_container_stopped_cleanly_still_alerts():
    # A listed container is expected to run, whatever its exit code.
    [(_, ok, sev, msg)] = run([ctr("web", "exited", "Exited (0) 1 minute ago")], containers=["web"])
    assert (ok, sev, msg) == (False, "critical", "container web is exited (0)")


@pytest.mark.parametrize("state", ["paused", "restarting", "dead", "created"])
def test_listed_container_not_running(state):
    [(_, ok, _, _)] = run([ctr("web", state)], containers=["web"])
    assert not ok


def test_listed_globs_match_each_container_once():
    raw = [ctr("clinika-api-1"), ctr("clinika-db-1", "dead"), ctr("caddy")]
    assert [(k, ok) for k, ok, _, _ in run(raw, containers=["clinika-*", "clinika-api-*"])] == [
        ("docker:clinika-api-1", True), ("docker:clinika-db-1", False)]


def test_glob_matching_nothing_is_missing():
    assert run([ctr("caddy")], containers=["clinika-*"]) == [
        ("docker:clinika-*", False, "critical", "no container named clinika-*")]


def test_custom_severities():
    raw = [ctr("web", "exited", "Exited (2) now"), ctr("db", health="unhealthy")]
    out = run(raw, containers=["web", "db"], severity="warning", unhealthy_severity="critical")
    assert [s for _, _, s, _ in out] == ["warning", "critical"]


def test_ignore_wins_over_containers():
    assert run([ctr("web", "exited")], containers=["web"], ignore=["web"]) == [
        ("docker:web", False, "critical", "no container named web")]


# ------------------------------------------------------------------ watch-all mode

def test_watch_all_reports_only_problems():
    raw = [ctr("ok"), ctr("sick", health="unhealthy"), ctr("loop", "restarting"),
           ctr("zombie", "dead"), ctr("crashed", "exited", "Exited (1) 1 hour ago"),
           ctr("stopped", "exited", "Exited (0) 1 hour ago"),
           ctr("killed", "exited", "Exited (137) 1 hour ago"),
           ctr("termed", "exited", "Exited (143) 1 hour ago"),
           ctr("ctrlc", "exited", "Exited (130) 1 hour ago"),
           ctr("new", "created"), ctr("paused", "paused"),
           ctr("starting", status="Up 2 seconds (health: starting)")]
    assert run(raw) == [
        ("docker:sick", False, "warning", "container sick is unhealthy"),
        ("docker:loop", False, "critical", "container loop is restarting"),
        ("docker:zombie", False, "critical", "container zombie is dead"),
        ("docker:crashed", False, "critical", "container crashed is exited (1)"),
    ]


def test_watch_all_ignore_globs():
    raw = [ctr("ci-runner-7", "exited", "Exited (1) now"), ctr("web", "restarting")]
    assert [k for k, _, _, _ in run(raw, ignore=["ci-*"])] == ["docker:web"]


def test_watch_all_nothing_wrong():
    assert run([ctr("a"), ctr("b", "exited")]) == []


# ------------------------------------------------------------------ language

def test_messages_follow_language():
    check = DockerCheck(section(enabled=True, containers=["web", "db"]),
                        fetch=lambda h, t: [ctr("web", "exited", "Exited (1) now")])
    check.tr = get_translator("uz")
    msgs = [r.message for r in check.run()]
    assert msgs == ["web konteyneri holati: exited (1)", "db nomli konteyner topilmadi"]
    assert check.cleared_message("docker:web") == "web konteyneri yana joyida"


def test_cleared_message_english():
    check = DockerCheck(section(), fetch=lambda h, t: [])
    assert check.cleared_message("docker:clinika-api-1") == "container clinika-api-1 is fine again"


# ------------------------------------------------------------------ transport

class FakeDocker(BaseHTTPRequestHandler):
    reply = (200, [])
    paths = []

    def do_GET(self):
        FakeDocker.paths.append(self.path)
        status, body = FakeDocker.reply
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class UnixHTTPServer(HTTPServer):
    address_family = socket.AF_UNIX

    def server_bind(self):
        self.socket.bind(self.server_address)

    def get_request(self):
        sock, _ = self.socket.accept()
        return sock, ("local", 0)


@pytest.fixture
def unix_docker(tmp_path):
    path = str(tmp_path / "docker.sock")
    server = UnixHTTPServer(path, FakeDocker)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    FakeDocker.paths = []
    yield path
    server.shutdown()
    server.server_close()


@pytest.fixture
def tcp_docker():
    server = HTTPServer(("127.0.0.1", 0), FakeDocker)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    FakeDocker.paths = []
    yield "tcp://127.0.0.1:%d" % server.server_address[1]
    server.shutdown()
    server.server_close()


def test_fetch_over_unix_socket(unix_docker):
    FakeDocker.reply = (200, [ctr("web"), ctr("db", "dead")])
    check = DockerCheck(section(enabled=True, host="unix://" + unix_docker, containers=["web", "db"]))
    assert [(r.key, r.ok) for r in check.run()] == [("docker:web", True), ("docker:db", False)]
    assert FakeDocker.paths == ["/containers/json?all=1"]


def test_fetch_over_tcp(tcp_docker):
    FakeDocker.reply = (200, [ctr("web")])
    assert fetch_containers(tcp_docker, 5) == [ctr("web")]


def test_http_error(tcp_docker):
    FakeDocker.reply = (403, {"message": "forbidden"})
    with pytest.raises(RuntimeError, match="answered HTTP 403"):
        fetch_containers(tcp_docker, 5)


def test_not_json(tcp_docker):
    FakeDocker.reply = (200, b"<html>")
    with pytest.raises(RuntimeError, match="did not return JSON"):
        fetch_containers(tcp_docker, 5)


def test_unexpected_shape(tcp_docker):
    FakeDocker.reply = (200, {"Containers": []})
    with pytest.raises(RuntimeError, match="unexpected answer"):
        fetch_containers(tcp_docker, 5)


def test_missing_socket(tmp_path):
    with pytest.raises(RuntimeError, match="Docker is not reachable at .*nope.sock"):
        fetch_containers("unix://%s/nope.sock" % tmp_path, 2)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_permission_denied_explains_the_fix(unix_docker):
    os.chmod(unix_docker, 0)
    with pytest.raises(RuntimeError, match="permission denied on .*docker.sock: give the qorovul user"):
        fetch_containers("unix://" + unix_docker, 2)


def test_timeout(tmp_path):
    path = str(tmp_path / "slow.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)                       # accepts, never answers
    try:
        with pytest.raises(RuntimeError, match="did not answer within 1s"):
            fetch_containers("unix://" + path, 1)
    finally:
        srv.close()
