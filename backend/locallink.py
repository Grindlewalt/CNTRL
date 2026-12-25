"""Things only this machine can ask of the running server: `python -m
backend.cli link` (a one-time sign-in) and the doctor's look inside the service.

Who may use them is decided by one fact: the caller can read or write the
server's data dir, so it runs as the service user (or root). That user already
has everything these give. It reads jwt_secret, which signs any session; it
writes the users table, so it can set any password (`create-user`); it can stop
and replace the server. Nothing here is reachable with less: no route mints a
link, and being on loopback alone proves nothing (a reverse proxy, a tunnel and
every other user of the machine connect from there too).

**The link.** The command runs in its own process, out of reach of the login
codes the server keeps in memory (backend/pastelogin.py), so it leaves a ticket
the server can find: a 0600 file in <data_dir>/links named after the code's
sha256 and what it is for. The code itself is only ever printed.
  paste    an ordinary login code: `cntrl login` trades it for a device token at
           the same route, with the same throttle, as one from Settings.
  browser  a session in the web app, at /api/link#<code>. The code sits behind
           the #, which a browser never sends: it is not in a log or a referrer,
           and a chat app that previews the address cannot spend it. The page
           posts it once and lands on the app, signed in.
A code works once (spending it is one unlink, which only one caller can win),
for as long as a login code does, by two clocks: the monotonic one, which a
clock step cannot stretch, and wall time, because the first restarts at boot. A
paste code is no good at the browser door, nor the other way round.

**The proof.** GET /api/local/status answers a request from loopback that carries
an HMAC of the time made with jwt_secret. The secret is never sent, so another
program squatting on the port learns nothing it could use.
"""
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .config import settings

router = APIRouter(prefix="/api", tags=["local"])

PASTE, BROWSER = "paste", "browser"
PROOF_HEADER = "x-cntrl-local"
PROOF_SECONDS = 60
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


# --- one-time tickets ---------------------------------------------------------

def _dir() -> Path:
    return settings.data_dir / "links"


def _ttl() -> int:
    from .pastelogin import TTL_SECONDS
    return TTL_SECONDS


def _live(t: dict) -> bool:
    ttl = _ttl()
    return (0 <= time.monotonic() - t["mono"] < ttl) and (abs(time.time() - t["wall"]) < ttl)


def _read(p: Path) -> dict | None:
    """A ticket file, if it is one we wrote (a plain file of our own user)."""
    try:
        st = p.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        t = json.loads(p.read_text())
        return t if _live(t) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def mint(by: str, kind: str = PASTE) -> str:
    """Leave a ticket that signs in as `by` and return its code. Old tickets go."""
    import secrets
    from .pastelogin import CODE_BYTES
    if kind not in (PASTE, BROWSER):
        raise ValueError(f"unknown link kind {kind!r}")
    d = _dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    for old in d.iterdir():
        if _read(old) is None:
            old.unlink(missing_ok=True)
    code = secrets.token_urlsafe(CODE_BYTES)
    p = d / f"{hashlib.sha256(code.encode()).hexdigest()}.{kind}"
    # written beside and moved in, so the server never reads half a ticket
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"by": by, "mono": time.monotonic(), "wall": time.time()}, f)
    os.replace(tmp, p)
    return code


def take(digest: str, kind: str = PASTE) -> dict | None:
    """Spend the ticket whose code hashes to `digest`: {by, mono, wall}, or None
    for an unknown, expired, spent or other kind's one alike. The unlink is the
    spend; whoever loses that race gets None."""
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or kind not in (PASTE, BROWSER):
        return None
    p = _dir() / f"{digest}.{kind}"
    t = _read(p)
    try:
        p.unlink()
    except OSError:
        return None
    return t


# --- the browser door ---------------------------------------------------------

# Nothing from the request is written into this page: its script reads the code
# from the address, posts it and leaves. replace() keeps it out of the history.
_PAGE = """<!doctype html><meta charset="utf-8"><title>CNTRL: signing in</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<body style="font: 16px system-ui; margin: 20vh auto; max-width: 32em; padding: 0 1em">
<p id="m">Signing in…</p>
<noscript>This page needs JavaScript.</noscript>
<script>
const code = location.hash.slice(1)
history.replaceState(null, '', location.pathname)
fetch('/api/link', {method: 'POST', credentials: 'same-origin',
  headers: {'Content-Type': 'application/json'}, body: JSON.stringify({code})})
  .then(async (r) => {
    if (r.ok) return location.replace('/')
    const d = (await r.json().catch(() => ({}))).detail
    document.getElementById('m').textContent = typeof d === 'string' ? d : 'That did not work.'
  })
  .catch(() => { document.getElementById('m').textContent = 'The server did not answer.' })
</script>
"""
BAD_LINK = ("This sign-in link has expired or was already used. Make a new one on the server: "
            "python -m backend.cli link --browser")


class LinkBody(BaseModel):
    code: str = Field("", max_length=256)


@router.get("/link", include_in_schema=False)
async def link_page():
    return HTMLResponse(_PAGE, headers=_NO_STORE)


@router.post("/link")
async def link_sign_in(body: LinkBody, request: Request, response: Response):
    """Trade a browser link's code for a session, once. Every failure is the same
    401, and misses are throttled with the login codes' own budget."""
    from . import auth, security
    from .db import get_db
    from .devices_api import _charge_miss, _peer
    from .setup_api import _refuse_cross_site
    _refuse_cross_site(request)
    t = take(hashlib.sha256(body.code.encode()).hexdigest(), BROWSER)
    peer = _peer(request)
    db = await get_db()
    try:
        user = None
        if t is not None:
            async with db.execute("SELECT id, username FROM users WHERE username = ?",
                                  (t["by"],)) as cur:
                user = await cur.fetchone()
        if user is None:
            _charge_miss(peer)
            raise HTTPException(status_code=401, detail=BAD_LINK)
        try:
            await security.raise_event(
                db, kind="device_enrolled", severity="info",
                summary=f"a browser signed in as {user['username']} with a one-time link made "
                        f"on the server (from {peer})",
                detail={"username": user["username"], "peer": peer, "minted_at": t["wall"],
                        "agent": request.headers.get("user-agent", "")[:120]})
        except Exception:  # noqa: BLE001 — the audit line must not eat the sign-in
            pass
    finally:
        await db.close()
    auth.set_session_cookie(response, user["id"], user["username"])
    response.headers.update(_NO_STORE)
    return {"ok": True, "username": user["username"]}


# --- asking the running service -------------------------------------------------

def _secret() -> str | None:
    """jwt_secret as the service has it; never created here (no file means the
    service never ran, so there is nobody to ask)."""
    if settings.jwt_secret:
        return settings.jwt_secret
    try:
        return (settings.data_dir / "jwt_secret").read_text().strip() or None
    except OSError:
        return None


def _sign(secret: str, ts: str) -> str:
    return hmac.new(secret.encode(), b"cntrl-local-status:" + ts.encode(), "sha256").hexdigest()


def proof(now: float | None = None) -> str | None:
    secret, ts = _secret(), str(int(time.time() if now is None else now))
    return f"{ts}.{_sign(secret, ts)}" if secret else None


def proof_ok(value: str | None) -> bool:
    ts, _, sig = (value or "").partition(".")
    secret = _secret()
    if not secret or not re.fullmatch(r"[0-9]{1,12}", ts) or not sig.isascii():
        return False
    return (hmac.compare_digest(sig, _sign(secret, ts))
            and abs(time.time() - int(ts)) <= PROOF_SECONDS)


@router.get("/local/status", include_in_schema=False)
async def local_status(request: Request, response: Response):
    """What the doctor cannot see from a shell: where turns would run, as this
    process sees it, and the name it answers to on the LAN."""
    from . import doctor, lan
    from .devices_api import _is_loopback, _peer
    if not _is_loopback(_peer(request)) or not proof_ok(request.headers.get(PROOF_HEADER)):
        raise HTTPException(status_code=404, detail="not found")
    response.headers.update(_NO_STORE)
    return {"turns": await doctor.turn_facts(), "hostname": lan.advertised_hostname()}


def ask_service() -> dict | None:
    """GET /api/local/status from this machine; None when the service is down, too
    old to know the route, or not ours."""
    import httpx
    p = proof()
    if p is None:
        return None
    try:
        # trust_env off: a proxy setting must not carry a loopback call away
        with httpx.Client(timeout=30, trust_env=False) as c:
            r = c.get(f"http://127.0.0.1:{settings.lan_port}/api/local/status",
                      headers={PROOF_HEADER: p})
        d = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    return d if isinstance(d, dict) and isinstance(d.get("turns"), dict) else None


# --- python -m backend.cli link -------------------------------------------------

async def _user(name: str | None) -> str | None:
    """The login to sign in as: the named one, else the first."""
    from .db import get_db, init_db
    await init_db()
    db = await get_db()
    try:
        async with db.execute(
                "SELECT username FROM users WHERE ? IS NULL OR username = ? ORDER BY id LIMIT 1",
                (name, name)) as cur:
            row = await cur.fetchone()
        return row["username"] if row else None
    finally:
        await db.close()


def run(args: list[str]) -> int:
    import argparse
    import asyncio
    from . import lan, setup_api
    from .cli import server_urls

    ap = argparse.ArgumentParser(
        prog="python -m backend.cli link",
        description="A one-time sign-in made on the server machine: a line for `cntrl login`, "
                    "or with --browser an address that opens the web app signed in.")
    ap.add_argument("--browser", action="store_true", help="an address for a browser")
    ap.add_argument("--user", help="sign in as this login (default: the first one)")
    ap.add_argument("--address", help="how the other computer reaches this server, "
                    "host:port or a URL (default: its address on the LAN)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(args)

    user = asyncio.run(_user(a.user))
    if user is None and a.user:
        print(f"link: no login named '{a.user}'", file=sys.stderr)
        return 1
    status = ask_service()
    if status is None:
        from .doctor import unit_name
        print("link: the server is not answering here, so the link will not work until it runs: "
              f"systemctl --user restart {unit_name()}", file=sys.stderr)
    scheme = "https" if settings.cookie_secure else "http"
    ips = lan.lan_ips()
    host = (status or {}).get("hostname") or (ips[0] if ips else "localhost")
    address = (a.address or f"{host}:{settings.lan_port}").strip().rstrip("/")
    if "://" in address:
        scheme, _, address = address.partition("://")
    base = f"{scheme}://{address}"

    if user is None:                    # nobody can sign in yet: the first-run page
        url = setup_api.setup_link(base if a.address else server_urls()[0])
        out = {"kind": "setup", "url": url}
        text = f"No login exists yet. Finish setup in a browser:\n\n{url}\n"
    elif a.browser:
        url = f"{base}/api/link#{mint(user, BROWSER)}"
        out = {"kind": "browser", "url": url, "user": user, "expires_in": _ttl()}
        text = (f"Open this in a browser to sign in as {user}. It works once, for "
                f"{_ttl() // 60} minutes, with full access:\n\n{url}\n")
        if settings.cookie_secure and not a.address:
            text += ("\nThis server expects HTTPS in front of it: make the link with "
                     "--address https://<your address>\n")
    else:
        # as Settings' own line: https is spelled out, http is left implicit, and a
        # .local name comes with the IPs to try when the other computer cannot
        # resolve it
        shown = base if scheme == "https" and a.address else address
        alt = [f"{ip}:{settings.lan_port}" for ip in ips] \
            if not a.address and host.endswith(".local") else []
        line = (f"address={shown} code={mint(user, PASTE)}"
                + (f" alt={','.join(alt)}" if alt else ""))
        out = {"kind": "terminal", "line": line, "address": shown, "user": user,
               "expires_in": _ttl()}
        text = (f"Run `cntrl login` on the other computer and paste this. It works once, for "
                f"{_ttl() // 60} minutes:\n\n{line}\n\nFor a browser: "
                "python -m backend.cli link --browser")
    print(json.dumps(out) if a.json else text)
    return 0
