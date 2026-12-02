"""Duet review 2026-12-02: rollback safety, loopback-only serve, request guard,
shared fallback PID names, and the README restore command."""
import http.client
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar import update  # noqa: E402
from radar.config import ensure_layout  # noqa: E402


def _seed(home: Path, marker: str):
    ensure_layout(home)
    for rel in ("db", "config", "manuals", "evidence/receipts"):
        (home / rel).mkdir(parents=True, exist_ok=True)
    (home / "db" / "radar.sqlite3").write_text(marker)
    (home / "config" / "settings.json").write_text(json.dumps({"m": marker}))
    (home / "manuals" / "m.txt").write_text(marker)


def test_rollback_failed_copy_leaves_originals_intact(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _seed(home, "OLD")
    backup = update.backup_state(home)["path"]
    (home / "db" / "radar.sqlite3").write_text("CURRENT")
    (home / "manuals" / "m.txt").write_text("CURRENT")

    real = shutil.copytree
    calls = {"n": 0}

    def flaky(src, dst, *a, **k):
        if str(dst).endswith(".rollback-new"):
            calls["n"] += 1
            if calls["n"] == 3:  # db and config staged, manuals copy dies
                raise OSError("disk full")
        return real(src, dst, *a, **k)

    monkeypatch.setattr(update.shutil, "copytree", flaky)
    r = update.rollback(Path(backup), home)
    assert r["status"] == "HOLD"
    assert (home / "db" / "radar.sqlite3").read_text() == "CURRENT"
    assert (home / "manuals" / "m.txt").read_text() == "CURRENT"
    assert not list(home.glob("*.rollback-*"))


def test_rollback_snapshots_current_state_first(tmp_path):
    home = tmp_path / "home"
    _seed(home, "OLD")
    backup = update.backup_state(home)["path"]
    (home / "db" / "radar.sqlite3").write_text("CURRENT")
    newer = home / "evidence" / "receipts" / "newer-receipt.json"
    newer.write_text("{}")
    r = update.rollback(Path(backup), home)
    assert r["status"] == "OK"
    assert (home / "db" / "radar.sqlite3").read_text() == "OLD"
    pre = Path(r["pre_rollback_backup"])
    assert (pre / "db" / "radar.sqlite3").read_text() == "CURRENT"
    assert newer.exists(), "receipts are append-only; rollback must not delete newer ones"


def test_rollback_refuses_non_backup_and_outside_paths(tmp_path):
    home = tmp_path / "home"
    _seed(home, "CURRENT")
    stray = tmp_path / "stray"
    stray.mkdir()
    assert update.rollback(stray, home)["status"] == "HOLD"
    (stray / "db").mkdir()
    assert update.rollback(stray, home)["status"] == "HOLD"  # outside <home>/backups
    assert (home / "db" / "radar.sqlite3").read_text() == "CURRENT"


def test_serve_refuses_non_loopback(tmp_path):
    from radar import server
    with pytest.raises(SystemExit) as e:
        server.serve(tmp_path / "home", bind="0.0.0.0", port=0)
    assert "REFUSED" in str(e.value)


@pytest.fixture
def live(tmp_path):
    from radar import server
    from http.server import ThreadingHTTPServer
    home = tmp_path / "home"
    ensure_layout(home)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    httpd.home = home
    httpd.allow_non_loopback = False
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield httpd.server_address[1], home
    httpd.shutdown()


def _req(port, method, path, body=b"", headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    return r.status, r.read()


def test_cross_site_text_plain_post_refused(live):
    port, home = live
    body = json.dumps({"backup_path": str(home / "backups" / "x")}).encode()
    st, _ = _req(port, "POST", "/api/update/rollback", body,
                 {"Content-Type": "text/plain", "Origin": "https://evil.example"})
    assert st == 403
    st, _ = _req(port, "POST", "/api/update/rollback", body, {"Content-Type": "text/plain"})
    assert st == 403


def test_rebinding_host_refused_and_same_origin_allowed(live):
    port, _ = live
    st, _ = _req(port, "GET", "/healthz", headers={"Host": f"attacker.example:{port}"})
    assert st == 403
    st, data = _req(port, "GET", "/healthz")
    assert st == 200 and json.loads(data)["status"] == "LIVE"
    st, _ = _req(port, "POST", "/api/update/rollback", b'{"backup_path":"/nonexistent"}',
                 {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
    assert st != 403


def test_fallback_pid_names_shared():
    update_src = (ROOT / "radar" / "update.py").read_text()
    for name in ("http-update-fallback.pid", "scheduler-update-fallback.pid"):
        assert name in update_src
        assert name in (ROOT / "bin" / "termux-health.sh").read_text()
        assert name in (ROOT / "bin" / "repair-runit.sh").read_text()


def test_readme_restore_command_parses(tmp_path):
    zip_path = tmp_path / "missing.zip"
    r = subprocess.run([sys.executable, "-m", "radar.cli", "restore", str(zip_path),
                        "--home", str(tmp_path / "clean")], cwd=ROOT, capture_output=True, text=True)
    assert "unrecognized arguments" not in r.stderr
    assert "invalid choice" not in r.stderr
