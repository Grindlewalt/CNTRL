"""`python -m backend.cli link` and the doctor's look inside the service: only
someone who can already read and write the data dir can use either."""
import asyncio
import hashlib
import json
import os
import time

import httpx
import pytest

from backend import locallink, pastelogin
from backend.auth import COOKIE_NAME, hash_password, user_from_token
from backend.config import settings
from backend.db import get_db, init_db
from backend.main import app

LOGIN = "/api/devices/login"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    pastelogin.reset_for_tests()
    yield
    pastelogin.reset_for_tests()


async def _add_user(name="operator"):
    await init_db()
    db = await get_db()
    try:
        await db.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)",
                         (name, hash_password("hunter2")))
        await db.commit()
    finally:
        await db.close()


@pytest.fixture
async def client(tmp_env):
    await _add_user()
    t = httpx.ASGITransport(app=app)            # its peer is 127.0.0.1
    async with httpx.AsyncClient(transport=t, base_url="http://jav3.lan:8000") as c:
        yield c


def _digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


def _files():
    return sorted(p.name for p in (settings.data_dir / "links").iterdir())


# --- tickets --------------------------------------------------------------------

def test_the_ticket_file_is_private_and_holds_no_code(tmp_env):
    code = locallink.mint("operator")
    d = settings.data_dir / "links"
    (f,) = d.iterdir()
    assert oct(f.stat().st_mode & 0o777) == "0o600" and oct(d.stat().st_mode & 0o777) == "0o700"
    assert code not in f.name and code not in f.read_text()
    assert f.name == f"{_digest(code)}.paste"


def test_a_ticket_is_spent_once_and_expires(tmp_env, monkeypatch):
    code = locallink.mint("operator")
    assert locallink.take(_digest(code))["by"] == "operator"
    assert locallink.take(_digest(code)) is None and _files() == []
    code = locallink.mint("operator")
    real = time.monotonic
    monkeypatch.setattr(locallink.time, "monotonic",
                        lambda: real() + pastelogin.TTL_SECONDS + 1)
    assert locallink.take(_digest(code)) is None
    # after a reboot the monotonic clock starts again: wall time still ends it
    monkeypatch.setattr(locallink.time, "monotonic", real)
    code = locallink.mint("operator")
    wall = time.time
    monkeypatch.setattr(locallink.time, "time", lambda: wall() + pastelogin.TTL_SECONDS + 1)
    assert locallink.take(_digest(code)) is None


def test_minting_sweeps_dead_tickets(tmp_env):
    locallink.mint("operator")
    (f,) = (settings.data_dir / "links").iterdir()
    t = json.loads(f.read_text())
    f.write_text(json.dumps({**t, "mono": t["mono"] - pastelogin.TTL_SECONDS - 1}))
    (settings.data_dir / "links" / "junk").write_text("{")
    locallink.mint("operator")
    assert len(_files()) == 1 and "junk" not in _files()


def test_a_ticket_that_is_a_link_or_bad_name_is_refused(tmp_env, tmp_path):
    code = locallink.mint("operator")
    f = settings.data_dir / "links" / f"{_digest(code)}.paste"
    elsewhere = tmp_path / "t"
    f.rename(elsewhere)
    os.symlink(elsewhere, f)
    assert locallink.take(_digest(code)) is None
    assert locallink.take("../../jwt_secret") is None
    assert locallink.take(_digest(code), "nope") is None


# --- the two doors -----------------------------------------------------------------

async def test_a_paste_link_logs_in_a_terminal_once(client):
    code = locallink.mint("operator")
    # not at the browser door, and trying there does not spend it
    assert (await client.post("/api/link", json={"code": code})).status_code == 401
    r = await client.post(LOGIN, json={"code": code, "hostname": "box"})
    assert r.status_code == 200 and r.json()["scope"] == "cli"
    who = await client.get("/api/devices/whoami",
                           headers={"authorization": f"Bearer {r.json()['token']}"})
    assert who.json()["scope"] == "cli"
    assert (await client.post(LOGIN, json={"code": code})).status_code == 401


async def test_a_browser_link_signs_in_once(client):
    code = locallink.mint("operator", locallink.BROWSER)
    assert (await client.post(LOGIN, json={"code": code})).status_code == 401
    r = await client.post("/api/link", json={"code": code})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert user_from_token(client.cookies.get(COOKIE_NAME))["username"] == "operator"
    assert (await client.get("/api/auth/me")).json()["username"] == "operator"
    client.cookies.clear()
    r = await client.post("/api/link", json={"code": code})
    assert r.status_code == 401 and "set-cookie" not in r.headers
    db = await get_db()
    try:
        async with db.execute("SELECT summary FROM security_events "
                              "WHERE kind = 'device_enrolled'") as cur:
            assert "one-time link" in (await cur.fetchone())["summary"]
    finally:
        await db.close()


async def test_concurrent_browser_links_sign_in_exactly_once(client):
    code = locallink.mint("operator", locallink.BROWSER)
    rs = await asyncio.gather(*[client.post("/api/link", json={"code": code})
                                for _ in range(5)])
    assert sorted(r.status_code for r in rs) == [200, 401, 401, 401, 401]


async def test_browser_link_for_a_deleted_login_is_dead(client):
    code = locallink.mint("somebody", locallink.BROWSER)
    assert (await client.post("/api/link", json={"code": code})).status_code == 401


async def test_browser_link_misses_are_throttled_and_cross_site_refused(client):
    r = await client.post("/api/link", json={"code": "x"},
                          headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    codes = [(await client.post("/api/link", json={"code": "x" * 43})).status_code
             for _ in range(12)]
    assert codes[0] == 401 and codes[-1] == 429
    # a good code still works for everybody
    code = locallink.mint("operator", locallink.BROWSER)
    assert (await client.post("/api/link", json={"code": code})).status_code == 200


async def test_the_page_never_echoes_the_request(client):
    r = await client.get("/api/link?code=<script>alert(1)</script>")
    assert r.status_code == 200 and "alert" not in r.text
    assert r.headers["referrer-policy"] == "no-referrer"


# --- the look inside ----------------------------------------------------------------

async def test_status_needs_the_proof(client):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "jwt_secret").write_text("s" * 40)
    url = "/api/local/status"
    # loopback alone is not enough: a proxy or tunnel on this machine is loopback too
    assert (await client.get(url)).status_code == 404
    ok = locallink.proof()
    for bad in ("", "1.2", ok[:-1] + ("0" if ok[-1] != "0" else "1"), "9" * 40 + ".x", "é.é",
                locallink.proof(time.time() - 3600)):
        r = await client.get(url, headers={locallink.PROOF_HEADER: bad.encode()})
        assert r.status_code == 404, bad
    r = await client.get(url, headers={locallink.PROOF_HEADER: ok})
    assert r.status_code == 200
    assert set(r.json()) == {"turns", "hostname"}
    assert r.json()["turns"]["runs_in"] in ("kvm", "docker")
    assert "s" * 40 not in ok                       # signed with it, never sent


async def test_status_is_for_this_machine_only(client):
    (settings.data_dir / "jwt_secret").write_text("s" * 40)
    t = httpx.ASGITransport(app=app, client=("192.168.1.9", 5555))
    async with httpx.AsyncClient(transport=t, base_url="http://jav3.lan:8000") as far:
        r = await far.get("/api/local/status",
                          headers={locallink.PROOF_HEADER: locallink.proof()})
    assert r.status_code == 404


# --- the command -----------------------------------------------------------------------

@pytest.fixture
def lan_ip(monkeypatch):
    from backend import lan
    monkeypatch.setattr(lan, "lan_ips", lambda: ["10.0.0.5"])
    monkeypatch.setattr(locallink, "ask_service",
                        lambda: {"turns": {}, "hostname": "cntrl.local"})


def test_link_prints_the_login_line_the_client_takes(tmp_env, capsys, lan_ip):
    asyncio.run(_add_user())
    assert locallink.run(["--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    port = settings.lan_port
    assert out["kind"] == "terminal" and out["user"] == "operator"
    assert out["line"].startswith(f"address=cntrl.local:{port} code=")
    assert out["line"].endswith(f" alt=10.0.0.5:{port}")
    code = out["line"].split("code=")[1].split()[0]
    assert pastelogin.redeem(code).by == "operator"
    assert pastelogin.redeem(code) is None
    assert locallink.run(["--address", "https://cntrl.example.test"]) == 0
    assert "address=https://cntrl.example.test code=" in capsys.readouterr().out


def test_link_browser_keeps_the_code_out_of_what_is_sent(tmp_env, capsys, lan_ip):
    asyncio.run(_add_user())
    assert locallink.run(["--browser", "--json"]) == 0
    url = json.loads(capsys.readouterr().out)["url"]
    sent, _, code = url.partition("#")
    assert sent == f"http://cntrl.local:{settings.lan_port}/api/link"
    assert locallink.take(_digest(code), locallink.BROWSER)["by"] == "operator"


def test_link_before_the_first_login_is_the_setup_link(tmp_env, capsys, lan_ip):
    from backend import setup_api
    assert locallink.run(["--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "setup" and out["url"].endswith("?token=" + setup_api.setup_token())
    asyncio.run(_add_user())
    assert locallink.run(["--user", "nobody"]) == 1
    assert "nobody" in capsys.readouterr().err
