"""The terminal client's status row says what waits for the operator, the key that goes there,
and how many runs go on elsewhere, at 80 columns too. It rides on the feed and the tick the
sidebar had already: one count every quarter of a minute, sooner when something ended or was
answered."""
import httpx
import pytest

from cli_fake import (FakeServer, ask, finish, load_client, open_chat, send, top, wait_for)

jav3 = load_client("jav3cli_status")


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))


def node(cid, status="running", **kw):
    return {"id": cid, "parent_id": None, "kind": "agent", "title": f"n{cid}", "status": status,
            "running": status == "running", **kw}


class Srv(FakeServer):
    """`waiting` None: a server without /api/notifications (the base fake answers 404)."""

    def __init__(self, nodes=(), waiting=None, **kw):
        super().__init__(**kw)
        self.nodes, self.waiting, self.queries = list(nodes), waiting, []

    def handle(self, request):
        p = request.url.path
        if p == "/api/chat/agents" and self.nodes is not None:
            self.calls.append(("GET", p))
            self.queries.append(dict(request.url.params))
            return httpx.Response(200, json={"nodes": self.nodes, "total": 0})
        if p == "/api/notifications" and self.waiting is not None:
            self.calls.append(("GET", p))
            return httpx.Response(200, json={"count": sum(self.waiting.values()),
                                             "waiting": self.waiting, "items": []})
        return super().handle(request)

    def asked(self, path: str) -> int:
        return sum(p == path for _, p in self.calls)


def make(full=False, **kw):
    srv = Srv(full=full, **kw)
    cred = "session:jwt" if full else "jvd_x"
    return srv, jav3.build_tui("http://h:1", cred, transport=srv.transport())


def right(app) -> str:
    return str(app.query_one("#status-right").render())


def row(app) -> str:
    return str(app.query_one("#status-left").render()) + "  " + right(app)


def fits(app) -> bool:
    bar = app.query_one("#status")
    return (bar.region.height == 1
            and app.query_one("#status-right").region.right <= bar.region.right
            and app.query_one("#status-left").region.right
            <= app.query_one("#status-right").region.x)


@pytest.mark.parametrize("width", [80, 120])
async def test_what_waits_and_what_runs_with_a_full_login(width):
    srv, app = make(full=True, nodes=[node(1), node(2), node(3, "needs_you")],
                    waiting={"asks": 1, "git": 2, "alerts": 0})
    async with app.run_test(size=(width, 24)) as pilot:
        assert await wait_for(lambda: "3 waiting · ctrl+x v" in right(app))
        assert "2 running" in right(app)
        assert fits(app), row(app)
        assert "enter send" in row(app)
        # the key does go there
        await pilot.press("ctrl+x", "v")
        assert await wait_for(lambda: app.paged and top(app) != "Login")


async def test_only_questions_wait_the_key_is_the_agents_page():
    srv, app = make(full=True, nodes=[node(3, "needs_you", needs="which one?")],
                    waiting={"asks": 1, "git": 0})
    async with app.run_test(size=(80, 24)):
        assert await wait_for(lambda: "1 waiting · ctrl+x g" in right(app))


async def test_a_chat_only_login_counts_the_agents_that_need_someone():
    srv, app = make(nodes=[node(1), node(3, "needs_you", needs="which one?")])
    async with app.run_test(size=(80, 24)):
        assert await wait_for(lambda: "1 waiting · ctrl+x g" in right(app))
        assert "1 running" in right(app) and fits(app)
        assert srv.asked("/api/notifications") == 0            # it could not read it
        assert srv.queries[0] == {"scope": "active", "chats": "1"}     # plain chats wait too


async def test_nothing_waits_or_runs_the_row_is_as_it_was():
    srv, app = make(full=True, waiting={"asks": 0, "git": 0})
    async with app.run_test(size=(120, 24)) as pilot:
        assert await wait_for(lambda: srv.asked("/api/notifications") >= 1)
        await pilot.pause(0.3)
        assert "waiting" not in right(app) and "running" not in right(app)
        assert "ctrl+x leader" in right(app)


async def test_a_server_without_the_routes_shows_no_counts():
    srv, app = make(full=True)
    srv.nodes = None
    async with app.run_test(size=(80, 24)) as pilot:
        assert await wait_for(lambda: srv.asked("/api/chat/agents") >= 1)
        await pilot.pause(1.0)
        assert "waiting" not in right(app) and "running" not in right(app)
        assert srv.asked("/api/chat/agents") == 1              # not asked again and again


async def test_the_chat_on_screen_is_not_counted_and_the_row_fits_while_it_works():
    srv, app = make(nodes=[node(1), node(4)])
    async with app.run_test(size=(80, 24)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        assert await wait_for(lambda: "1 running" in right(app))
        assert "working" in row(app) and fits(app)
        await finish(srv, app)


async def test_one_count_a_quarter_of_a_minute_and_sooner_once_something_was_answered():
    srv, app = make(nodes=[node(4, "needs_you")])
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4 and "1 waiting" in right(app))
        await pilot.pause(0.5)
        n = srv.asked("/api/chat/agents")
        await pilot.pause(2.0)
        assert srv.asked("/api/chat/agents") == n              # quiet meanwhile
        srv.feed.put(ask("a1", 4))
        assert await wait_for(lambda: top(app) == "AskDialog" or len(app.screen_stack) > 1)
        await pilot.pause(0.6)                                 # past the "you just opened" pause
        srv.nodes = [node(4)]
        await pilot.press("enter")
        assert await wait_for(lambda: srv.answers)
        srv.feed.put({"type": "ask_done", "id": "a1", "conversation_id": 4})
        assert await wait_for(lambda: "waiting" not in right(app))
        await finish(srv, app)


async def test_the_counts_do_not_need_the_sidebar_and_reach_it():
    srv, app = make(nodes=[node(4), node(6, parent_id=4, title="physics")])
    async with app.run_test(size=(130, 40)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        app.sidebar_pref = False
        app.refresh_chrome()
        app.sb["at"]["agents"] = -1e9
        n = srv.asked("/api/chat/agents")
        assert await wait_for(lambda: srv.asked("/api/chat/agents") > n)
        assert await wait_for(lambda: "1 running" in right(app))
        app.sidebar_pref = True
        app.refresh_chrome()
        assert await wait_for(lambda: "running" in str(app.query_one("#sb-agents").render()))
        await finish(srv, app)
