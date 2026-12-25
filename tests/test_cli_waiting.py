"""The waiting list shows why an agent asks, in its own short words (`agent_summary`,
backend/reqsummary.py), as the agent's words: they are not the server's and not markup."""
import httpx
import pytest

from cli_fake import FakeServer, load_client, mounted_name, until

jav3 = load_client("jav3cli_waiting")

AT = "2026-09-25 09:00:00"
SAID = "adds [b]the login page[/b] the operator asked for"
ROWS = {
    "/api/projects/demo/git/requests": ("requests", {
        "id": 1, "kind": "commit", "message": "Login page", "paths": "[]"}),
    "/api/services": ("services", {"id": 2, "name": "web", "project_slug": "demo",
                                   "description": "the site"}),
    "/api/packages": ("packages", {"id": 3, "manager": "npm", "package": "zod",
                                   "project_slug": "demo", "reason": "validation"}),
    "/api/environments": ("environments", {"id": 4, "name": "ml", "from_variant": "main",
                                           "project_slug": "demo", "reason": "cuda"}),
    "/api/skill-requests": ("requests", {"id": 5, "source": "github.com/a/b",
                                         "project_slug": "demo", "reason": "pdf"}),
    "/api/pages/requests": ("items", {"id": 6, "name": "report", "project": "demo",
                                      "path": "out", "files": []}),
}
KEYS = {"gdemo:1", "v2", "pk3", "ev4", "sk5", "pg6"}


@pytest.fixture(autouse=True)
def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))


class Waiting(FakeServer):
    def __init__(self, said) -> None:
        super().__init__(projects=["demo"], full=True)
        self.said = said

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in ROWS and request.method == "GET":
            key, row = ROWS[path]
            return httpx.Response(200, json={key: [
                {"status": "pending", "created_at": AT, "agent_summary": self.said, **row}]})
        if path in ("/api/security/runs", "/api/security/events", "/api/egress/pending"):
            return httpx.Response(200, json={"runs": [], "events": [], "pending": []})
        if path == "/api/memory/held-journal":
            return httpx.Response(200, json={"items": []})
        return super().handle(request)


async def _open(pilot, app):
    await pilot.pause(0.3)
    app.dispatch("/waiting")
    assert await until(lambda: mounted_name(app.top) == "SecurityPage", lambda: pilot.pause(0.05))
    scr = app.top
    assert await until(lambda: {e["key"] for e in scr.shown()} == KEYS
                       and len(scr.query("SecRow")) == len(KEYS), lambda: pilot.pause(0.05)), \
        [e["key"] for e in scr.shown()]
    return scr


async def test_every_request_shows_the_agents_own_reason():
    app = jav3.build_tui("http://h:1", jav3.SESSION_PREFIX + "jwt",
                         transport=Waiting(SAID).transport())
    async with app.run_test(size=(200, 40)) as pilot:
        scr = await _open(pilot, app)
        for row in scr.query("SecRow"):
            assert SAID in str(row.render())                        # its brackets are text
        for key in sorted(KEYS):
            scr.select_key(key)
            await pilot.pause(0.05)
            d = str(scr.query_one("#sec-detail").render())
            assert "the agent says:" in d and SAID in d, key
            assert d.index("reject") < d.index("the agent says:")    # the keys stay on top


async def test_without_one_the_rows_are_as_before():
    app = jav3.build_tui("http://h:1", jav3.SESSION_PREFIX + "jwt",
                         transport=Waiting(None).transport())
    async with app.run_test(size=(200, 40)) as pilot:
        scr = await _open(pilot, app)
        scr.select_key("pk3")
        await pilot.pause(0.05)
        d = str(scr.query_one("#sec-detail").render())
        assert "the agent says" not in d and "reason: validation" in d
