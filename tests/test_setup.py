"""First-run setup: a door that exists only while no user does.

Checked here: the status flip, exactly-once creation (including two setups
racing), the session cookie it hands back, the provider step with PR1's
backend.providers both present (faked) and absent, the throttle on a closed
door, and that the same-origin exemption covers /api/setup and nothing else.
"""
import asyncio
import io
import json
import sys
import types

import httpx
import pytest

from backend import auth, setup_api
from backend.auth import COOKIE_NAME, SameOriginMiddleware, user_from_token
from backend.config import settings
from backend.db import get_db, init_db
from backend.main import app

BASE = "http://jav3.lan:8000"
GOOD = {"username": "operator", "password": "correct horse"}


@pytest.fixture(autouse=True)
def _clean():
    auth._failures.clear()
    yield
    auth._failures.clear()


ONLY_SHARED = {"shared": {"available": True, "reason": None},
               "vm": {"available": False, "reason": "no /dev/kvm on this host"},
               "container": {"available": False, "reason": "docker runtime is off"}}
ALL_WHERE = {k: {"available": True, "reason": None} for k in ONLY_SHARED}


@pytest.fixture(autouse=True)
def where(monkeypatch):
    """Where projects can run: shared only, unless a test widens it (no real
    /dev/kvm or docker probe in tests)."""
    opts = {"v": ONLY_SHARED}

    async def fake():
        return opts["v"]
    monkeypatch.setattr(setup_api, "where_options", fake)
    return opts


@pytest.fixture(autouse=True)
def here(monkeypatch):
    """The local model servers running on this machine: none, unless a test adds
    one (no real look at localhost in tests)."""
    found = []

    async def fake():
        return found
    monkeypatch.setattr(setup_api, "local_servers", fake)
    return found


def _tester(monkeypatch, *answers):
    """setup_api.test_provider scripted: each answer is a list of models or the
    detail of a failure; the last one repeats. Returns the calls."""
    left, calls = list(answers), []

    async def fake(pid, api_key="", base_url=""):
        calls.append((pid, api_key, base_url))
        a = left.pop(0) if len(left) > 1 else left[0]
        return {"ok": isinstance(a, list), "detail": "ok" if isinstance(a, list) else a,
                "models_found": a if isinstance(a, list) else []}
    monkeypatch.setattr(setup_api, "test_provider", fake)
    return calls


@pytest.fixture
def no_providers(monkeypatch):
    """PR1 not merged: `from . import providers` fails."""
    monkeypatch.setattr(setup_api, "_providers_mod", lambda: None)


@pytest.fixture
def fake_providers(monkeypatch):
    """PR1's API as the coordinator relayed it: sync list/get/set_key/
    update_*, unknown ids raise ValueError, get_provider model ids bare."""
    calls = []
    rows = {
        "zeta": {"id": "zeta", "label": "Zeta", "kind": "openai",
                 "base_url": "https://api.zeta.test", "needs_key": True},
        "deepseek": {"id": "deepseek", "label": "DeepSeek", "kind": "openai",
                     "base_url": "https://api.example.test", "needs_key": True,
                     "models": [{"id": "flash"}, {"id": "pro"}]},
        "ollama": {"id": "ollama", "label": "Ollama", "kind": "ollama",
                   "base_url": "http://localhost:11434", "needs_key": False,
                   "models": [{"id": "llama"}]},
        "azure": {"id": "azure", "label": "Azure", "kind": "openai",
                  "base_url": "https://{RESOURCE}.example.test", "needs_key": True,
                  "needs_base_url": True},
    }

    def get_provider(pid):
        if pid not in rows:
            raise ValueError(f"unknown provider {pid}")
        return rows[pid]
    mod = types.SimpleNamespace(
        set_key=lambda pid, key: calls.append(("set_key", pid, key)),
        update_provider=lambda pid, **kw: calls.append(("update_provider", pid, kw)),
        update_model=lambda pid, model, **kw: calls.append(("update_model", pid, model, kw)),
        get_provider=get_provider,
        list_providers=lambda: list(rows.values()),
    )
    monkeypatch.setattr(setup_api, "_providers_mod", lambda: mod)
    return calls


@pytest.fixture
async def client(tmp_env):
    await init_db()          # the app lifespan's job; ASGITransport skips it
    t = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=t, base_url=BASE) as c:
        # the operator's page carries the one-time token from the setup link;
        # the token tests below use a bare client (`raw_client`)
        post = c.post

        async def with_token(url, *a, json=None, **kw):
            if json is not None and url.startswith("/api/setup"):
                json = {"token": setup_api.setup_token(), **json}
            return await post(url, *a, json=json, **kw)
        c.post = with_token
        yield c


@pytest.fixture
async def raw_client(tmp_env):
    await init_db()
    t = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=t, base_url=BASE) as c:
        yield c


async def test_setup_needs_the_one_time_token(raw_client, no_providers):
    r = await raw_client.post("/api/setup", json=GOOD)
    assert r.status_code == 403 and "setup?token=" in r.json()["detail"]
    r = await raw_client.post("/api/setup", json={**GOOD, "token": "wrong"})
    assert r.status_code == 403
    r = await raw_client.post("/api/setup/test", json={"provider": "ollama"})
    assert r.status_code == 403
    assert await _count_users() == 0
    tok = setup_api.setup_token()
    assert oct(setup_api._token_path().stat().st_mode & 0o777) == "0o600"
    r = await raw_client.post("/api/setup", json={**GOOD, "token": tok})
    assert r.status_code == 200
    assert not setup_api._token_path().exists()     # the door closed behind it


async def _count_users() -> int:
    db = await get_db()
    try:
        async with db.execute("SELECT COUNT(*) FROM users") as cur:
            return (await cur.fetchone())[0]
    finally:
        await db.close()


async def test_status_flips_once_a_user_exists(client, no_providers):
    assert (await client.get("/api/setup/status")).json() == {"needed": True}
    r = await client.post("/api/setup", json=GOOD)
    assert r.status_code == 200, r.text
    assert (await client.get("/api/setup/status")).json() == {"needed": False}


async def test_setup_creates_the_user_and_logs_in(client, no_providers):
    r = await client.post("/api/setup", json=GOOD)
    assert r.status_code == 200
    assert r.json()["username"] == "operator"
    user = user_from_token(client.cookies.get(COOKIE_NAME))
    assert user and user["username"] == "operator"
    me = await client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["username"] == "operator"
    # and the password actually works on the ordinary front door
    r = await client.post("/api/auth/login", json=GOOD)
    assert r.status_code == 200


async def test_setup_refuses_once_done(client, no_providers):
    assert (await client.post("/api/setup", json=GOOD)).status_code == 200
    r = await client.post("/api/setup", json={"username": "mallory",
                                               "password": "password123"})
    assert r.status_code == 409
    assert (await client.get("/api/setup/providers")).status_code == 409
    r = await client.post("/api/setup/test", json={"provider": "ollama"})
    assert r.status_code == 409
    assert await _count_users() == 1


async def test_two_racing_setups_cannot_both_win(client, no_providers):
    rs = await asyncio.gather(*[
        client.post("/api/setup", json={"username": f"u{i}", "password": "password123"})
        for i in range(4)])
    codes = sorted(r.status_code for r in rs)
    assert codes.count(200) == 1, codes
    assert all(c == 409 for c in codes if c != 200)
    assert await _count_users() == 1


async def test_create_first_user_is_atomic_under_gather(tmp_env):
    await init_db()
    res = await asyncio.gather(
        *[setup_api.create_first_user(f"u{i}", "password123") for i in range(5)],
        return_exceptions=True)
    wins = [r for r in res if isinstance(r, int)]
    losses = [r for r in res if isinstance(r, setup_api.SetupError)]
    assert len(wins) == 1 and len(losses) == 4
    assert all(e.status == 409 for e in losses)


async def test_bad_credentials_are_refused_without_creating(client, no_providers):
    r = await client.post("/api/setup", json={"username": "op", "password": "short"})
    assert r.status_code == 400
    r = await client.post("/api/setup", json={"username": "bad name!",
                                               "password": "password123"})
    assert r.status_code == 400
    assert await _count_users() == 0


async def test_provider_missing_key_is_refused_before_the_user_exists(client, no_providers):
    r = await client.post("/api/setup", json={**GOOD, "provider": "openai"})
    assert r.status_code == 400
    assert await _count_users() == 0, "a bad provider step must not half-finish setup"


async def test_provider_step_without_pr1_stores_the_key_in_secrets(client, no_providers):
    r = await client.post("/api/setup", json={**GOOD, "provider": "deepseek",
                                              "api_key": "sk-test-123456"})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == {"stored_as": "secrets", "default": None}
    stored = json.loads(settings.secrets_path.read_text())
    assert stored["PROVIDER_DEEPSEEK_API_KEY"] == "sk-test-123456"
    assert oct(settings.secrets_path.stat().st_mode & 0o777) == "0o600"


async def test_provider_step_with_pr1_sets_key_enables_and_defaults(client, fake_providers):
    r = await client.post("/api/setup", json={**GOOD, "provider": "deepseek",
                                              "api_key": "sk-abc"})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == {"stored_as": "providers", "default": "deepseek/flash"}
    assert ("set_key", "deepseek", "sk-abc") in fake_providers
    assert ("update_provider", "deepseek",
            {"base_url": None, "enabled": True}) in fake_providers
    assert ("update_model", "deepseek", "flash",
            {"enabled": True, "default": True}) in fake_providers
    assert not settings.secrets_path.exists()


async def test_local_provider_needs_no_key_and_keeps_base_url(client, fake_providers,
                                                              monkeypatch):
    calls = _tester(monkeypatch, ["llama"])
    r = await client.post("/api/setup", json={**GOOD, "provider": "ollama",
                                              "base_url": "http://10.1.2.3:11434"})
    assert r.status_code == 200, r.text
    assert not any(c[0] == "set_key" for c in fake_providers)
    assert ("update_provider", "ollama",
            {"enabled": True, "base_url": "http://10.1.2.3:11434"}) in fake_providers
    assert calls == [("ollama", "", "http://10.1.2.3:11434")]     # asked for its models


async def test_catalogue_uses_pr1_or_falls_back(client, monkeypatch):
    monkeypatch.setattr(setup_api, "_providers_mod", lambda: None)
    ids = [p["id"] for p in (await client.get("/api/setup/providers")).json()["providers"]]
    assert ids == ["deepseek", "openai", "anthropic", "google", "openrouter", "ollama"]
    ollama = [p for p in setup_api.catalogue() if p["id"] == "ollama"][0]
    assert ollama["needs_key"] is False


async def test_catalogue_from_pr1(client, fake_providers):
    rows = (await client.get("/api/setup/providers")).json()["providers"]
    # Popular first (deepseek before ollama), the rest after; no model lists
    assert [p["id"] for p in rows] == ["deepseek", "ollama", "zeta", "azure"]
    assert all("models" not in p for p in rows)
    by = {p["id"]: p for p in rows}
    assert by["ollama"]["needs_key"] is False and by["deepseek"]["needs_key"] is True
    assert by["azure"]["needs_base_url"] is True


async def test_pr1_unknown_id_and_required_base_url(client, fake_providers):
    r = await client.post("/api/setup", json={**GOOD, "provider": "nope", "api_key": "k"})
    assert r.status_code == 400
    r = await client.post("/api/setup", json={**GOOD, "provider": "azure", "api_key": "k"})
    assert r.status_code == 400 and "base URL" in r.json()["detail"]
    assert await _count_users() == 0


async def test_pr1_async_tester_gets_the_candidate_key(client, fake_providers):
    mod = setup_api._providers_mod()
    seen = {}

    async def tester(pid, api_key=None, base_url=None):
        seen.update(pid=pid, key=api_key, base=base_url)
        return {"ok": True, "detail": "ok", "models_found": ["flash", "pro"]}
    mod.test_provider = tester
    r = await client.post("/api/setup/test", json={"provider": "deepseek", "api_key": "sk"})
    assert r.json()["models_found"] == ["flash", "pro"]
    assert seen == {"pid": "deepseek", "key": "sk", "base": None}


async def test_test_route_uses_the_probe(client, no_providers, monkeypatch):
    seen = {}

    async def probe(entry, key, base):
        seen.update(id=entry["id"], key=key, base=base)
        return {"ok": True, "detail": "ok", "models_found": ["a", "b"]}
    monkeypatch.setattr(setup_api, "_probe", probe)
    r = await client.post("/api/setup/test", json={"provider": "openai", "api_key": "k"})
    bare = {"ctx": None, "price_in": None, "price_out": None}
    assert r.json() == {"ok": True, "detail": "ok", "models_found": ["a", "b"],
                        "models": [{"id": "a", "label": "a", **bare},
                                   {"id": "b", "label": "b", **bare}],
                        "recommended": "a", "note": None}
    assert seen == {"id": "openai", "key": "k", "base": ""}
    r = await client.post("/api/setup/test", json={"provider": "nope"})
    assert r.status_code == 400
    r = await client.post("/api/setup/test",
                          json={"provider": "ollama", "base_url": "file:///etc/passwd"})
    assert r.status_code == 400


async def test_probe_parses_openai_and_ollama_shapes(monkeypatch):
    def handler(req: httpx.Request):
        if req.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "llama3:8b"}]})
        if req.headers.get("authorization") != "Bearer good":
            return httpx.Response(401)
        return httpx.Response(200, json={"data": [{"id": "m1"}, {"id": "m2"}]})
    real = httpx.AsyncClient
    monkeypatch.setattr(setup_api.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    oa = {"id": "x", "kind": "openai", "base_url": "https://api.x.test/v1"}
    assert (await setup_api._probe(oa, "good", ""))["models_found"] == ["m1", "m2"]
    bad = await setup_api._probe(oa, "bad", "")
    assert bad["ok"] is False and "refused" in bad["detail"]
    ol = {"id": "ollama", "kind": "ollama", "base_url": "http://localhost:11434"}
    assert (await setup_api._probe(ol, "", ""))["models_found"] == ["llama3:8b"]


async def test_a_closed_door_is_throttled_like_login(client, no_providers, monkeypatch):
    assert (await client.post("/api/setup", json=GOOD)).status_code == 200
    slept = []

    async def fake_sleep(d):
        slept.append(d)
    monkeypatch.setattr(setup_api.asyncio, "sleep", fake_sleep)
    for _ in range(4):
        r = await client.post("/api/setup", json=GOOD)
        assert r.status_code == 409
    assert slept == [0.5, 1.0, 2.0], "first refusal free, then the login ladder"


async def test_cross_site_and_non_json_are_refused(client, no_providers):
    r = await client.post("/api/setup", json=GOOD,
                          headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    r = await client.post("/api/setup", content=json.dumps(GOOD),
                          headers={"content-type": "text/plain"})
    assert r.status_code in (415, 422)   # FastAPI refuses a non-JSON body first
    assert await _count_users() == 0


async def test_stale_cookie_does_not_wedge_setup(client, no_providers):
    """A leftover cookie from an earlier install plus a foreign-looking Origin
    (a reverse proxy name) must not 403 the one-time setup."""
    client.cookies.set(COOKIE_NAME, "stale")
    r = await client.post("/api/setup", json=GOOD,
                          headers={"origin": "https://proxy.example.test"})
    assert r.status_code == 200, r.text


def test_origin_exemption_is_path_exact():
    must = SameOriginMiddleware._must_check

    def scope(path):
        return {"type": "http", "method": "POST", "path": path}
    assert must(scope("/api/setup")) is False
    for p in ("/api/setup/test", "/api/setup/", "/api/setupx", "/api/setup/../chat"):
        assert must(scope(p)) is True, p


# ------------------------------------------------------- model choice ---
# Against the real registry: the wizard used to default to the provider's FIRST
# catalogue model — DeepSeek's deprecated one, Anthropic's priciest.

def _default_elsewhere():
    """Move the global default off deepseek, so deepseek gets a catalogue pick."""
    from backend import providers
    providers.update_provider("openai", enabled=True)
    providers.update_model("openai", "gpt-4.1", default=True)


def test_recommended_keeps_the_global_default_on_its_provider(tmp_env):
    from backend import providers
    dp, dm = providers.split_id(providers.default_model())
    assert dp == "deepseek"
    assert providers.recommended_model("deepseek") == dm


def test_recommended_skips_deprecated_and_toolless(tmp_env):
    from backend import providers
    _default_elsewhere()
    rec = providers.recommended_model("deepseek")
    m = providers.model_info("deepseek", rec)
    assert providers.pickable(m) and not providers.is_deprecated(m)
    assert providers.is_deprecated(providers.model_info("deepseek", "deepseek-v4-flash"))
    assert rec != "deepseek-v4-flash"
    with pytest.raises(providers.ProviderError):
        providers.recommended_model("nope")


async def test_setup_providers_by_id_lists_pickable_models(client):
    from backend import providers
    body = (await client.get("/api/setup/providers", params={"id": "deepseek"})).json()
    assert body["recommended"] == providers.recommended_model("deepseek")
    ids = [m["id"] for m in body["models"]]
    assert body["recommended"] in ids and "deepseek-v4-flash" not in ids
    assert all(not m["label"].lower().endswith("(deprecated)") for m in body["models"])
    assert {"label", "price_in", "price_out", "ctx"} <= set(body["models"][0])
    assert (await client.get("/api/setup/providers",
                             params={"id": "nope"})).status_code == 400
    await client.post("/api/setup", json=GOOD)
    assert (await client.get("/api/setup/providers",
                             params={"id": "deepseek"})).status_code == 409


async def test_setup_without_model_keeps_the_global_default(client):
    from backend import providers
    before = providers.default_model()
    r = await client.post("/api/setup", json={**GOOD, "provider": "deepseek",
                                              "api_key": "sk-test-123456"})
    assert r.status_code == 200, r.text
    assert r.json()["provider"]["default"] == before == providers.default_model()


async def test_setup_honours_an_explicit_model(client):
    from backend import providers
    r = await client.post("/api/setup", json={**GOOD, "provider": "deepseek",
                                              "api_key": "sk-test-123456",
                                              "model": "deepseek-v4-pro"})
    assert r.status_code == 200, r.text
    assert providers.default_model() == "deepseek/deepseek-v4-pro"
    assert "deepseek/deepseek-v4-pro" in {m["id"] for m in providers.enabled_models()}


async def test_setup_unknown_model_is_refused_before_the_user_exists(client):
    r = await client.post("/api/setup", json={**GOOD, "provider": "deepseek",
                                              "api_key": "sk-test-123456",
                                              "model": "no-such-model"})
    assert r.status_code == 400 and "unknown model" in r.json()["detail"]
    r = await client.post("/api/setup", json={**GOOD, "model": "deepseek-v4-pro"})
    assert r.status_code == 400
    assert await _count_users() == 0


# ------------------------------------------------------------------- CLI ---

def _run_cli(monkeypatch, argv, stdin_text, tty=False):
    from backend import cli
    monkeypatch.setattr(sys, "argv", ["backend.cli", *argv])
    stdin = io.StringIO(stdin_text)
    stdin.isatty = lambda: tty
    monkeypatch.setattr(sys, "stdin", stdin)
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    code = 0
    try:
        cli.main()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue()


def test_cli_setup_non_interactive(tmp_env, monkeypatch, no_providers):
    code, out = _run_cli(monkeypatch, [
        "setup", "--username", "op", "--password-stdin",
        "--provider", "deepseek", "--api-key-stdin", "--no-test"],
        "password123\nsk-cli-999999\n")
    assert code == 0, out
    assert "open" in out.lower() and f":{settings.lan_port}/" in out
    assert asyncio.run(_count_users()) == 1
    stored = json.loads(settings.secrets_path.read_text())
    assert stored["PROVIDER_DEEPSEEK_API_KEY"] == "sk-cli-999999"
    # idempotent: a second run refuses
    code, out = _run_cli(monkeypatch, ["setup", "--username", "op2",
                                       "--password-stdin"], "password123\n")
    assert code != 0
    assert asyncio.run(_count_users()) == 1


def test_cli_setup_status(tmp_env, monkeypatch, no_providers):
    code, out = _run_cli(monkeypatch, ["setup", "--status"], "")
    assert code == 0 and out.splitlines()[0] == "needed"
    assert out.splitlines()[1].startswith("http://")
    assert "/setup?token=" + setup_api.setup_token() in out
    asyncio.run(setup_api.create_first_user("op", "password123"))
    code, out = _run_cli(monkeypatch, ["setup", "--status"], "")
    assert code == 1 and out.splitlines()[0] == "done"


def test_cli_setup_add_user(tmp_env, monkeypatch, no_providers):
    asyncio.run(init_db())
    asyncio.run(setup_api.create_first_user("op", "password123"))
    code, out = _run_cli(monkeypatch, ["setup", "--add-user", "--username", "second",
                                       "--password-stdin"], "password456\n")
    assert code == 0, out
    assert asyncio.run(_count_users()) == 2


def test_cli_setup_interactive_menu(tmp_env, monkeypatch, no_providers):
    """The whole first run over fed stdin is three answers: a user name, provider
    6 (ollama, no key; it is asked for its models) and the model. (Anything else
    it asked would hit the end of stdin and exit.)"""
    from backend import cli
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "password123")
    _tester(monkeypatch, ["qwen3:8b", "llama3:8b"])
    code, out = _run_cli(monkeypatch, ["setup"], "op\n6\n2\n", tty=True)
    assert code == 0, out
    assert "1) DeepSeek" in out and "6) Ollama" in out
    assert "1) qwen3:8b  (default)" in out and "2) llama3:8b" in out
    assert asyncio.run(_count_users()) == 1
    # the rest is said in two lines, not asked
    assert "default profile created: Default: network off for every agent until CNTRL_VM_EGRESS=1" in out
    assert "setup --profile-only" in out


def test_cli_setup_interactive_skip_provider(tmp_env, monkeypatch, no_providers):
    from backend import cli
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "password123")
    code, out = _run_cli(monkeypatch, ["setup"], "op\n0\n\n\n\n", tty=True)
    assert code == 0, out
    assert not settings.secrets_path.exists()


def test_cli_setup_model_flag(tmp_env, monkeypatch):
    from backend import providers
    code, out = _run_cli(monkeypatch, [
        "setup", "--username", "op", "--password-stdin", "--provider", "deepseek",
        "--api-key-stdin", "--no-test", "--model", "deepseek-v4-pro"],
        "password123\nsk-cli-999999\n")
    assert code == 0, out
    assert providers.default_model() == "deepseek/deepseek-v4-pro"


def test_cli_setup_unknown_model_flag_creates_nothing(tmp_env, monkeypatch):
    code, _ = _run_cli(monkeypatch, [
        "setup", "--username", "op", "--password-stdin", "--provider", "deepseek",
        "--api-key-stdin", "--no-test", "--model", "no-such-model"],
        "password123\nsk-cli-999999\n")
    assert code != 0
    assert asyncio.run(_count_users()) == 0


def test_cli_setup_interactive_model_menu(tmp_env, monkeypatch):
    """Recommended first; Enter takes it; the list stays short."""
    from backend import cli, providers
    _default_elsewhere()
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "password123")
    cat = setup_api.catalogue()
    n = next(i for i, p in enumerate(cat, 1) if p["id"] == "anthropic")
    rec = providers.recommended_model("anthropic")
    # the provider lists all it has; the menu is what an agent can use of that
    _tester(monkeypatch, [m["id"] for m in providers.get_provider("anthropic")["models"]])
    code, out = _run_cli(monkeypatch, ["setup"], f"op\n{n}\n\n", tty=True)
    assert code == 0, out
    menu = [ln for ln in out.splitlines() if ln.startswith("   ") and ") " in ln
            and "per Mtok" in ln]
    assert 2 <= len(menu) <= cli.MODEL_MENU_MAX
    assert menu[0].startswith("   1) ") and "(default)" in menu[0]
    assert providers.default_model() == f"anthropic/{rec}"


# ------------------------------------------------------- the profile step ---

async def _default():
    from backend import profiles
    db = await get_db()
    try:
        p = await profiles.current_default(db)
        async with db.execute("SELECT COUNT(*) FROM security_profiles") as cur:
            n = (await cur.fetchone())[0]
        return (None if p is None else {"name": p["name"],
                                        **profiles.setup_choices(p)}), n
    finally:
        await db.close()


SAFE = {"network": "ask", "placement": "shared", "services": True, "packages": True}


def test_cli_setup_non_interactive_creates_the_safe_default(tmp_env, monkeypatch,
                                                            no_providers):
    code, out = _run_cli(monkeypatch, ["setup", "--username", "op", "--password-stdin",
                                       "--provider", "none"], "password123\n")
    assert code == 0, out
    assert "default profile created" in out
    assert asyncio.run(_default()) == ({"name": "Default", **SAFE}, 1)


def test_cli_setup_flags_set_the_profile(tmp_env, monkeypatch, no_providers, where):
    where["v"] = ALL_WHERE
    code, out = _run_cli(monkeypatch, [
        "setup", "--username", "op", "--password-stdin", "--provider", "none",
        "--network", "off", "--placement", "container", "--services", "--packages"],
        "password123\n")
    assert code == 0, out
    assert asyncio.run(_default()) == ({"name": "Default", "network": "off",
                                        "placement": "container", "services": True,
                                        "packages": True}, 1)


def test_cli_setup_refuses_a_placement_this_host_cannot_run(tmp_env, monkeypatch,
                                                            no_providers):
    code, out = _run_cli(monkeypatch, ["setup", "--username", "op", "--password-stdin",
                                       "--provider", "none", "--placement", "vm"],
                         "password123\n")
    assert code != 0
    assert asyncio.run(_count_users()) == 0              # nothing half-done
    assert asyncio.run(_default()) == (None, 0)


def test_cli_setup_keeps_an_existing_default(tmp_env, monkeypatch, no_providers):
    asyncio.run(init_db())
    asyncio.run(setup_api.apply_profile({"network": "off"}))
    code, out = _run_cli(monkeypatch, ["setup", "--username", "op", "--password-stdin",
                                       "--provider", "none", "--yes"], "password123\n")
    assert code == 0, out
    assert "default profile: Default: network no network" in out and "kept" in out
    assert asyncio.run(_default())[0]["network"] == "off"


def test_cli_profile_only_changes_it_after_setup(tmp_env, monkeypatch, no_providers):
    code, out = _run_cli(monkeypatch, ["setup", "--username", "op", "--password-stdin",
                                       "--provider", "none"], "password123\n")
    assert code == 0, out
    code, out = _run_cli(monkeypatch, ["setup", "--profile-only", "--network", "allow",
                                       "--yes"], "")
    assert code == 0, out
    assert "default profile changed" in out
    assert asyncio.run(_default()) == ({"name": "Default", **SAFE, "network": "allow"}, 1)


def test_cli_setup_interactive_profile_answers(tmp_env, monkeypatch, no_providers, where):
    from backend import cli
    where["v"] = {**ONLY_SHARED, "vm": {"available": True, "reason": None}}
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "password123")
    # the first run asks for a user name and a provider (skipped), nothing else
    code, out = _run_cli(monkeypatch, ["setup"], "op\n0\n", tty=True)
    assert code == 0, out
    assert asyncio.run(_default()) == ({"name": "Default", **SAFE}, 1)
    # --profile-only asks: network 2 (allow), placement 2 (own VM), services
    # yes, packages no
    code, out = _run_cli(monkeypatch, ["setup", "--profile-only"], "2\n2\ny\nn\n", tty=True)
    assert code == 0, out
    assert "own container" not in out                    # docker is not offered
    assert asyncio.run(_default()) == ({"name": "Default", "network": "allow",
                                        "placement": "vm", "services": True,
                                        "packages": False}, 1)


async def test_web_profile_options_and_safe_default(client, no_providers):
    r = await client.get("/api/setup/profile")
    assert r.status_code == 200
    body = r.json()
    assert body["current"] is None and body["defaults"] == SAFE
    assert body["options"]["vm"]["available"] is False
    r = await client.post("/api/setup", json=GOOD)
    assert r.status_code == 200, r.text
    assert r.json()["profile"]["action"] == "created"
    assert await _default() == ({"name": "Default", **SAFE}, 1)
    assert (await client.get("/api/setup/profile")).status_code == 409   # door closed


async def test_web_setup_sets_the_chosen_profile(client, no_providers, where):
    where["v"] = ALL_WHERE
    r = await client.post("/api/setup", json={**GOOD, "profile": {
        "network": "off", "placement": "vm", "services": True, "packages": False}})
    assert r.status_code == 200, r.text
    assert await _default() == ({"name": "Default", "network": "off", "placement": "vm",
                                 "services": True, "packages": False}, 1)


async def test_web_setup_refuses_bad_profile_before_the_user(client, no_providers):
    r = await client.post("/api/setup", json={**GOOD, "profile": {"placement": "container"}})
    assert r.status_code == 400 and "container" in r.json()["detail"]
    r = await client.post("/api/setup", json={**GOOD, "profile": {"network": "maybe"}})
    assert r.status_code == 400
    assert await _count_users() == 0 and await _default() == (None, 0)


async def test_web_setup_keeps_an_existing_default_unless_asked(client, no_providers):
    await setup_api.apply_profile({"network": "off"})     # e.g. created on first use
    state = (await client.get("/api/setup/profile")).json()
    assert state["current"]["choices"]["network"] == "off"
    assert "no network" in state["current"]["summary"]
    r = await client.post("/api/setup", json={**GOOD, "profile": {"network": "allow"}})
    assert r.json()["profile"]["action"] == "kept"
    assert (await _default())[0]["network"] == "off"


async def test_web_setup_change_profile_rewrites_the_default(client, no_providers):
    await setup_api.apply_profile({"network": "off"})
    r = await client.post("/api/setup", json={**GOOD, "change_profile": True,
                                              "profile": {"network": "allow"}})
    assert r.json()["profile"]["action"] == "changed"
    assert await _default() == ({"name": "Default", **SAFE, "network": "allow"}, 1)


_real_where_options = setup_api.where_options      # the autouse `where` fixture fakes it


async def test_own_vm_and_container_are_not_offered_while_boxes_are_off(monkeypatch):
    from backend.vm import boxes
    monkeypatch.setattr(boxes, "enabled", lambda: False)
    opts = await _real_where_options()
    assert opts["shared"]["available"]
    for k in ("vm", "container"):
        assert not opts[k]["available"] and "boxes are off" in opts[k]["reason"]


# ----------------------------------------------- one default, for everybody ---

def _docker_only(monkeypatch):
    """Docker boxes on, no KVM (the operator's server)."""
    import os
    from backend.vm import docker_runtime
    real = os.path.exists
    monkeypatch.setattr(os.path, "exists", lambda p: False if p == "/dev/kvm" else real(p))
    monkeypatch.setattr(settings, "docker_enabled", True)
    monkeypatch.setattr(settings, "vm_boxes_enabled", True)

    async def down(*, refresh=False):
        return {"available": False, "reason": "docker daemon unavailable: permission denied"}
    monkeypatch.setattr(docker_runtime, "availability", down)
    monkeypatch.setattr(setup_api, "where_options", _real_where_options)


def test_docker_only_host_defaults_to_containers(tmp_env, monkeypatch, no_providers):
    """It saved "shared", a KVM guest, on a host without KVM: nothing could run."""
    _docker_only(monkeypatch)
    code, out = _run_cli(monkeypatch, ["setup", "--username", "op", "--password-stdin",
                                       "--provider", "none"], "password123\n")
    assert code == 0, out
    assert asyncio.run(_default()) == ({"name": "Default", **SAFE,
                                        "placement": "container"}, 1)
    code, out = _run_cli(monkeypatch, ["setup", "--profile-only", "--placement", "shared",
                                       "--yes"], "")
    assert code != 0


async def test_docker_only_host_shows_the_shared_box_as_unavailable(client, monkeypatch,
                                                                    no_providers):
    _docker_only(monkeypatch)
    body = (await client.get("/api/setup/profile")).json()
    assert body["defaults"]["placement"] == "container"
    assert body["options"]["container"]["available"] is True
    assert body["options"]["shared"]["available"] is False
    assert "/dev/kvm" in body["options"]["shared"]["reason"]
    assert "its own container" in body["defaults_summary"]


async def test_first_use_default_is_setups_default(tmp_env, monkeypatch):
    """Setup skipped: the profile the first use creates is the same one."""
    from backend import profiles
    _docker_only(monkeypatch)
    await init_db()
    db = await get_db()
    try:
        p = await profiles.default(db)
    finally:
        await db.close()
    assert profiles.setup_choices(p) == profiles.default_choices()
    assert p["separate_box"] and p["box_runtime"] == "docker"


def test_profile_only_keeps_the_other_answers(tmp_env, monkeypatch, no_providers):
    """The doctor's one-command fix changes where projects run and nothing else."""
    asyncio.run(init_db())
    asyncio.run(setup_api.apply_profile({"network": "off", "services": False}))
    _docker_only(monkeypatch)
    code, out = _run_cli(monkeypatch, ["setup", "--profile-only", "--placement", "container",
                                       "--yes"], "")
    assert code == 0, out
    assert asyncio.run(_default())[0] == {"name": "Default", "network": "off",
                                          "placement": "container", "services": False,
                                          "packages": True}


def test_no_services_flag(tmp_env, monkeypatch, no_providers):
    code, out = _run_cli(monkeypatch, ["setup", "--username", "op", "--password-stdin",
                                       "--no-services"], "password123\n")
    assert code == 0, out
    assert asyncio.run(_default())[0] == {"name": "Default", **SAFE, "services": False}


# --------------------------------------------- key first, then real models ---

OLLAMA = {"id": "ollama", "label": "Ollama (local)", "base_url": "http://localhost:11434"}


def _tty(monkeypatch, *keys):
    """The hidden prompts: the password twice, then each key."""
    from backend import cli
    left = ["password123", "password123", *keys]
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": left.pop(0))


def test_cli_local_server_is_offered_first_with_its_own_models(tmp_env, monkeypatch, here):
    """No menu appeared and no default was stored: the catalogue lists no models
    for Ollama, and the server's default stayed on deepseek without a key."""
    from backend import providers
    here.append({**OLLAMA, "models": ["qwen3:8b", "llama3:8b"]})
    _tester(monkeypatch, ["nomic-embed-text:latest", "qwen3:8b", "llama3:8b"])
    _tty(monkeypatch)
    code, out = _run_cli(monkeypatch, ["setup"], "op\n1\n2\n", tty=True)
    assert code == 0, out
    assert "1) Ollama (local): running on this machine, 2 models" in out
    assert "weak agents" in out and "embed" not in out
    assert providers.default_model() == "ollama/llama3:8b"
    assert out.count("Ollama (local)") == 1             # not listed twice


def test_cli_local_server_without_models_says_how_to_get_one(tmp_env, monkeypatch, here):
    from backend import providers
    here.append({**OLLAMA, "models": []})
    _tester(monkeypatch, [], ["qwen3:8b"])
    _tty(monkeypatch)
    # Enter = look again, after `ollama pull` in another terminal
    code, out = _run_cli(monkeypatch, ["setup"], "op\n1\n\n", tty=True)
    assert code == 0, out
    assert "no model yet" in out and "ollama pull qwen3:8b" in out
    assert providers.default_model() == "ollama/qwen3:8b"


def test_cli_scripted_ollama_takes_its_first_model_or_stops(tmp_env, monkeypatch):
    from backend import providers
    argv = ["setup", "--username", "op", "--password-stdin", "--provider", "ollama"]
    _tester(monkeypatch, [])
    code, out = _run_cli(monkeypatch, argv, "password123\n")
    assert code != 0 and asyncio.run(_count_users()) == 0
    _tester(monkeypatch, ["llama3:8b"])
    code, out = _run_cli(monkeypatch, argv, "password123\n")
    assert code == 0, out
    assert providers.default_model() == "ollama/llama3:8b"


def test_cli_scripted_cloud_default_is_a_model_it_really_has(tmp_env, monkeypatch):
    from backend import providers
    _tester(monkeypatch, ["deepseek-v4-pro"])
    code, out = _run_cli(monkeypatch, [
        "setup", "--username", "op", "--password-stdin", "--provider", "deepseek",
        "--api-key-stdin"], "password123\nsk-cli-999999\n")
    assert code == 0, out
    assert providers.default_model() == "deepseek/deepseek-v4-pro"


def test_cli_refused_key_is_asked_again(tmp_env, monkeypatch):
    from backend import providers
    calls = _tester(monkeypatch, "Key rejected (401)", ["deepseek-v4-pro"])
    _tty(monkeypatch, "sk-wrong", "sk-right")
    n = [p["id"] for p in setup_api.catalogue()].index("deepseek") + 1
    code, out = _run_cli(monkeypatch, ["setup"], f"op\n{n}\n\n", tty=True)
    assert code == 0, out
    assert "Key rejected" in out
    assert [c[1] for c in calls] == ["sk-wrong", "sk-right"]
    # only one model really there: nothing to ask, and it beats the catalogue's pick
    assert providers.default_model() == "deepseek/deepseek-v4-pro"
    assert json.loads(settings.secrets_path.read_text())["PROVIDER_DEEPSEEK_API_KEY"] \
        == "sk-right"


def test_cli_back_from_a_failed_key_to_the_menu(tmp_env, monkeypatch):
    _tester(monkeypatch, "Key rejected (401)")
    _tty(monkeypatch, "sk-wrong")
    code, out = _run_cli(monkeypatch, ["setup"], "op\nxai\nb\n0\n", tty=True)
    assert code == 0, out
    assert not settings.secrets_path.exists() and asyncio.run(_count_users()) == 1


async def test_web_local_server_gets_its_own_model_as_default(client, monkeypatch):
    from backend import providers
    _tester(monkeypatch, [])
    r = await client.post("/api/setup", json={**GOOD, "provider": "ollama"})
    assert r.status_code == 400 and "ollama pull" in r.json()["detail"]
    _tester(monkeypatch, "Can't reach localhost (ConnectError)")
    r = await client.post("/api/setup", json={**GOOD, "provider": "ollama"})
    assert r.status_code == 400 and "did not answer" in r.json()["detail"]
    assert await _count_users() == 0
    _tester(monkeypatch, ["bge-m3:latest", "llama3:8b"])
    r = await client.post("/api/setup", json={**GOOD, "provider": "ollama"})
    assert r.status_code == 200, r.text
    assert r.json()["provider"]["default"] == "ollama/llama3:8b" == providers.default_model()


async def test_web_test_lists_what_the_provider_really_has(client, monkeypatch):
    """A cloud's listing is cut to the catalogue's usable models; the pick is one of them."""
    from backend import providers
    _default_elsewhere()
    have = [m["id"] for m in providers.get_provider("deepseek")["models"]
            if providers.pickable(m)][-1]
    _tester(monkeypatch, ["text-embedding-9", have, "something-new"])
    r = await client.post("/api/setup/test", json={"provider": "deepseek", "api_key": "k"})
    assert [m["id"] for m in r.json()["models"]] == [have]
    assert r.json()["recommended"] == have and r.json()["note"] is None
    _tester(monkeypatch, ["llama3:8b"])
    r = await client.post("/api/setup/test", json={"provider": "ollama"})
    assert r.json()["recommended"] == "llama3:8b" and "weak agents" in r.json()["note"]


async def test_web_local_servers_need_the_token(raw_client, here):
    here.append({**OLLAMA, "models": ["llama3:8b"]})
    assert (await raw_client.post("/api/setup/local", json={})).status_code == 403
    r = await raw_client.post("/api/setup/local", json={"token": setup_api.setup_token()})
    assert r.json()["local"] == here and "weak agents" in r.json()["note"]


_real_local_servers = setup_api.local_servers      # the autouse `here` fixture fakes it


async def test_local_servers_keeps_those_that_answer(tmp_env, monkeypatch):
    async def tester(pid, api_key="", base_url=""):
        if pid == "lmstudio":
            await asyncio.sleep(30)                  # something slow on that port
        return {"ok": pid == "ollama", "detail": "", "models_found": ["llama3:8b", "bge-m3"]}
    monkeypatch.setattr(setup_api, "test_provider", tester)
    monkeypatch.setattr(setup_api, "_LOCAL_PROBE_SECONDS", 0.05)
    assert await _real_local_servers() == [
        {"id": "ollama", "label": "Ollama (local)", "base_url": "http://localhost:11434",
         "models": ["llama3:8b"]}]
