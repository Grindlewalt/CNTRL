"""The terminal client's first minutes: no login yet, so the home screen stays and the login
opens over it with the server filled in (install.sh leaves its address in the config dir);
user name, password, done, or the line from the web app pasted into any field. Afterwards the
home screen is back with what to do next. And what install.sh tells its user."""
import json
import os
import shutil
import stat
import subprocess

import httpx
import pytest
from client_paths import CLI_INSTALL

from cli_fake import FakeServer, load_client, send, top, wait_for

jav3 = load_client("jav3cli_firstrun")


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / "cfg" / "cntrl"


class Srv(FakeServer):
    """A FakeServer that logs in: the password is "pw", the code "K7"."""

    def __init__(self, **kw):
        super().__init__(full=True, **kw)
        self.logins: list = []
        self.good = {"session:sess", "jvd_new"}

    def handle(self, request):
        p = request.url.path
        if p == "/api/auth/login":
            body = json.loads(request.content)
            self.logins.append((str(request.url.copy_with(path="/")), body))
            if body.get("password") != "pw":
                return httpx.Response(401, json={"detail": "invalid credentials"})
            return httpx.Response(200, json={"token": "sess", "username": body["username"]},
                                  headers={"set-cookie": "jarvis_token=sess; Path=/"})
        if p == "/api/devices/login":
            self.logins.append((str(request.url.copy_with(path="/")), json.loads(request.content)))
            return httpx.Response(200, json={"token": "jvd_new", "name": "laptop",
                                             "scope": "chat"})
        if p in ("/api/auth/me", "/api/devices/whoami") and (
                "revoked" in request.headers.get("authorization", "")):
            return httpx.Response(401, json={"detail": "revoked"})
        return super().handle(request)


@pytest.fixture
def make(monkeypatch):
    def go(base="", token=None, **kw):
        srv = Srv()
        real = httpx.Client
        monkeypatch.setattr(jav3.httpx, "Client",
                            lambda **k: real(transport=httpx.MockTransport(srv.handle), **k))
        return srv, jav3.build_tui(base, token, transport=srv.transport(), **kw)
    return go


def installed_from(cfg, address: str) -> None:
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "server").write_text(address + "\n")


def field(app, name: str):
    return app.screen.query_one(f"#login-{name}")


def says(app) -> str:
    note = app.screen.query_one("#login-note")
    return str(note.render()) if note.display else ""


def home(app) -> str:
    return str(app.query_one("#home-hints").render())


async def opened(app) -> bool:
    return await wait_for(lambda: top(app) == "Login")


# -- the first run ---------------------------------------------------------------------------

async def test_the_first_run_is_a_name_and_a_password(cfg, make):
    installed_from(cfg, "http://10.0.0.82:8000")
    srv, app = make()
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        assert app.query("Home") and not app.query("Note")       # the home screen is behind it
        assert "not logged in" in home(app) and "http://10.0.0.82:8000" in home(app)
        assert field(app, "address").value == "http://10.0.0.82:8000"
        assert app.focused is field(app, "user")                 # the first one to fill in
        assert field(app, "password").password is True
        assert "plain http" in says(app) and "\n" not in says(app)      # one line, no extra step
        await pilot.press(*"op", "enter")
        assert app.focused is field(app, "password")
        await pilot.press(*"pw", "enter")
        assert await wait_for(lambda: app.logged_in is True and top(app) != "Login")
        assert srv.logins == [("http://10.0.0.82:8000/", {"username": "op", "password": "pw"})]
        assert jav3.load_credentials()["session"] == "sess"
        # the home screen is back, with three or four things to do and who you are
        assert await wait_for(lambda: app.query("Home") and "op @" in home(app))
        assert "/help" in home(app) and "ctrl+x v" in home(app) and "/login" not in home(app)
        tips = [ln for ln in home(app).split("\n\n", 1)[1].splitlines() if ln.strip()]
        assert 3 <= len(tips) <= 4
        assert app.query_one("#home-hints").region.bottom <= 24
        assert app.focused is app.editor


async def test_no_address_known_starts_at_the_address(make):
    srv, app = make()
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        assert app.focused is field(app, "address") and says(app) == ""
        await pilot.press(*"127.0.0.1:8000")
        assert says(app) == ""                                   # this machine: nothing to warn of
        await pilot.press("enter", *"op", "enter", *"pw", "enter")
        assert await wait_for(lambda: app.logged_in is True)
        assert srv.logins[0][0].startswith("http://127.0.0.1:8000")


async def test_the_line_from_the_web_app_goes_in_any_field(cfg, make):
    from textual import events
    installed_from(cfg, "http://10.0.0.82:8000")
    srv, app = make()
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        name = field(app, "user")
        name.post_message(events.Paste("address=10.0.0.5:8000 code=K7\n"))
        assert await wait_for(lambda: "code=K7" in name.value)
        await pilot.pause(0.1)
        assert name.password is True                              # a code is not shown
        assert "line from the web app" in says(app)
        await pilot.press("enter")
        assert await wait_for(lambda: app.logged_in is True and top(app) != "Login")
        (where, body), = srv.logins
        assert where.startswith("http://10.0.0.5:8000") and body["code"] == "K7"
        assert app.token == "jvd_new"


async def test_a_wrong_password_keeps_the_form_and_what_was_typed(cfg, make):
    installed_from(cfg, "http://10.0.0.82:8000")
    srv, app = make()
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        await pilot.press(*"op", "enter", *"no", "enter")
        assert await wait_for(lambda: srv.logins and top(app) == "Login" and says(app)
                              and "plain http" != says(app))
        assert await wait_for(lambda: len(says(app).splitlines()) == 2)     # why, and plain http
        assert field(app, "user").value == "op" and field(app, "password").value == ""
        assert app.focused is field(app, "password")
        await pilot.press(*"pw", "enter")
        assert await wait_for(lambda: app.logged_in is True)


async def test_not_now_leaves_the_home_screen_and_a_message_waits_for_the_login(cfg, make):
    installed_from(cfg, "http://10.0.0.82:8000")
    srv, app = make()
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        await pilot.press("escape")
        assert await wait_for(lambda: top(app) != "Login")
        assert app.query("Home") and "/login" in home(app)
        await send(pilot, app, "what is running?")
        assert await opened(app)
        assert srv.posts == [] and app.editor.text == "what is running?"      # not lost, not sent
        await pilot.press(*"op", "enter", *"pw", "enter")
        assert await wait_for(lambda: app.logged_in is True and top(app) != "Login")
        await pilot.pause(0.2)
        assert srv.posts == [] and app.editor.text == "what is running?"
        await pilot.press("enter")
        assert await wait_for(lambda: len(srv.posts) == 1)
        srv.feed.put({"type": "start", "conversation_id": 4},
                     {"type": "final", "content": "ok", "conversation_id": 4})
        srv.feed.close()
        assert await wait_for(lambda: not app.busy)


async def test_a_refused_login_says_so_on_the_form(make):
    srv, app = make("http://h:1", "jvd_revoked")
    async with app.run_test(size=(80, 24)):
        assert await opened(app)
        assert "refused" in says(app) and field(app, "address").value == "http://h:1"


async def test_a_server_that_does_not_answer_is_not_a_missing_login(make):
    srv, app = make("http://h:1", "jvd_x")
    srv.down = True
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause(0.6)
        assert app.logged_in is not False and top(app) != "Login"


async def test_what_the_client_was_started_with_opens_after_the_login(cfg, make):
    installed_from(cfg, "http://10.0.0.82:8000")
    srv, app = make(resume=7)
    srv.conv_messages[7] = {"messages": [{"id": 1, "role": "user", "content": "hi",
                                          "created_at": "t0"}],
                            "running": False, "pending_activity": [], "agent_slug": None}
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        await pilot.press(*"op", "enter", *"pw", "enter")
        assert await wait_for(lambda: app.cid == 7)
        assert not app.query("Home")


# -- plain http ------------------------------------------------------------------------------

@pytest.mark.parametrize("address,risk", [
    ("", ""), ("https://box.example.com", ""), ("localhost:8000", ""), ("127.0.0.1:8000", ""),
    ("[::1]:8000", ""), ("10.0.0.82:8000", "lan"), ("192.168.1.4", "lan"),
    ("172.20.0.3:8000", "lan"), ("100.101.102.103:8000", "lan"), ("[fd00::1]:8000", "lan"),
    ("box:8000", "lan"), ("box.local:8000", "lan"), ("172.32.0.1:8000", "open"),
    ("203.0.113.1:8000", "open"), ("8.8.8.8", "open"), ("box.example.com:8000", "open"),
    ("local.example.com", "open"), ("134744072", "open")])
def test_how_much_plain_http_matters(address, risk):
    assert jav3.plain_http(address) == risk


async def test_an_open_network_is_asked_about_before_the_password_goes_out(make):
    srv, app = make()
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        await pilot.press(*"203.0.113.1:8000")
        assert "anyone on the way" in says(app)
        await pilot.press("enter", *"op", "enter", *"pw", "enter")
        assert await wait_for(lambda: top(app) == "Confirm")
        assert "plain http" in app.screen.question and srv.logins == []
        await pilot.pause(0.6)
        await pilot.press("n")
        assert await opened(app)                                  # back on the form
        assert "not sent" in says(app) and srv.logins == [] and app.logged_in is False


# -- the address install.sh leaves --------------------------------------------------------------

def test_the_saved_server_is_an_address_or_nothing(cfg):
    assert jav3.saved_server() == ""
    installed_from(cfg, "http://10.0.0.82:8000")
    assert jav3.saved_server() == "http://10.0.0.82:8000"
    for junk in ("", "@@BASE@@", "http://10.0.0.999:1", "a b c"):
        installed_from(cfg, junk)
        assert jav3.saved_server() == ""


async def test_the_last_login_wins_over_where_it_was_installed_from(cfg, make):
    installed_from(cfg, "http://10.0.0.82:8000")
    jav3.save_credentials("box.local:8000", session="old", username="ann")
    srv, app = make()
    async with app.run_test(size=(80, 24)):
        assert await opened(app)
        assert field(app, "address").value == "box.local:8000"
        assert field(app, "user").value == "ann" and app.focused is field(app, "password")


# -- install.sh ------------------------------------------------------------------------------

BASE = "http://10.0.0.82:8000"


@pytest.fixture
def install(tmp_path):
    """Run install.sh with curl stubbed (it "downloads" a two-line client) and a python3 that
    has the libraries, so no venv is made. Nothing leaves the temp dir."""
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "curl").write_text(
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
        'echo "print(1)" > "$out"\n')
    py = shutil.which("python3")
    (stub / "python3").write_text(
        '#!/bin/sh\ncase "$2" in "import httpx, textual"|*version_info*) exit 0 ;; esac\n'
        f'exec "{py}" "$@"\n')
    for f in stub.iterdir():
        f.chmod(0o755)
    script = tmp_path / "install.sh"
    script.write_text(CLI_INSTALL.read_text().replace("@@BASE@@", BASE))

    def go(shell="/bin/zsh", path="", home=None, **env):
        home = home or tmp_path / "home"
        home.mkdir(exist_ok=True)
        r = subprocess.run(["sh", str(script)], capture_output=True, text=True, timeout=60, env={
            "HOME": str(home), "SHELL": shell, "PATH": f"{stub}{path}:/usr/bin:/bin", **env})
        assert r.returncode == 0, r.stderr
        return home, r.stdout
    return go


def test_the_installer_leaves_its_address_and_never_touches_a_login(install):
    home, out = install()
    conf = home / ".config" / "cntrl"
    assert (conf / "server").read_text() == BASE + "\n"
    assert stat.S_IMODE(conf.stat().st_mode) == 0o700
    creds = conf / "credentials.json"
    creds.write_text('{"address": "other:1", "token": "jvd_x"}')
    creds.chmod(0o600)
    before = (creds.read_bytes(), creds.stat().st_mtime_ns, creds.stat().st_mode)
    install()                                                      # again, over an existing login
    assert (creds.read_bytes(), creds.stat().st_mtime_ns, creds.stat().st_mode) == before


def test_the_installer_leaves_a_linked_config_dir_alone(install, tmp_path):
    home, target = tmp_path / "h2", tmp_path / "elsewhere"
    (home / ".config").mkdir(parents=True)
    target.mkdir()
    (home / ".config" / "cntrl").symlink_to(target)
    install(home=home)
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("shell,line", [
    ("/bin/zsh", """echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc"""),
    ("/usr/bin/fish", 'fish_add_path "$HOME/.local/bin"'),
    ("/bin/dash", """echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.profile""")])
def test_the_installer_says_the_line_for_your_shell(install, shell, line):
    home, out = install(shell=shell)
    assert line in out.splitlines()[[i for i, ln in enumerate(out.splitlines())
                                     if "not on your PATH" in ln][0] + 1]
    assert f"next: {home}/.local/bin/cntrl" in out                 # works before that, too


def test_the_line_for_bash_is_the_file_a_new_terminal_reads(install):
    _, out = install(shell="/bin/bash")
    rc = "~/.bash_profile" if os.uname().sysname == "Darwin" else "~/.bashrc"
    assert f">> {rc}" in out


def test_the_line_the_installer_gives_puts_cntrl_on_the_path(install, tmp_path):
    home, out = install(shell="/bin/dash")
    line = next(ln for ln in out.splitlines() if ".profile" in ln)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    subprocess.run(["sh", "-c", line], env=env, check=True)
    r = subprocess.run(["sh", "-c", ". ~/.profile; command -v cntrl"], env=env,
                       capture_output=True, text=True)
    assert r.stdout.strip() == f"{home}/.local/bin/cntrl"


def test_on_the_path_there_is_nothing_to_add(install, tmp_path):
    _, out = install(path=f":{tmp_path}/home/.local/bin")
    assert "PATH" not in out and "next: cntrl\n" in out
    assert "Settings > Access > Add computer" in out


async def test_a_login_lost_mid_turn_does_not_pull_the_connection_from_under_it(make):
    from cli_fake import finish, open_chat
    srv, app = make("http://h:1", "session:sess")
    async with app.run_test(size=(80, 24)) as pilot:
        await open_chat(pilot, app, srv)
        assert await wait_for(lambda: app.cid == 4)
        app._login_lost()
        await send(pilot, app, "and then this")
        assert await wait_for(lambda: any("waits for the turn" in str(n.message)
                                          for n in app._notifications))
        assert top(app) != "Login" and app.editor.text == "and then this"
        await finish(srv, app)
        await pilot.press("enter")                               # now it can
        assert await opened(app)
        assert "expired" in says(app) and app.editor.text == "and then this"


# -- https that answers once --------------------------------------------------------------------

class Blocked(Srv):
    """http only redirects to https; the redirect is seen `lets` times. After that someone on
    the way answers for the server over http, and https does not get through."""

    def __init__(self, lets: int) -> None:
        super().__init__()
        self.lets, self.seen = lets, []

    def handle(self, request):
        self.seen.append((request.method, str(request.url)))
        if request.url.scheme == "https":
            if self.lets <= 0:
                raise httpx.ConnectError("blocked")
            return super().handle(request)
        if request.url.path == "/api/health" and self.lets > 0:
            self.lets -= 1
            return httpx.Response(308, headers={"location": f"https://{request.url.host}/"})
        return super().handle(request)

    @property
    def http_posts(self) -> list:
        return [u for m, u in self.seen if m == "POST" and u.startswith("http://")]


@pytest.fixture
def blocked(monkeypatch):
    def go(lets: int):
        srv, real = Blocked(lets), httpx.Client
        monkeypatch.setattr(jav3.httpx, "Client",
                            lambda **k: real(transport=httpx.MockTransport(srv.handle), **k))
        return srv
    return go


async def test_a_password_never_goes_to_http_once_https_was_found(blocked):
    """The address was looked up twice: https the first time (so nothing was asked), and
    plain http when https was blocked before the second."""
    srv = blocked(1)
    app = jav3.build_tui("", None, transport=srv.transport())
    async with app.run_test(size=(80, 24)) as pilot:
        assert await opened(app)
        await pilot.press(*"box.example.com", "enter", *"op", "enter", *"pw", "enter")
        assert await wait_for(lambda: any(m == "POST" for m, _ in srv.seen))
        assert await wait_for(lambda: top(app) == "Login" and "could not reach" in says(app))
        assert srv.http_posts == [] and srv.logins == []
        assert app.logged_in is False and jav3.load_credentials() is None


def test_an_https_address_never_becomes_http(blocked):
    srv = blocked(0)
    with pytest.raises(jav3.CliError):
        jav3.login_with_password("https://box.example.com", "op", "pw")
    assert srv.http_posts == [] and all(u.startswith("https://") for _, u in srv.seen)


def test_cntrl_login_password_looks_the_address_up_once(blocked, capsys):
    """On the command line the address that was checked is the one the password goes to."""
    srv = blocked(1)
    args = jav3.parse_args(["login", "--password"])
    answers = iter(["box.example.com", "op"])
    with pytest.raises(jav3.CliError):
        jav3.cmd_login_password(args, ask=lambda p: next(answers), secret=lambda p: "pw")
    assert srv.http_posts == []
    assert sum(u.endswith("/api/health") for _, u in srv.seen) == 1


def test_a_login_line_looks_the_address_up_once_too(blocked):
    srv = blocked(1)
    with pytest.raises(jav3.CliError):
        jav3.login_with_line("address=box.example.com code=K7", None)
    assert srv.http_posts == []
