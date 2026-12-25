"""The terminal's network approvals say and do what the server does: "always allow" and
"deny" write the project's PROFILE list, which every project on that profile shares
(backend/egress.py approve_host, backend/profiles.py); "allow 1 h" stays with the one
project and writes no list (approve_host_once)."""
import json

import httpx
import pytest

from cli_fake import FakeServer, load_client, mounted_name, until

jav3 = load_client("jav3cli_network")
FULL = jav3.SESSION_PREFIX + "jwt"


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))


def profile(id, name, projects, allow=(), deny=(), default=False) -> dict:
    return {"id": id, "name": name, "is_default": default, "default_verdict": "deny",
            "network_off": False, "allow_hosts": list(allow), "deny_hosts": list(deny),
            "secrets": [], "auto_handle": False, "separate_box": False, "box_image": "main",
            "box_mem_mb": None, "box_runtime": "docker", "allow_services": True,
            "allow_package_requests": True, "service_placement": "per_project",
            "projects": list(projects)}


class NetServer(FakeServer):
    """The egress and profile routes, writing where the real server writes."""

    def __init__(self, own=None) -> None:
        super().__init__(projects=["demo", "site", "lab"], full=True)
        self.own = own or {}                 # slug -> (allow, deny) still on the project
        self.profiles = [profile(1, "Default", ["demo", "site"], ["pypi.org"],
                                 ["bad.example"], default=True),
                         profile(2, "Lab", ["lab"], ["lab.example"])]
        self.pending = [
            {"id": 1, "project_slug": "demo", "host": "evil.example", "hit_count": 3,
             "first_seen": "2026-09-25 09:00:00", "last_seen": "2026-09-25 10:00:00",
             "status": "pending"},
            {"id": 2, "project_slug": "__general__", "host": "cdn.example", "hit_count": 1,
             "first_seen": "2026-09-25 09:00:00", "last_seen": "2026-09-25 09:00:00",
             "status": "pending"},
            {"id": 3, "project_slug": "demo", "host": "10.201.0.1", "hit_count": 1,
             "first_seen": "2026-09-25 08:00:00", "last_seen": "2026-09-25 08:00:00",
             "status": "pending", "refused": "that is the CNTRL host itself"}]
        self.events = [
            {"id": 31, "project_slug": "demo", "host": "evil.example", "method": "GET",
             "path": "/", "bytes_out": 9, "bytes_in": 0, "verdict": "deny", "reason": "x",
             "created_at": "2026-09-25 10:01:00"},
            {"id": 32, "project_slug": "lab", "host": "lab.example", "method": "GET",
             "path": "/", "bytes_out": 9, "bytes_in": 0, "verdict": "allow", "reason": "x",
             "created_at": "2026-09-25 10:02:00"},
            {"id": 33, "project_slug": None, "host": "stray.example", "method": "GET",
             "path": "/", "bytes_out": 9, "bytes_in": 0, "verdict": "deny", "reason": "x",
             "created_at": "2026-09-25 10:03:00"}]
        self.writes: list[tuple] = []

    def _profile(self, slug) -> dict:
        return next((p for p in self.profiles if slug in p["projects"]), self.profiles[0])

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        if method != "GET" and path.startswith(("/api/egress", "/api/profiles")):
            self.writes.append((method, path, body))
        if path == "/api/profiles":
            return httpx.Response(200, json={"profiles": self.profiles})
        if path.startswith("/api/profiles/") and method == "PUT":
            p = next(x for x in self.profiles if path.endswith(f"/{x['id']}"))
            p.update(body)
            return httpx.Response(200, json=p)
        if path == "/api/egress/pending":
            return httpx.Response(200, json={"pending": self.pending})
        if path.endswith("/approve") and path.startswith("/api/egress/pending/"):
            slug = (body or {}).get("project") or "demo"
            if (body or {}).get("once"):
                return httpx.Response(200, json={"ok": True, "host": "evil.example",
                                                 "until": "2026-09-25 11:00:00",
                                                 "project": slug})
            p = self._profile(slug)
            return httpx.Response(200, json={"ok": True, "added_to": slug,
                                             "profile": p["name"], "list": f"profile:{p['id']}"})
        if path == "/api/egress/allow":
            p = self._profile(body["project"])
            return httpx.Response(200, json={"ok": True, "added_to": body["project"],
                                             "profile": p["name"]})
        if path.startswith("/api/egress/policy/"):
            slug = path.rsplit("/", 1)[1]
            if method == "PUT":
                self.own[slug] = (body.get("allow"), body.get("deny"))
                return httpx.Response(200, json={"ok": True})
            p, (allow, deny) = self._profile(slug), self.own.get(slug, ([], []))
            return httpx.Response(200, json={
                "slug": slug, "profile": {"id": p["id"], "name": p["name"], "default": "deny",
                                          "network_off": False, "is_default": p["is_default"]},
                "project_allow": allow, "project_deny": deny,
                "effective_allow": allow + p["allow_hosts"],
                "effective_deny": deny + p["deny_hosts"]})
        if path == "/api/egress/summary":
            return httpx.Response(200, json={"allowed": 1, "denied": 2, "waiting": 2})
        if path == "/api/egress/events":
            return httpx.Response(200, json={"events": self.events})
        if path in ("/api/security/runs", "/api/security/events"):
            return httpx.Response(200, json={"runs": [], "events": []})
        return super().handle(request)


def text(w) -> str:
    return str(w.render())


async def page(pilot, app, line, key):
    """Open a Security tab and select row `key` in it."""
    await pilot.pause(0.3)
    app.dispatch(line)
    assert await until(lambda: mounted_name(app.top) == "SecurityPage", lambda: pilot.pause(0.05))
    scr = app.top
    assert await until(lambda: any(e["key"] == key for e in scr.shown())
                       and len(scr.query("SecRow")) == len(scr.shown()),
                       lambda: pilot.pause(0.05)), [e["key"] for e in scr.shown()]
    scr.select_key(key)
    return scr


async def modal(pilot, app, name) -> bool:
    return await until(lambda: mounted_name(app.top) == name, lambda: pilot.pause(0.05))


async def wrote(pilot, srv, *want) -> bool:
    return await until(lambda: want in srv.writes, lambda: pilot.pause(0.05))


def make(**kw):
    srv = NetServer(**kw)
    return srv, jav3.build_tui("http://h:1", FULL, transport=srv.transport())


# --- the waiting list ------------------------------------------------------------------------

async def test_always_allow_names_the_profile_and_who_else_gets_the_host():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        scr = await page(pilot, app, "/security", "p1")
        await pilot.press("y")
        assert await modal(pilot, app, "Confirm")
        said = f"{app.top.question} {app.top.detail}"
        assert "evil.example" in said and "Default" in app.top.question
        assert "every project on" in said and "demo, site" in said
        assert "own allow list" not in said and "unchanged" not in said
        await pilot.press("y")
        assert await wrote(pilot, srv, "POST", "/api/egress/pending/1/approve", None)
        assert await until(lambda: "Default" in scr.status, lambda: pilot.pause(0.05)), scr.status
        assert "added to demo" not in scr.status


async def test_allow_1_h_is_for_the_one_project_and_sends_once():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        scr = await page(pilot, app, "/security", "p1")
        assert "allow 1 h" in text(scr.query_one("#sec-foot"))
        assert "allow 1 h" in text(scr.query_one("#sec-detail"))
        await pilot.press("h")
        assert await modal(pilot, app, "Confirm")
        said = f"{app.top.question} {app.top.detail}"
        assert "1 hour" in said and "Only demo" in said and "every project" not in said
        await pilot.press("n")
        assert await until(lambda: app.top is scr, lambda: pilot.pause(0.05))
        assert srv.writes == []
        await pilot.press("h")
        assert await modal(pilot, app, "Confirm")
        await pilot.press("y")
        assert await wrote(pilot, srv, "POST", "/api/egress/pending/1/approve", {"once": True})


async def test_allow_1_h_for_a_host_with_no_project_asks_which_one():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        await page(pilot, app, "/security", "p2")
        await pilot.press("h")
        assert await modal(pilot, app, "Picker")
        await pilot.press("down", "enter")
        assert await modal(pilot, app, "Confirm")
        assert "site" in app.top.question
        await pilot.press("y")
        assert await wrote(pilot, srv, "POST", "/api/egress/pending/2/approve",
                           {"project": "site", "once": True})


async def test_a_host_no_list_can_open_says_so_and_offers_only_reject():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        scr = await page(pilot, app, "/security", "p3")
        assert "cannot be allowed" in text(scr.query_one("#sec-detail"))
        for key in ("y", "h"):
            await pilot.press(key)
            assert await until(lambda: "CNTRL host itself" in scr.status,
                               lambda: pilot.pause(0.05))
            assert app.top is scr
            scr.status = ""
        assert srv.writes == []


# --- the Network tab ---------------------------------------------------------------------------

async def test_network_allow_names_the_profile_and_deny_writes_its_list():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        scr = await page(pilot, app, "/security network", "e31")
        await pilot.press("y")
        assert await modal(pilot, app, "Confirm")
        said = f"{app.top.question} {app.top.detail}"
        assert "Default" in said and "demo, site" in said and "own allow list" not in said
        await pilot.press("y")
        assert await wrote(pilot, srv, "POST", "/api/egress/allow",
                           {"project": "demo", "host": "evil.example"})
        # deny: a project-only entry would move onto the profile when the server next starts
        # (profiles.migrate_at_startup), so it goes there now and says so
        assert await until(lambda: app.top is scr, lambda: pilot.pause(0.05))
        scr.select_key("e32")
        await pilot.press("n")
        assert await modal(pilot, app, "Confirm")
        said = f"{app.top.question} {app.top.detail}"
        assert "Lab" in said and "every project on" in said
        await pilot.press("y")
        assert await wrote(pilot, srv, "PUT", "/api/profiles/2",
                           {"deny_hosts": ["lab.example"], "service_placement": "per_project",
                            "box_runtime": "docker"})
        assert not any("/policy/" in p for _, p, _ in srv.writes)


async def test_denying_a_host_with_no_project_writes_the_default_profile():
    srv, app = make()                        # that traffic is judged by the default profile only
    async with app.run_test(size=(140, 40)) as pilot:
        await page(pilot, app, "/security network", "e33")
        await pilot.press("n")
        assert await modal(pilot, app, "Confirm")
        assert "Default" in app.top.question
        await pilot.press("y")
        assert await wrote(pilot, srv, "PUT", "/api/profiles/1",
                           {"deny_hosts": ["bad.example", "stray.example"],
                            "service_placement": "per_project", "box_runtime": "docker"})


async def test_allow_1_h_on_network_answers_the_waiting_request():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        scr = await page(pilot, app, "/security network", "e31")
        await pilot.press("h")
        assert await modal(pilot, app, "Confirm")
        assert "1 hour" in app.top.question
        await pilot.press("y")
        assert await wrote(pilot, srv, "POST", "/api/egress/pending/1/approve", {"once": True})
        assert await until(lambda: app.top is scr, lambda: pilot.pause(0.05))
        scr.select_key("e32")                # not waiting: nothing to let through for an hour
        await pilot.press("h")
        assert await until(lambda: "is not waiting" in scr.status, lambda: pilot.pause(0.05))


async def test_editing_a_projects_lists_edits_its_profile():
    srv, app = make(own={"demo": (["old.example"], [])})
    async with app.run_test(size=(140, 40)) as pilot:
        scr = await page(pilot, app, "/security network", "Pdemo")
        d = text(scr.query_one("#sec-detail"))
        assert "Default" in d and "demo, site" in d and "pypi.org" in d and "old.example" in d
        assert "promote" not in d and "promote" not in text(scr.query_one("#sec-foot"))
        await pilot.press("e")
        assert await modal(pilot, app, "Ask")
        assert "Default" in app.top.question and app.top.value == "old.example, pypi.org"
        await pilot.press("end", *", x.org", "enter")
        assert await until(lambda: mounted_name(app.top) == "Ask" and "DENY" in app.top.question,
                           lambda: pilot.pause(0.05))
        await pilot.press("enter")
        assert await modal(pilot, app, "Confirm")
        assert "every project on" in app.top.detail and "demo, site" in app.top.detail
        assert srv.writes == []
        await pilot.press("y")
        assert await wrote(pilot, srv, "PUT", "/api/profiles/1",
                           {"allow_hosts": ["old.example", "pypi.org", "x.org"],
                            "deny_hosts": ["bad.example"], "service_placement": "per_project",
                            "box_runtime": "docker"})
        # the project's own leftover entry is on the profile now, and only there
        assert await wrote(pilot, srv, "PUT", "/api/egress/policy/demo", {"allow": [], "deny": []})
