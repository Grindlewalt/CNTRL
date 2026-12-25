"""Working in the terminal client while a turn runs: /new (ctrl+n), /sessions, /model and
/project no longer wait for it. The turn goes on at the server; what was typed for it stays
with its chat, what is typed while another chat opens goes to that one, and nothing of the
turn left behind shows in the chat that took its place."""
import asyncio
import json

import httpx
import pytest

from cli_fake import FakeServer, finish, load_client, open_chat, send, top, wait_for

jav3 = load_client("jav3cli_midturn")


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / "cfg" / "cntrl"


class Srv(FakeServer):
    """The base fake with chats to open, agents, and answers a test can hold back:
    `hold` maps the end of a path to an asyncio.Event the answer waits for."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.nodes: list[dict] = []
        self.hold: dict[str, asyncio.Event] = {}
        self.message_status = 200
        self.lost: set[int] = set()          # chats whose messages answer 500

    def transport(self):
        async def slow(request):
            for end, ev in list(self.hold.items()):
                if request.url.path.endswith(end):
                    self.calls.append(("HELD", request.url.path))
                    await ev.wait()
            return self.handle(request)
        return httpx.MockTransport(slow)

    def handle(self, request):
        p = request.url.path
        if p == "/api/conversations" and request.method == "GET":
            return httpx.Response(200, json={"conversations": [
                {"id": i, "summary": f"chat {i}", "started_at": "2026-09-20 10:00:00"}
                for i in self.conv_messages]})
        if p == "/api/chat/options":
            return httpx.Response(200, json={
                "default": "x/flash", "active_project": None, "agents": [],
                "models": [{"id": m, "label": m} for m in ("x/flash", "x/other")],
                "projects": [{"slug": s, "name": s} for s in self.projects]})
        if p == "/api/chat/agents":
            return httpx.Response(200, json={"nodes": self.nodes, "total": 0})
        if p.endswith("/messages") and int(p.split("/")[3]) in self.lost:
            return httpx.Response(500, json={"detail": "broken"})
        if p.endswith("/message") and self.message_status != 200:
            self.calls.append((request.method, p))
            return httpx.Response(self.message_status, json={"detail": "no turn"})
        return super().handle(request)

    def held(self, end: str) -> bool:
        return any(m == "HELD" and p.endswith(end) for m, p in self.calls)


def said(cid: int, *texts: str, running: bool = False) -> dict:
    """/messages of a chat: `texts` are the user's and the agent's by turns."""
    return {"messages": [{"id": i, "role": "assistant" if i % 2 else "user", "content": t,
                          "created_at": "t0"} for i, t in enumerate(texts)],
            "running": running, "pending_activity": [], "agent_slug": None}


def make(srv=None, **kw):
    srv = srv or Srv(**kw)
    return srv, jav3.build_tui("http://h:1", "jvd_x", transport=srv.transport())


def log(app) -> str:
    """What the chat on screen shows: the user's lines and the replies."""
    return "\n".join([str(w.render()) for w in app.log_view.query("UserMsg")]
                     + [str(w.source) for w in app.log_view.query("Reply")])


def told(app) -> str:
    return "\n".join(str(n.message) for n in app._notifications)


async def leave_with(pilot, app, how: str) -> None:
    if how == "ctrl+n":
        await pilot.press("ctrl+n")
    else:
        await send(pilot, app, how)


# -- /new ----------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["/new", "ctrl+n"])
async def test_a_new_chat_leaves_the_turn_running(how):
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        old = srv.feed
        old.put({"type": "token", "text": "old words"})
        await leave_with(pilot, app, how)
        assert await wait_for(lambda: app.cid is None and not app.busy)
        assert await wait_for(lambda: bool(app.query("Home")))
        assert srv.stops == [] and len(app.ptabs) == 1          # nothing was interrupted
        old.put({"type": "token", "text": " and more"}, {"type": "final", "content": "late",
                                                         "conversation_id": 4})
        await pilot.pause(0.3)
        assert app.cid is None and "late" not in log(app) and "old words" not in log(app)
        # the next message starts a chat of its own, and its turn is the one on screen
        await send(pilot, app, "second")
        assert await wait_for(lambda: len(srv.posts) == 2)
        assert srv.posts[1]["message"] == "second" and srv.posts[1]["conversation_id"] is None
        srv.feed.put({"type": "start", "conversation_id": 9})
        assert await wait_for(lambda: app.cid == 9)
        await finish(srv, app, 9)
        assert app.cid == 9 and "go" not in log(app).split("\n")


async def test_new_right_after_enter_waits_for_the_message_to_arrive():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "go")
        assert await wait_for(lambda: srv.feeds)              # posted, no `start` yet
        await send(pilot, app, "/new")
        await pilot.pause(0.2)
        assert app.busy
        srv.running = [4]                                     # it goes on at the server
        srv.feed.put({"type": "start", "conversation_id": 4})
        assert await wait_for(lambda: not app.busy and app.cid is None)
        assert len(app.ptabs) == 1 and app.left[4]


async def test_new_before_the_server_named_the_chat_opens_a_tab(monkeypatch):
    """Without an id nobody could find the turn again: it stays on screen in its tab."""
    monkeypatch.setattr(jav3, "LEAVE_WAIT_S", 0.2)
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "go")
        assert await wait_for(lambda: srv.feeds)
        first = app.chat
        await send(pilot, app, "/new")
        assert await wait_for(lambda: len(app.ptabs) == 2)
        assert await wait_for(lambda: app.focused_chat is not first and not app.busy)
        assert first.busy and "tab 1" in told(app)
        await send(pilot, app, "other")
        assert await wait_for(lambda: len(srv.posts) == 2)
        srv.feeds[0].put({"type": "start", "conversation_id": 4})
        srv.feeds[1].put({"type": "start", "conversation_id": 9})
        assert await wait_for(lambda: first.cid == 4 and app.cid == 9)
        await finish(srv, app, 9)
        srv.feeds[0].put({"type": "final", "content": "ok", "conversation_id": 4})
        srv.feeds[0].close()
        assert await wait_for(lambda: not first.busy)


async def test_a_temporary_chat_is_not_lost_to_new():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/temp")
        assert await wait_for(lambda: app.ephemeral)
        await send(pilot, app, "go")
        assert await wait_for(lambda: srv.feeds)
        srv.feed.put({"type": "start", "conversation_id": None})
        first = app.chat
        app.editor.text = "half a thought"
        await pilot.press("ctrl+n")
        assert await wait_for(lambda: len(app.ptabs) == 2 and app.focused_chat is not first)
        assert first.busy and "temporary" in told(app)
        assert app.editor.text == "half a thought"           # the draft came along
        assert first.editor.text == ""
        srv.feeds[0].put({"type": "final", "content": "ok"})
        srv.feeds[0].close()
        assert await wait_for(lambda: not first.busy)


async def test_two_new_chats_in_a_row_are_one():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await pilot.press("ctrl+n", "ctrl+n")
        assert await wait_for(lambda: not app.busy and app.cid is None and app.moving is None)
        assert len(app.ptabs) == 1 and len(app.query("Home")) == 1
        await send(pilot, app, "next")
        assert await wait_for(lambda: len(srv.posts) == 2)
        srv.feed.put({"type": "start", "conversation_id": 9})
        await finish(srv, app, 9)


async def test_the_other_tile_keeps_its_turn():
    srv, app = make()
    async with app.run_test(size=(140, 40)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        first = app.chat
        await pilot.press("ctrl+t")
        assert await wait_for(lambda: len(app.chats) == 2 and app.focused_chat is not first)
        await send(pilot, app, "two")
        assert await wait_for(lambda: len(srv.feeds) == 2)
        srv.feeds[1].put({"type": "start", "conversation_id": 5})
        assert await wait_for(lambda: app.cid == 5)
        await send(pilot, app, "/new")
        assert await wait_for(lambda: app.cid is None and not app.busy)
        srv.feeds[0].put({"type": "token", "text": "still here"})
        await pilot.pause(0.3)
        assert first.busy and first.cid == 4
        srv.feeds[0].put({"type": "final", "content": "still here", "conversation_id": 4})
        srv.feeds[0].close()
        assert await wait_for(lambda: not first.busy)
        with app.in_chat(first):
            assert "still here" in log(app)
        assert "still here" not in log(app)


# -- what was typed ------------------------------------------------------------------------

async def test_a_message_the_ended_turn_refused_stays_with_its_chat():
    """The race: a message is on its way to the running turn when the view leaves, and the
    turn has ended (409). It must not become a message of the new chat."""
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        srv.hold["/api/chat/4/message"], srv.message_status = asyncio.Event(), 409
        await send(pilot, app, "also do this")
        assert await wait_for(lambda: srv.held("/4/message"))
        await send(pilot, app, "/new")
        assert await wait_for(lambda: app.cid is None and not app.busy)
        srv.hold.pop("/api/chat/4/message").set()
        assert await wait_for(lambda: 4 in app.left and app.left[4]["queue"] == ["also do this"])
        await pilot.pause(0.2)
        assert len(srv.posts) == 1 and app.editor.text == "" and not app.queue
        # back in chat 4, whose turn ended: it is in the prompt
        srv.conv_messages[4] = said(4, "go", "done")
        await send(pilot, app, "/sessions 4")
        assert await wait_for(lambda: app.cid == 4 and app.editor.text == "also do this")
        assert 4 not in app.left


async def test_a_message_the_agent_has_not_read_waits_again_when_the_chat_is_reopened():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await send(pilot, app, "read me later")
        assert await wait_for(lambda: len(app.pending) == 1 and app.pending[0].taken)
        srv.running = [4]
        srv.conv_messages[4] = said(4, "go", running=True)
        await send(pilot, app, "/new")
        assert await wait_for(lambda: app.cid is None and not app.busy)
        assert not app.pending and "read me later" not in log(app)
        await send(pilot, app, "/sessions 4")
        assert await wait_for(lambda: app.cid == 4 and app.busy)
        assert await wait_for(lambda: [w.text for w in app.pending] == ["read me later"])
        assert len(srv.messages) == 1                       # not posted a second time
        feed = srv.streams[4][-1]
        feed.put({"type": "final", "content": "ok", "conversation_id": 4,
                  "undelivered": ["read me later"]})
        feed.close()
        assert await wait_for(lambda: not app.busy or len(srv.posts) == 2)


async def test_back_in_the_chat_before_its_message_was_refused():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        srv.hold["/api/chat/4/message"], srv.message_status = asyncio.Event(), 409
        await send(pilot, app, "also do this")
        assert await wait_for(lambda: srv.held("/4/message"))
        srv.conv_messages[4] = said(4, "go", "done")
        await send(pilot, app, "/new")
        assert await wait_for(lambda: app.cid is None and not app.busy)
        await send(pilot, app, "/sessions 4")
        assert await wait_for(lambda: app.cid == 4 and "done" in log(app))
        srv.hold.pop("/api/chat/4/message").set()
        assert await wait_for(lambda: app.editor.text == "also do this")
        assert len(srv.posts) == 1 and 4 not in app.left


async def test_messages_typed_while_another_chat_opens_are_for_that_chat():
    srv, app = make()
    srv.conv_messages[7] = said(7, "hi", "hello")
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        srv.hold["/7/messages"] = asyncio.Event()
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: srv.held("/7/messages"))
        await send(pilot, app, "for seven")
        await pilot.pause(0.2)
        assert srv.messages == [] and len(srv.posts) == 1       # neither the old turn nor a new one
        srv.hold.pop("/7/messages").set()
        assert await wait_for(lambda: len(srv.posts) == 2)
        assert srv.posts[1]["conversation_id"] == 7 and srv.posts[1]["message"] == "for seven"
        srv.feed.put({"type": "start", "conversation_id": 7})
        await finish(srv, app, 7)


async def test_a_chat_that_cannot_be_opened_leaves_you_where_you_are():
    srv, app = make()
    srv.conv_messages[7], srv.lost = said(7, "hi"), {7}
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        srv.hold["/7/messages"] = asyncio.Event()
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: srv.held("/7/messages"))
        await send(pilot, app, "for seven")
        srv.hold.pop("/7/messages").set()
        assert await wait_for(lambda: app.editor.text == "for seven")     # back, not sent anywhere
        assert app.cid == 4 and app.busy and srv.messages == [] and len(srv.posts) == 1
        app.editor.text = ""
        await finish(srv, app)


async def test_a_late_answer_about_the_old_chat_does_not_name_the_new_one():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        gate = srv.hold["/4/info"] = asyncio.Event()
        app.run_worker(app.refresh_info(), group="t")
        assert await wait_for(lambda: srv.held("/4/info"))
        await send(pilot, app, "/new")
        assert await wait_for(lambda: app.cid is None and not app.busy)
        gate.set()
        await pilot.pause(0.3)
        assert app.info is None and app.title_text is None


# -- a chat left says when it is done --------------------------------------------------------

async def test_a_chat_left_running_says_when_it_ended_without_reading_your_message():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await send(pilot, app, "one more thing")
        assert await wait_for(lambda: app.pending and app.pending[0].taken)
        srv.running = [4]
        await send(pilot, app, "/new")
        assert await wait_for(lambda: app.cid is None and not app.busy)
        srv.conv_messages[4], srv.running = said(4, "go", "done"), []
        app.sb["at"]["agents"] = -1e9
        assert await wait_for(lambda: any("without reading" in n[2] for n in app.notices))
        await pilot.pause(0.3)
        assert sum(n.ref == ("cid", 4) for n in app.notices) == 1       # once
        await send(pilot, app, "/sessions 4")
        assert await wait_for(lambda: app.editor.text == "one more thing")


# -- /model --------------------------------------------------------------------------------

async def test_a_model_picked_mid_turn_counts_from_the_next_message():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await send(pilot, app, "/model")
        assert await wait_for(lambda: top(app) == "Picker")
        await pilot.press("escape")
        await send(pilot, app, "/model x/other")
        assert await wait_for(lambda: app.model == "x/other")
        assert "from your next message" in told(app) and app.busy and app.cid == 4
        await finish(srv, app)
        await send(pilot, app, "again")
        assert await wait_for(lambda: len(srv.posts) == 2)
        assert srv.posts[1]["model"] == "x/other" and srv.posts[1]["conversation_id"] == 4
        srv.feed.put({"type": "start", "conversation_id": 4})
        await finish(srv, app)


async def test_a_model_picked_for_one_chat_does_not_follow_to_the_next():
    srv, app = make()
    srv.conv_messages[7] = said(7, "hi", "hello")
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await send(pilot, app, "/model x/other")
        assert await wait_for(lambda: app.model == "x/other")
        await send(pilot, app, "/sessions 7")
        assert await wait_for(lambda: app.cid == 7)
        assert app.model is None


# -- /project --------------------------------------------------------------------------------

async def test_project_mid_turn_starts_a_chat_there():
    srv, app = make(projects=["site", "homelab"])
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await send(pilot, app, "/project site")
        assert await wait_for(lambda: app.cid is None and app.project == "site")
        assert not app.busy and srv.patches == [] and srv.stops == []
        assert "a new chat in site" in told(app)
        await send(pilot, app, "hello")
        assert await wait_for(lambda: len(srv.posts) == 2)
        assert srv.posts[1]["project"] == "site" and srv.posts[1]["conversation_id"] is None
        srv.feed.put({"type": "start", "conversation_id": 9})
        await finish(srv, app, 9)


async def test_project_with_messages_starts_a_chat_and_move_moves_this_one():
    srv, app = make(projects=["site", "homelab"])
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        await finish(srv, app)
        assert app.cid == 4
        await send(pilot, app, "/project move homelab")
        assert await wait_for(lambda: srv.patches)
        assert app.cid == 4 and "homelab" in json.dumps(srv.patches[0])
        await send(pilot, app, "/project site")
        assert await wait_for(lambda: app.cid is None and app.project == "site")
        assert len(srv.patches) == 1                            # chat 4 was not touched again


async def test_project_in_a_blank_chat_pins_it():
    srv, app = make(projects=["site"])
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/project site")
        assert await wait_for(lambda: app.project == "site")
        assert srv.patches == [] and "new chat" not in told(app)


async def test_the_project_picker_can_move_the_chat():
    srv, app = make(projects=["site", "homelab"])
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        await finish(srv, app)
        await send(pilot, app, "/project")
        assert await wait_for(lambda: top(app) == "Picker")
        hint = str(app.screen.query_one("#dialog-hint").render())
        assert "new chat" in hint and "ctrl+r move this chat there" in hint
        ol = app.screen.query_one("#choices")
        ol.highlighted = next(i for i in range(ol.option_count)
                              if ol.get_option_at_index(i).id == "homelab")
        await pilot.press("ctrl+r")
        assert await wait_for(lambda: srv.patches)
        assert app.cid == 4 and "homelab" in json.dumps(srv.patches[0])


async def test_project_move_alone_asks_where_to():
    srv, app = make(projects=["site", "homelab"])
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        await finish(srv, app)
        await send(pilot, app, "/project move")
        assert await wait_for(lambda: top(app) == "Picker")
        assert "moves this chat" in str(app.screen.query_one("#dialog-hint").render())
        ol = app.screen.query_one("#choices")
        ol.highlighted = next(i for i in range(ol.option_count)
                              if ol.get_option_at_index(i).id == "site")
        await pilot.press("enter")
        assert await wait_for(lambda: srv.patches)
        assert app.cid == 4 and "site" in json.dumps(srv.patches[0])


# -- /new temp, /new local and the rest are one move too ------------------------------------

async def test_a_temporary_chat_mid_turn_leaves_the_running_one_as_it_was():
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        srv.running = [4]                                     # it goes on at the server
        await send(pilot, app, "/new temp")
        assert await wait_for(lambda: app.ephemeral and app.cid is None and not app.busy)
        assert len(app.ptabs) == 1 and app.left[4] and srv.stops == []


async def test_a_message_typed_before_the_new_chat_is_there_is_sent_the_way_it_was_asked_for():
    """The race: /new temp right after enter waits for the turn's id, and what is typed in
    that moment is for the temporary chat. Sent as an ordinary one it would be saved."""
    srv, app = make(projects=["site"])
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "go")
        assert await wait_for(lambda: srv.feeds)              # no `start` yet
        await send(pilot, app, "/new temp")
        assert await wait_for(lambda: app.moving is not None)
        await send(pilot, app, "a secret")
        await pilot.pause(0.1)
        assert len(srv.posts) == 1
        srv.feed.put({"type": "start", "conversation_id": 4})
        assert await wait_for(lambda: len(srv.posts) == 2)
        assert srv.posts[1]["message"] == "a secret" and srv.posts[1].get("ephemeral") is True
        srv.feeds[1].put({"type": "start", "conversation_id": None},
                         {"type": "final", "content": "ok"})
        srv.feeds[1].close()
        assert await wait_for(lambda: not app.busy)


# -- what still waits -----------------------------------------------------------------------

@pytest.mark.parametrize("cmd", ["/retry", "/undo", "/delete", "/temp", "/local", "/login",
                                 "/logout"])
async def test_what_would_pull_the_chat_from_under_the_turn_still_waits(cmd):
    srv, app = make()
    async with app.run_test(size=(100, 30)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        await send(pilot, app, cmd)
        assert await wait_for(lambda: "waits for the turn" in told(app))
        assert app.busy and app.cid == 4 and top(app) not in ("Picker", "Login", "Confirm")
        await finish(srv, app)
