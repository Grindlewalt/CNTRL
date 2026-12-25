"""The headless commands against the real app, not the fake of cli_run_server.py: the
app is served on a loopback port in the test's event loop, and the commands run in a
thread, as a program would run them. The model is a scripted stand-in; no guest, no
network."""
import asyncio
import contextlib
import contextvars
import io
import json
import socket
import sys

import httpx
import pytest
import uvicorn
from cli_fake import load_client
from test_run_api import (SLUG, _asking, _conv, _permission, _plan,  # noqa: F401
                          client, sleeper)

from backend import chat as chat_mod
from backend import pastelogin
from backend import plan as plan_mod
from backend.agent import budget
from backend.config import settings
from backend.main import app

cn = load_client("cntrlcli_run_app")


class _Each(io.TextIOBase):
    """stdout or stderr, apart for each command: some run at the same time here."""

    def __init__(self):
        self.now = contextvars.ContextVar("now")

    def write(self, s):
        return self.now.get().write(s)


class _Server(uvicorn.Server):
    def capture_signals(self):              # ctrl+c stays pytest's
        return contextlib.nullcontext()


@pytest.fixture
async def address(client):  # noqa: F811
    """The app at a real address: responses stream, as they do in production."""
    sock = socket.create_server(("127.0.0.1", 0))
    server = _Server(uvicorn.Config(app, lifespan="off", log_level="error", ws="none"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    yield f"127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = server.force_exit = True
    await asyncio.wait_for(task, 10)


@pytest.fixture
def turns(monkeypatch):
    """What the model does in each turn, by the last thing it was told."""
    async def turn(cid, system_prompt, history, **kw):
        said = str(history[-1]["content"])
        yield {"type": "token", "text": "On it."}
        yield {"type": "tool", "id": "1", "name": "list_files", "args": {}}
        yield {"type": "tool_result", "id": "1", "name": "list_files", "ok": True, "result": ""}
        if "forever" in said:
            await asyncio.sleep(3600)
        if "fail" in said:
            raise RuntimeError("the model is gone")
        yield {"type": "token", "text": "All done."}
        yield {"type": "final", "content": "All done."}
    monkeypatch.setattr(chat_mod, "guest_turn", turn)
    # naming the chat and its journal line are model calls made after the answer
    monkeypatch.setattr(chat_mod, "_spawn_background", lambda coro: coro.close())


@pytest.fixture
async def cntrl(address, turns, client, tmp_path, monkeypatch):  # noqa: F811
    """Run a command line as a program does, with a token it logged in for itself."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("CNTRL_TOKEN", raising=False)
    monkeypatch.delenv("CNTRL_SERVER", raising=False)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)

    stdout, stderr = _Each(), _Each()

    async def run(*argv: str, stdin: str = ""):
        out, err = io.StringIO(), io.StringIO()

        def main() -> int:
            stdout.now.set(out)
            stderr.now.set(err)
            try:
                return cn.main(list(argv))
            except SystemExit as e:
                return e.code
        for name, f in (("stdin", io.StringIO(stdin)), ("stdout", stdout), ("stderr", stderr)):
            monkeypatch.setattr(sys, name, f)       # here: pytest puts its own back in between
        code = await asyncio.wait_for(asyncio.to_thread(main), 60)
        return code, out.getvalue(), err.getvalue()
    pastelogin.reset_for_tests()
    code = (await client.post("/api/devices/login-code", json={"scope": "agent"})).json()["code"]
    got = await run("login", "--print-token", stdin=f"address={address} code={code}\n")
    assert got[0] == 0 and got[1].startswith("jvd_"), got
    assert cn.load_credentials() is None
    monkeypatch.setenv("CNTRL_SERVER", address)
    monkeypatch.setenv("CNTRL_TOKEN", got[1].strip())
    yield run
    pastelogin.reset_for_tests()


async def test_run_show_continue_and_ps(cntrl):
    code, out, err = await cntrl("run", "go")
    assert (code, out) == (0, "All done.\n") and "list_files" in err, err
    code, out, _ = await cntrl("run", "go", "--json")
    run = json.loads(out)
    assert code == 0 and set(run) == set(cn.RUN_KEYS) and run["final"] == "All done."
    assert run["status"] == "done" and run["ended_at"] and run["project"] is None
    rid = str(run["id"])
    assert (await cntrl("show", rid))[:2] == (0, "All done.\n")
    assert (await cntrl("wait", rid))[:2] == (0, "All done.\n")
    # at once after the answer, while the server puts the turn away
    for _ in range(5):
        assert (await cntrl("-p", "-r", rid, "more"))[:2] == (0, "All done.\n")
    rows = json.loads((await cntrl("ps", "-a", "--json"))[1])
    assert {r["id"] for r in rows} == {run["id"] - 1, run["id"]}
    assert (await cntrl("show", "424242"))[0] == 1


async def test_a_named_agent_works_in_its_own_project_and_no_run_in_the_open_one(
        cntrl, client):  # noqa: F811
    for slug, project in (("at-home", f"project: {SLUG}\n"), ("roaming", "")):
        d = settings.agents_dir / slug
        d.mkdir(parents=True, exist_ok=True)
        (d / "AGENT.md").write_text(f"---\nname: {slug}\ndescription: d\n{project}---\nHi.\n")
    await client.post("/api/projects", json={"name": "Open", "summary": "o"})
    assert (await client.post("/api/projects/open/load")).status_code == 200

    async def project(*argv):
        code, out, err = await cntrl("run", "--json", *argv, "go")
        assert code == 0, err
        return json.loads(out)["project"]

    assert await project("--agent", "at-home") == SLUG
    assert await project("--agent", "roaming") is None      # not "open"
    assert await project("--agent", "at-home", "--project", "open") == "open"
    assert await project() is None


async def test_a_failed_run_exits_3_and_says_why(cntrl):
    code, out, err = await cntrl("run", "fail")
    assert (code, out) == (3, "") and "the model is gone" in err


async def test_many_at_once(cntrl, tmp_path):
    (tmp_path / "p.txt").write_text("one\nfail\nthree\n")
    code, out, _ = await cntrl("run", "--each", str(tmp_path / "p.txt"), "--json")
    runs = {r["n"]: r["status"] for r in map(json.loads, out.splitlines())}
    assert code == 3 and runs == {1: "done", 2: "failed", 3: "done"}


async def test_start_detached_watch_and_stop(cntrl):
    code, out, _ = await cntrl("run", "-d", "forever")
    rid = out.strip()
    assert code == 0 and [r["id"] for r in json.loads((await cntrl("ps", "--json"))[1])] == [
        int(rid)]
    code, _, err = await cntrl("wait", rid, "--timeout", "0.3")
    assert code == 124 and "still going" in err
    watch = asyncio.create_task(cntrl("wait", rid))
    await asyncio.sleep(0.3)
    code, _, err = await cntrl("stop", rid)
    assert code == 0 and f"stopped {rid}" in err
    assert (await watch)[0] == 4 and (await cntrl("show", rid))[0] == 4
    code, _, err = await cntrl("run", "forever", "--timeout", "0.5")
    assert code == 124 and "stopped" in err
    assert (await cntrl("ps"))[1] == ""


async def test_a_message_the_turn_never_read_becomes_the_next_turn(cntrl, monkeypatch):
    end = asyncio.Event()

    async def turn(cid, system_prompt, history, **kw):
        await end.wait()
        yield {"type": "final", "content": f"heard: {history[-1]['content']}"}
    monkeypatch.setattr(chat_mod, "guest_turn", turn)
    rid = (await cntrl("run", "-d", "x"))[1].strip()
    sent = asyncio.create_task(cntrl("send", rid, "and the tests"))
    await asyncio.sleep(0.5)
    end.set()
    code, _, err = await sent
    assert code == 0 and "queued" in err and "works on it" in err, err
    code, out, _ = await cntrl("wait", rid)
    assert code == 0 and "and the tests" in out


async def test_questions_and_permission_asks(cntrl, monkeypatch):
    rid = (await cntrl("run", "-d", "forever"))[1].strip()
    async with _asking(int(rid)) as ask:
        code, _, err = await cntrl("wait", rid)
        assert code == 5 and "SQLite" in err and ask in err
        assert [a["id"] for a in json.loads((await cntrl("inbox", "--json"))[1])] == [ask]
        code, _, err = await cntrl("inbox", "answer", ask, "2")
        assert code == 0 and "answered: Postgres" in err, err
    async with _permission(int(rid)) as ask:
        assert "rm -rf build" in (await cntrl("inbox"))[1]
        code, _, err = await cntrl("inbox", "answer", ask, "1")
        assert code == 5 and "a person has to answer" in err
    await cntrl("stop", rid)


async def test_a_plan_takes_no_messages_and_stops_with_its_orchestrator(
        cntrl, sleeper, monkeypatch):  # noqa: F811
    rid = int((await cntrl("run", "-d", "--plan", "--project", SLUG, "forever"))[1])
    head = await _conv(kind="head", title="[head] Plan: x", project=SLUG, parent=rid,
                       job_id="job-1")
    await _plan([], root_id=head, status="running")
    monkeypatch.setitem(budget._budgets, "job-1", budget.Budget(1, 1))     # its job runs
    plan = plan_mod._runs[SLUG] = sleeper()
    code, _, err = await cntrl("send", str(head), "hey")
    assert code == 1 and "one of its agents" in err
    code, _, err = await cntrl("stop", str(rid))
    await asyncio.sleep(0)
    assert code == 0 and f"stopped {rid}" in err and plan.cancelled()


async def test_a_run_of_someone_else_stays_theirs(cntrl):
    theirs = str(await _conv("private", "answer"))
    assert (await cntrl("show", theirs))[:2] == (0, "answer\n")
    for argv in (["stop", theirs], ["send", theirs, "x"], ["-p", "-r", theirs, "x"]):
        code, _, err = await cntrl(*argv)
        assert code == 6 and "403" in err, (argv, err)


async def test_a_revoked_token_exits_6(cntrl, address):
    assert (await cntrl("whoami"))[0] == 0
    assert (await cntrl("logout"))[0] in (0, 6)
    async with httpx.AsyncClient(base_url=f"http://{address}", headers={
            "Authorization": f"Bearer {cn._env('CNTRL_TOKEN')}"}) as c:
        await c.delete("/api/devices/self")
    assert (await cntrl("ps"))[0] == 6
