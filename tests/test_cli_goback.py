"""Escape in the terminal client goes back to exactly where you were: out of a page a key
opened in a tab of its own (ctrl+x v) to the tab, tile, chat and draft before it, out of the
agents page in one step when it opened on Finished by itself, and out of an agent's chat to
the chat it was opened from."""
import httpx
import pytest

from cli_fake import FakeServer, finish, load_client, mounted_name, open_chat, send, wait_for

jav3 = load_client("jav3cli_goback")


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / "cfg" / "cntrl"


NODES = [
    {"id": 10, "parent_id": None, "kind": "orchestrator", "title": "plan", "status": "running",
     "running": True},
    {"id": 11, "parent_id": 10, "kind": "agent", "title": "worker", "status": "done",
     "running": False},
    {"id": 12, "parent_id": 11, "kind": "agent", "title": "helper", "status": "done",
     "running": False}]


class Srv(FakeServer):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.done: list[dict] = []

    def handle(self, request):
        p, q = request.url.path, dict(request.url.params)
        if p == "/api/chat/agents":
            nodes = self.done if q.get("scope") == "finished" else NODES
            return httpx.Response(200, json={"nodes": nodes, "total": len(self.done)})
        return super().handle(request)


def make(**kw):
    srv = Srv(**kw)
    for cid in (7, 10, 11, 12):
        srv.conv_messages[cid] = {"messages": [
            {"id": 1, "role": "user", "content": f"in {cid}", "created_at": "t0"}],
            "running": False, "pending_activity": [], "agent_slug": None}
    return srv, jav3.build_tui("http://h:1", "jvd_x", transport=srv.transport())


def page(app) -> str:
    return mounted_name(app.top) if app.paged else ""


async def to_security(pilot, app):
    await pilot.press("ctrl+x", "v")
    assert await wait_for(lambda: page(app) == "SecurityPage")
    await pilot.pause(0.1)


@pytest.mark.parametrize("key", ["escape", "ctrl+c"])
async def test_security_and_back_is_the_same_chat(key):
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: app.cid == 7)
        app.editor.text = "half a thought"
        chat = app.chat
        await to_security(pilot, app)
        assert len(app.ptabs) == 2
        await pilot.press(key)
        assert await wait_for(lambda: app.focused_chat is chat and not app.paged)
        assert app.cid == 7 and app.editor.text == "half a thought"
        assert await wait_for(lambda: len(app.ptabs) == 1)       # the page's tab is gone
        assert app.focused is app.editor


async def test_back_is_the_tab_and_the_tile_you_were_in():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause(0.3)
        await pilot.press("ctrl+x", "t")
        assert await wait_for(lambda: len(app.ptabs) == 2 and app.ptab_i == 1)
        await pilot.press("ctrl+t")
        assert await wait_for(lambda: len(app.chats) == 2)
        chat = app.focused_chat
        await pilot.press("ctrl+x", "t")                        # one more to the right
        assert await wait_for(lambda: len(app.ptabs) == 3)
        app.switch_tab(1)
        await pilot.pause(0.1)
        assert app.focused_chat is chat
        await to_security(pilot, app)
        assert len(app.ptabs) == 4
        await pilot.press("escape")
        assert await wait_for(lambda: len(app.ptabs) == 3)
        assert app.ptab_i == 1 and app.focused_chat is chat and not app.paged


async def test_a_running_turn_is_still_on_screen_after_security():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await to_security(pilot, app)
        await pilot.press("escape")
        assert await wait_for(lambda: app.cid == 4 and not app.paged)
        assert app.busy and srv.stops == []
        await finish(srv, app)
        assert "ok" in "".join(str(r.source) for r in app.log_view.query("Reply"))


async def test_the_second_ctrl_x_v_jumps_and_comes_back_too():
    """The page is already open in a tab: the key jumps there, and esc returns from it."""
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        chat = app.focused_chat
        await to_security(pilot, app)
        app.switch_tab(0)
        await pilot.pause(0.1)
        await pilot.press("ctrl+x", "t")
        assert await wait_for(lambda: len(app.ptabs) == 3)
        third = app.focused_chat
        await to_security(pilot, app)
        assert len(app.ptabs) == 3 and app.focused_chat not in (chat, third)
        await pilot.press("escape")
        assert await wait_for(lambda: app.focused_chat is third)
        assert await wait_for(lambda: len(app.ptabs) == 2)


async def test_a_page_over_a_chat_that_was_open_already_stays_when_you_come_back():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: app.cid == 7)
        await send(pilot, app, "/security")
        assert await wait_for(lambda: page(app) == "SecurityPage")
        await pilot.press("ctrl+x", "t")
        assert await wait_for(lambda: len(app.ptabs) == 2 and not app.paged)
        here = app.focused_chat
        await to_security(pilot, app)
        assert app.ptab_i == 0 and app.cid == 7
        await pilot.press("escape")
        assert await wait_for(lambda: app.focused_chat is here)
        assert len(app.ptabs) == 2
        app.switch_tab(0)
        await pilot.pause(0.2)
        assert page(app) == "SecurityPage"
        await pilot.press("escape")                             # by hand: that tab's own chat
        assert await wait_for(lambda: not app.paged)
        assert app.ptab_i == 0 and app.cid == 7


async def test_a_message_sent_under_the_page_keeps_its_tab():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        first = app.focused_chat
        await to_security(pilot, app)
        app.command_line("look at these")
        await pilot.press("enter")
        assert await wait_for(lambda: srv.feeds)
        srv.feed.put({"type": "start", "conversation_id": 4})
        assert await wait_for(lambda: app.focused_chat.cid == 4)
        mine = app.focused_chat
        await finish(srv, app)
        if app.paged:
            await pilot.press("ctrl+c")
        assert await wait_for(lambda: not app.paged)
        await pilot.pause(0.2)
        assert len(app.ptabs) == 2 and mine in app.all_chats() and first in app.all_chats()


@pytest.mark.parametrize("key,name", [("c", "VmsPage"), ("g", "AgentsPage")])
async def test_the_other_page_keys_come_back_to_the_chat(key, name):
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: app.cid == 7)
        chat = app.chat
        await pilot.press("ctrl+x", key)
        assert await wait_for(lambda: page(app) == name)
        await pilot.pause(0.2)
        await pilot.press("escape")
        assert await wait_for(lambda: not app.paged)
        assert app.cid == 7 and app.chat is chat and len(app.ptabs) == 1


async def test_esc_leaves_the_agents_page_when_it_opened_on_finished_by_itself():
    srv, app = make()
    srv.done = [{"id": 7, "parent_id": None, "kind": "agent", "title": "seven", "status": "done",
                 "running": False}]
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: app.cid == 7)
        await pilot.press("ctrl+x", "g")
        assert await wait_for(lambda: page(app) == "AgentsPage" and app.top.mode == "finished")
        await pilot.press("left")                               # ← : the active view
        assert await wait_for(lambda: app.top.mode == "active")
        assert app.top.sel == "finished"
        await pilot.press("enter")                              # into it by hand: esc is a step back
        assert await wait_for(lambda: app.top.mode == "finished")
        await pilot.press("escape")
        assert await wait_for(lambda: app.top.mode == "active")
        await pilot.press("escape")
        assert await wait_for(lambda: not app.paged)
        await pilot.press("ctrl+x", "g")
        assert await wait_for(lambda: page(app) == "AgentsPage" and app.top.mode == "finished")
        await pilot.press("escape")
        assert await wait_for(lambda: not app.paged)
        assert app.cid == 7


async def test_esc_in_an_agents_chat_returns_to_the_chat_you_opened_it_from():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: app.cid == 7)
        await app.open_node(NODES[1])
        assert await wait_for(lambda: app.cid == 11)
        await app.open_node(NODES[2])
        assert await wait_for(lambda: app.cid == 12)
        await pilot.press("escape")
        assert await wait_for(lambda: app.cid == 11)
        await pilot.press("escape")
        assert await wait_for(lambda: app.cid == 7)
        assert app.child_of is None and not app.trail


async def test_a_page_tab_is_not_kept_as_an_empty_chat(cfg):
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: app.cid == 7)
        await to_security(pilot, app)
        assert len(app._layout_state()["tabs"]) == 2              # a restart brings it back
        assert len(app._layout_state(pages=False)["tabs"]) == 1   # the next start does not
