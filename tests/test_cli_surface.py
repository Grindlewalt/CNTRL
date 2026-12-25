"""The commands as a person meets them: a short list by group (the contract's core list),
everything else once typed, old names kept; /help on one 80x24 screen from the real
bindings; the ctrl+x menu."""
import httpx
import pytest

from cli_fake import FakeServer, load_client, send, top, wait_for

jav3 = load_client("jav3cli_surface")

CORE = {"Chat": ["new", "sessions", "stop", "retry", "copy", "export"],
        "Agents": ["agents", "plan", "waiting"],
        "Project": ["project", "undo", "history"],
        "Setup": ["model", "mode", "login", "status", "help", "exit"]}
# every name that worked before the list got shorter (base 796f33a) and what it is now
OLD = {"new-panel": "tile", "models": "model", "persona": "agent", "permissions": "mode",
       "perms": "mode", "orchestration": "plan", "orchestrate": "plan", "review": "security",
       "quit": "exit", "theme": "themes", "clear": "new", "providers": "provider",
       "stop-project": "stop-a", "agents-view": "agents", "chat": "work",
       **{n: n for n in ("help new sessions provider project themes temp local rename star "
                         "delete retry resume stop stop-all stop-a copy transcript pull helper "
                         "history undo export screenshot details detach web status editor dnd "
                         "login logout update restart pages exit work agents security vms memory "
                         "settings logs schedules tools artifacts mode model agent").split()}}


@pytest.fixture(autouse=True)
def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))


class Stops(FakeServer):
    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.asked: list[tuple] = []

    def handle(self, request):
        if request.url.path in ("/api/chat/stop-all", "/api/chat/stop-project"):
            import json
            self.asked.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"count": 0})
        return super().handle(request)


def boot(srv=None, token="jvd_x"):
    srv = srv or FakeServer(projects=["alpha"])
    return srv, jav3.build_tui("http://h:1", token, transport=srv.transport())


def notes(app) -> str:
    return " ".join(str(n.render()) for n in app.query("Note"))


# --- the table ---------------------------------------------------------------------------------

def test_the_core_list_is_the_contracts_and_every_command_is_in_a_group_once():
    _, app = boot()
    assert {g: [n for n, _ in core] for g, core, _ in jav3.COMMAND_GROUPS} == CORE
    listed = [n for _, core, rest in jav3.COMMAND_GROUPS for n in [*(c for c, _ in core), *rest]]
    assert len(listed) == len(set(listed))
    assert set(listed) == {n for n, _ in app.unique_commands()}
    shown = [n for n, c in app.unique_commands() if not c.hidden]
    assert shown == [n for names in CORE.values() for n in names]
    assert all(c.short and len(c.short) <= 25 for _, c in app.unique_commands() if not c.hidden)


def test_every_name_from_before_still_runs_its_command():
    _, app = boot()
    for old, now in OLD.items():
        assert app.commands[old] is app.commands[now], old
    assert all(app.commands[n].hidden for n in jav3.WEB_PAGES)


def test_no_leader_key_has_two_meanings():
    _, app = boot()
    seen: dict = {}
    for name, cmd in app.unique_commands():
        if cmd.leader:
            seen.setdefault(cmd.leader, []).append(name)
    assert {k: v for k, v in seen.items() if len(v) > 1} == {"v": ["waiting", "security"]}


# --- the menu and ctrl+p -------------------------------------------------------------------------

async def test_a_bare_slash_lists_the_core_by_group_and_the_way_to_the_rest():
    _, app = boot()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause(0.3)
        await pilot.press("/")
        assert await wait_for(lambda: app.popup_open())
        core = [n for names in CORE.values() for n in names]
        assert app.popup_items == [*(("cmd", n) for n in core), ("line", "/help all")]
        pop = app.chat.popup_list
        rows = [str(pop.get_option_at_index(i).prompt) for i in range(pop.option_count)]
        for group, names in CORE.items():
            assert sum(group in r.split("/")[0] for r in rows) == 1, group
        # the last row runs, like the others
        await pilot.press(*["down"] * (len(rows) - 1), "enter")
        assert await wait_for(lambda: top(app) == "Help")
        assert "/screenshot" in app.screen.text


async def test_the_rest_shows_once_typed_after_the_core():
    _, app = boot()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        await pilot.press("/", "s")
        assert await wait_for(lambda: len(app.popup_items) > 3)
        names = [v for _, v in app.popup_items]
        assert names[:3] == ["sessions", "stop", "status"]
        assert {"star", "security", "screenshot", "stop-all"} <= set(names[3:])
        app.editor.text = "/orch"                       # an old name: under that name
        await pilot.pause(0.1)
        assert app.popup_items == [("cmd", "orchestration")]


async def test_the_palette_is_the_core_then_everything_and_only_ours():
    _, app = boot()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        (palette,) = type(app).COMMANDS                 # no Theme, Quit, Keys of Textual's
        p = palette(app.screen)
        found = [str(h.display) for h in [h async for h in p.discover()]]
        assert found == [*(f"/{n}" for names in CORE.values() for n in names), "/help all"]

        async def best(q):
            hits = sorted([h async for h in p.search(q)], key=lambda h: -h.score)
            return str(hits[0].match_display) if hits else None
        assert await best("/perms") == "/perms"
        assert await best("/screenshot") == "/screenshot"
        assert await best("/mode") == "/mode"


async def test_a_mistyped_command_names_the_nearest():
    _, app = boot()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        app.dispatch("/sesions")
        assert await wait_for(lambda: "did you mean /sessions?" in notes(app))


# --- folded commands -------------------------------------------------------------------------------

async def test_stop_all_and_stop_project_are_words_of_stop():
    srv, app = boot(Stops(projects=["alpha"]))
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        app.dispatch("/stop all")
        assert await wait_for(lambda: srv.asked == [("/api/chat/stop-all", {"dry_run": True})])
        app.dispatch("/stop project alpha")
        assert await wait_for(lambda: srv.asked[1:] == [
            ("/api/chat/stop-project", {"project": "alpha", "dry_run": True})])
        app.dispatch("/stop everything")                # never guessed: it would stop something
        assert await wait_for(lambda: "/stop project [name]" in notes(app))
        assert len(srv.asked) == 2


async def test_new_takes_temp_local_and_agent():
    class Srv(FakeServer):
        def handle(self, request):
            if request.url.path == "/api/chat/options":
                return httpx.Response(200, json={"default": "a/b", "models": [], "projects": [],
                                                 "agents": [{"slug": "coder", "name": "Coder"}]})
            return super().handle(request)
    _, app = boot(Srv())
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        app.focused_chat.cid = 7
        app.dispatch("/new temp")
        assert await wait_for(lambda: app.ephemeral and app.cid is None)
        app.dispatch("/new temp")                       # again: another one, not a toggle
        await pilot.pause(0.2)
        assert app.ephemeral
        app.dispatch("/temp")                           # the switch still is one
        assert await wait_for(lambda: not app.ephemeral)
        app.dispatch("/new local")
        assert await wait_for(lambda: app.local)
        app.dispatch("/new agent coder")
        assert await wait_for(lambda: app.agent == "coder")
        app.focused_chat.cid = 8
        app.dispatch("/new thing")
        assert await wait_for(lambda: "/new agent [name]" in notes(app))
        assert app.cid == 8                             # an unknown word starts nothing


async def test_waiting_opens_security_on_the_waiting_list_whatever_tab_it_was_on():
    _, app = boot(FakeServer(projects=["alpha"], full=True), jav3.SESSION_PREFIX + "jwt")
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause(0.3)
        await send(pilot, app, "/waiting")
        assert await wait_for(lambda: type(app.page).__name__ == "SecurityPage")
        assert app.page.tab == "queue" and app.page.page_title == "Security · Waiting"
        app.dispatch("/security calls")
        assert await wait_for(lambda: app.page.tab == "calls")
        app.dispatch("/waiting")
        assert await wait_for(lambda: app.page.tab == "queue")
        app.dispatch("/security queue")                 # the old word for it
        await pilot.pause(0.2)
        assert app.page.tab == "queue" and len(app.chats) == 1
        app.dispatch("/waiting tile")
        assert await wait_for(lambda: len(app.chats) == 2
                              and type(app.page).__name__ == "SecurityPage")


# --- /help -------------------------------------------------------------------------------------------

async def _open_help(pilot, app, line="/help"):
    app.dispatch(line)
    assert await wait_for(lambda: top(app) == "Help")
    await pilot.pause(0.2)
    return app.screen


async def test_help_is_one_80x24_screen_with_the_keys_and_the_core_commands():
    _, app = boot()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause(0.3)
        scr = await _open_help(pilot, app)
        dlg = scr.query_one("#dialog")
        assert dlg.region.height <= 24 and dlg.max_scroll_y == 0        # nothing below the fold
        screen = app.screen_text()
        for names in CORE.values():
            for name in names:
                assert f"/{name} " in screen, name
                assert app.commands[name].short in screen, name         # not cut or wrapped
        assert "/help all" in screen and "/help <command>" in screen


async def test_the_keys_on_the_card_are_the_real_ones():
    _, app = boot()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        lines = (await _open_help(pilot, app)).text.split("\n\n")[0].splitlines()[1:]
        assert 8 <= len(lines) <= 11
        bound = {k for k, _ in app.active_bindings.items()} | set(app._bindings.key_to_bindings)
        own = {k for k, _ in type(app.editor).KEYS}
        for ln in lines:
            key = ln.split("  ")[0].replace("esc", "escape")
            assert key in own or key in bound, key
        await pilot.press("escape")
        # the prompt's own (Editor._on_key), pressed
        app.set_focus(app.editor)
        mode = app.perm_mode
        await pilot.press("shift+tab")
        assert app.perm_mode != mode
        await pilot.press("a", "ctrl+j", "b")
        assert app.editor.text == "a\nb"
        app.editor.text = ""
        await pilot.press("left")
        assert await wait_for(lambda: app.drawer is not None and app.drawer.kind == "agents")
        await pilot.press("escape")


async def test_help_all_has_every_command_by_group_and_help_command_one():
    _, app = boot()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.3)
        text = (await _open_help(pilot, app, "/help all")).text
        for name, cmd in app.unique_commands():
            assert f"/{name}" in text and cmd.help in text, name
        assert [ln for ln in text.splitlines() if ln in CORE] == list(CORE)
        await pilot.press("escape")
        text = (await _open_help(pilot, app, "/help /stop-all")).text    # with or without the /
        assert "every running turn" in text
        await pilot.press("escape")
        text = (await _open_help(pilot, app, "/help models")).text       # by an old name
        assert text.startswith("/model ") and "/models" in text and "ctrl+x m" in text
        await pilot.press("escape")
        app.dispatch("/help stpo")
        assert await wait_for(lambda: "did you mean /stop?" in notes(app))


# --- ctrl+x -----------------------------------------------------------------------------------------

async def test_the_leader_menu_is_grouped_names_every_key_and_fits():
    _, app = boot()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause(0.3)
        rows = dict(app._leader_rows())
        assert list(rows) == ["Chat", "Agents", "Project", "Setup", "Tiles", "Tabs"]
        assert ("n", "new") in rows["Chat"] and ("v", "waiting") in rows["Agents"]
        keys = {k for title, row in rows.items() if title not in ("Tiles", "Tabs")
                for k, _ in row}
        assert keys == {c.leader for _, c in app.unique_commands() if c.leader} | {"b"}
        await pilot.press("ctrl+x")
        await pilot.pause(0.2)
        status = app.query_one("#status")
        shown = str(app.query_one("#status-left").render()).splitlines()
        assert len(shown) <= 8 and status.region.bottom <= 24
        assert all(len(ln) <= status.size.width for ln in shown)
        await pilot.press("s")
        assert await wait_for(lambda: top(app) == "Help")
        assert app.query_one("#status").size.height == 1


def test_leader_menu_breaks_between_keys():
    rows = jav3.leader_rows([("Chat", [("n", "new"), ("l", "sessions"), ("y", "copy")]),
                             ("Project", [])], multi=True)
    assert [t for t, _ in rows] == ["Chat", "Tiles", "Tabs"]
    lines = jav3.leader_menu(rows[:1], 28)
    assert len(lines) == 2 and lines[1].startswith(" " * 9) and "copy" in lines[1]


async def test_what_people_read_says_tile():
    _, app = boot()
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause(0.3)
        said = [c.help + c.usage + c.short for _, c in app.unique_commands()]
        said.append((await _open_help(pilot, app, "/help all")).text)
        assert not [ln for s in said for ln in s.splitlines()
                    if "panel" in ln.replace("/new-panel", "")]
