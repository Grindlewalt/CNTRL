"""The headless commands (clients/cntrl/cntrl): cntrl run, ps, wait, show, send, stop and
inbox, against a small server that speaks docs/simple-contract.md over loopback HTTP
(cli_run_server.py). What a script sees: stdout, stderr, the JSON and the exit code."""
import io
import json
import os
import pty
import signal
import subprocess
import sys
import threading
import time

import pytest

from cli_fake import CLI, load_client
from cli_run_server import KEYS, RunServer

cn = load_client("cntrlcli_run")


@pytest.fixture
def srv():
    s = RunServer()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def quick(tmp_path, monkeypatch, srv):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CNTRL_SERVER", srv.address)
    monkeypatch.setenv("CNTRL_TOKEN", "jvd_x")
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name, s in (("SETTLE_FIRST_S", 0.01), ("SETTLE_MAX_S", 0.05), ("ROOM_FIRST_S", 0.02),
                    ("ROOM_MAX_S", 0.05), ("STDIN_GRACE_S", 0.2)):
        monkeypatch.setattr(cn, name, s)
    monkeypatch.setattr(sys, "stdin", open(os.devnull))


@pytest.fixture
def cntrl(capsys):
    """Run a command line here: (exit code, stdout, stderr)."""
    def run(*argv: str):
        capsys.readouterr()
        try:
            code = cn.main(list(argv))
        except SystemExit as e:                     # a wrong option: argparse's own way out
            code = e.code
        out = capsys.readouterr()
        return code, out.out, out.err
    return run


def spawn(*argv, **kw) -> subprocess.Popen:
    """The same as a process of its own, for ctrl+c and for what stdin is. ctrl+c works in it
    even when these tests run in the background, where a shell has SIGINT ignored."""
    kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("preexec_fn", lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    return subprocess.Popen([sys.executable, str(CLI), *argv], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, **kw)


def pipe_in(monkeypatch, text: str | None):
    """stdin as a pipe: with `text` and then its end, or (None) open and silent."""
    r, w = os.pipe()
    if text is not None:
        os.write(w, text.encode())
        os.close(w)
    monkeypatch.setattr(sys, "stdin", os.fdopen(r))
    return w


# --- the command line ------------------------------------------------------------------------

def parsed(*argv):
    a = cn.parse_args(list(argv))
    return a.cmd, a.prompt


def test_the_first_word_decides_and_quotes_or_dashes_make_it_a_message():
    assert parsed("fix", "the", "tests") == (None, ["fix", "the", "tests"])
    assert parsed("run the tests") == (None, ["run the tests"])
    assert parsed("--", "run", "the", "--tests") == (None, ["run", "the", "--tests"])
    assert parsed("-p", "run", "the", "tests") == (None, ["run", "the", "tests"])
    assert parsed("-c", "stop", "it") == (None, ["stop", "it"])
    assert parsed("-r", "12", "update", "the", "docs") == (None, ["update", "the", "docs"])
    a = cn.parse_args(["--project", "demo", "run", "fix it", "--json"])
    assert (a.cmd, a.words, a.project, a.json) == ("run", ["fix it"], "demo", True)
    a = cn.parse_args(["run", "-dj4", "--each", "f", "--model", "x/y"])
    assert (a.detach, a.jobs, a.each, a.model, a.words) == (True, 4, "f", "x/y", [])
    assert cn.parse_args(["run", "-dj", "4", "--each", "f"]).jobs == 4


def test_options_after_the_first_word_are_options():
    a = cn.parse_args(["fix", "it", "--model", "x/y", "-c", "--", "--model"])
    assert a.prompt == ["fix", "it", "--model"] and a.model == "x/y" and a.cont
    assert cn.parse_args(["-v prints nothing, fix it"]).prompt == ["-v prints nothing, fix it"]
    with pytest.raises(SystemExit) as e:
        cn.parse_args(["fix", "it", "--modle", "x"])
    assert e.value.code == 2


def test_a_wrong_option_is_one_line_that_names_the_help(cntrl, srv):
    for argv, says in ((["run", "x", "--nope"], "--nope (see cntrl run --help)"),
                       (["fix", "it", "--nope"], "--nope (see cntrl --help)")):
        code, out, err = cntrl(*argv)
        assert (code, out) == (2, "") and says in err and err.count("\n") == 1 and not srv.calls


def test_a_program_logs_in_with_a_line_on_stdin(cntrl, srv, monkeypatch, tmp_path):
    line = f"address={srv.address} code={'C' * 43}\n"
    monkeypatch.delenv("CNTRL_TOKEN")
    monkeypatch.delenv("CNTRL_SERVER")
    pipe_in(monkeypatch, line)
    code, out, err = cntrl("login", "--print-token")
    assert (code, out) == (0, "jvd_new\n") and f"CNTRL_SERVER={srv.address}" in err
    assert "jvd_new" not in err and cn.load_credentials() is None
    pipe_in(monkeypatch, line)                          # the code was good for one login
    code, out, err = cntrl("login", "--print-token")
    assert (code, out) == (1, "") and "CCC" not in err
    code, out, err = cntrl("login", "--password", "--print-token")
    assert (code, out) == (2, "")
    srv.codes, srv.token = {"C" * 43: "jvd_y"}, "jvd_y"     # and without it, into the file
    pipe_in(monkeypatch, line)
    assert cn.main(["login"]) == 0 and cn.load_credentials()["token"] == "jvd_y"


@pytest.mark.parametrize("argv", [
    ["login", "address=h:1 code=" + "Q" * 43], ["login", "address=h:1", "code=" + "Q" * 43],
    ["login", "--password", "code=" + "Q" * 43], ["login", "--code=" + "Q" * 43],
    ["login", "--code", "Q" * 43], ["--server", "h:1", "login", "Q" * 43]])
def test_a_login_line_on_the_command_line_is_never_repeated(cntrl, srv, argv):
    """Nor offered as a message: that would send the code to a model."""
    code, out, err = cntrl(*argv)
    assert code == 2 and "QQQ" not in out + err and not srv.calls
    assert "login takes" in err and "As a message" not in err


@pytest.mark.parametrize("line, says", [
    ("update the docs", 'cntrl "update the docs"'),
    ("run the tests", 'cntrl run "the tests". As a message: cntrl "run the tests"'),
    ("stop the server", 'cntrl "stop the server"'),
    ("wait for it", 'cntrl "wait for it"'),
    ("show me the code", 'cntrl "show me the code"'),
    ("send an email", 'cntrl "send an email"'),
    ("server is down", 'cntrl "server is down"'),
    ("ps please", 'cntrl "ps please"'),
])
def test_a_message_that_starts_with_a_command_is_refused_not_guessed(
        cntrl, srv, monkeypatch, line, says):
    monkeypatch.setattr(cn, "update_client", lambda *a, **k: pytest.fail("updated"))
    code, out, err = cntrl(*line.split())
    assert code == 2 and out == "" and says in err and not srv.posts


@pytest.mark.parametrize("argv", [
    ["run"], ["run", ""], ["run", "x", "-j", "3"], ["run", "x", "--timeout", "0"],
    ["run", "x", "-d", "--timeout", "3"], ["run", "x", "--plan"], ["run", "--each", "/nope"],
    ["run", "x", "--timeout", "soon"], ["wait", "1", "--timeout", "nan"], ["wait"], ["show"], ["show", "1", "2"], ["stop"],
    ["stop", "1", "--all"], ["send", "12"], ["inbox", "answer", "x"], ["run", "x", "--nope"],
    ["-p"], ["-p", "-r", "3", "--agent", "x", "hi"], ["server", "dance"]])
def test_usage_errors_exit_2_and_send_nothing(cntrl, srv, argv):
    code, out, err = cntrl(*argv)
    assert code == 2 and out == "" and err.startswith("cntrl: ") and not srv.calls


def test_help_is_short_and_names_every_command(capsys):
    for argv in (["--help"], ["help"]):
        with pytest.raises(SystemExit) as e:
            cn.main(argv)
        assert e.value.code == 0
        text = capsys.readouterr().out
        assert text == cn.HELP
    lines = text.splitlines()
    assert len(lines) < 45 and max(map(len, lines)) <= 80
    for name in cn.COMMANDS:
        assert name in text or name == "chat"
    assert "--each prompts.txt" in text and "--json" in text and 'cntrl "run the tests"' in text
    for argv in (["wait", "--help"], ["help", "wait"]):
        with pytest.raises(SystemExit):
            cn.main(argv)
        assert "--any" in capsys.readouterr().out
    assert parsed("help", "me", "fix", "this")[1] == ["help", "me", "fix", "this"]


# --- run: what goes where ----------------------------------------------------------------------

def work(turn):
    turn.token("Let me look.")
    turn.tool("read_file", path="a.py")
    turn.token("It is ")
    turn.token("fixed.")
    turn.done("It is fixed.")


def test_run_prints_only_the_answer_on_stdout(cntrl, srv):
    srv.script = work
    code, out, err = cntrl("run", "fix a.py")
    assert (code, out) == (0, "It is fixed.\n")
    assert "run 12 started" in err and 'read_file({"path": "a.py"})' in err
    assert "Let me look." in err and "It is fixed." not in err
    assert srv.posts == [{"message": "fix a.py", "project_mode": "none"}]
    code, out, err = cntrl("run", "-q", "again")
    assert (code, out) == (0, "It is fixed.\n") and "read_file" not in err
    assert "run 13 started" in err


def test_run_sends_project_agent_model_and_plan(cntrl, srv):
    cntrl("run", "go", "--project", "demo", "--agent", "coder", "--model", "x/y")
    cntrl("--project", "demo", "run", "--plan", "build it")
    assert srv.posts == [
        {"message": "go", "project": "demo", "project_mode": "pin", "agent": "coder",
         "model": "x/y"},
        {"message": "build it", "project": "demo", "project_mode": "pin",
         "mode": "orchestrate"}]


def test_run_json_is_one_whole_run_object(cntrl, srv):
    srv.script = work
    code, out, err = cntrl("run", "fix a.py", "--json")
    run = json.loads(out)
    assert code == 0 and set(KEYS) <= set(run) and out.count("\n") == 1
    assert (run["id"], run["status"], run["final"], run["error"], run["needs"]) == \
        (12, "done", "It is fixed.", None, None)
    assert "read_file" not in err and "run 12 started" in err


def test_the_answer_is_the_servers_not_what_streamed(cntrl, srv):
    def revised(turn):
        turn.token("draft")
        turn.done("better")
    srv.script = revised
    assert cntrl("run", "x")[1] == "better\n"


def test_a_terminal_reads_along(cntrl, srv, monkeypatch):
    """At a terminal the answer streams, and is not printed a second time."""
    monkeypatch.setattr(cn, "_tty", lambda f: f is sys.stdout)
    srv.script = work
    code, out, err = cntrl("run", "fix a.py")
    assert (code, out) == (0, "Let me look.\nIt is fixed.\n") and "read_file" in err


def test_failed_and_stopped_runs_have_their_own_codes(cntrl, srv):
    srv.scripts = [lambda t: t.fail("model API 500: boom"), lambda t: t.stop.set() or t.wait()]
    code, out, err = cntrl("run", "x")
    assert (code, out) == (3, "") and "run 12 failed: model API 500: boom" in err
    code, out, err = cntrl("run", "x")
    assert (code, out) == (4, "") and "run 13 was stopped" in err
    code, out, _ = cntrl("show", "12", "--json")
    assert code == 3 and json.loads(out)["error"] == "model API 500: boom"


def test_a_question_ends_the_wait_and_not_the_run(cntrl, srv):
    srv.script = lambda t: t.done("used " + str(t.ask()["answers"][0]["selected"]))
    code, out, err = cntrl("run", "set up the db")
    assert (code, out) == (5, "") and srv.runs[12]["status"] == "needs_you" and not srv.stops
    assert "Which database?" in err and "2  SQLite" in err
    assert "cntrl inbox answer ask_12 1" in err and "cntrl wait 12" in err
    code, out, err = cntrl("wait", "12", "--json")              # nor does wait sit there
    assert code == 5 and json.loads(out)[0]["needs"] == "waiting on your answer: Which database?"
    code, out, err = cntrl("inbox", "answer", "ask_12", "2")
    assert code == 0 and srv.answers == [
        (12, {"id": "ask_12", "answers": [{"selected": ["SQLite"], "text": None}]})]
    assert cntrl("wait", "12") == (0, "used ['SQLite']\n", "")


def test_a_question_of_an_agent_under_the_run_counts_too(cntrl, srv):
    """The server shows an agent's ask on its parents' streams; /result of the parent may
    still say running."""
    def parent(turn):
        srv.add(id=40, parent_id=turn.id, kind="agent", status="needs_you")
        srv.add(id=50, status="needs_you", needs="something else")
        turn.ask(cid=40)
    srv.script = parent
    code, out, err = cntrl("run", "x", "--json")
    run = json.loads(out)
    assert code == 5 and run["id"] == 12 and run["status"] == "needs_you"
    assert run["needs"] == "waiting on your answer: Which database?"
    code, out, err = cntrl("show", "-f", "12")
    assert code == 5 and "run 40 (Fix login) asks:" in err


def test_a_pending_approval_does_not_end_the_wait_while_the_run_works(cntrl, srv):
    """needs_you also marks a run that was denied a host and carried on: not a question."""
    def denied(turn):
        turn.run.update(status="needs_you", needs="approval pending: egress to pypi.org")
        turn.drop()
        turn.watched()
        turn.token("working")
        turn.pub({"type": "final", "content": "all done", "conversation_id": turn.id})
        turn.run.update(ended_at="2026-12-24 10:09:00", final="all done")
    srv.script = denied
    code, out, err = cntrl("run", "x")
    assert (code, out) == (5, "all done\n") and "egress to pypi.org" in err


# --- retries: the model is asked again, and what it had said is void ---------------------------------

BUSY = {"type": "retry", "kind": "busy", "reason": "the provider is busy", "wait_s": 20}
CHECK = {"type": "retry", "kind": "check", "reason": "the answer did not check out"}


def retried(turn):
    turn.token("Let me look.")
    turn.tool("read_file", path="a.py")
    turn.token("VOID one")
    turn.pub(BUSY, BUSY, BUSY)
    turn.token("VOID two")
    turn.pub(CHECK, {"type": "retry"})
    turn.token("It is fixed.")
    turn.done("It is fixed.")


def test_a_retry_says_why_once_and_voids_the_text(cntrl, srv):
    srv.script = retried
    code, out, err = cntrl("run", "x")
    assert (code, out) == (0, "It is fixed.\n") and "VOID" not in err
    assert err.count("the provider is busy") == 1 and err.count("did not check out") == 1
    # a program, or many runs at once, still learns why nothing happens
    for argv in (["run", "x", "--json"], ["run", "-q", "x"]):
        code, out, err = cntrl(*argv)
        assert code == 0 and "VOID" not in out + err and err.count("is busy") == 1
        assert "read_file" not in err


def test_a_retry_in_a_fan_out_and_a_wait_names_its_run(cntrl, srv, tmp_path):
    srv.script = retried
    code, out, err = cntrl("run", "--each", prompts(tmp_path, "a", "b"))
    assert code == 0 and "VOID" not in out + err
    assert "run 12: the provider is busy" in err and "run 13: the provider is busy" in err
    srv.script = lambda t: (t.wait(), retried(t))
    cntrl("run", "-d", "x")
    threading.Timer(0.3, srv.turns[14].go.set).start()
    code, out, err = cntrl("wait", "14")
    assert (code, out) == (0, "It is fixed.\n") and err.count("the provider is busy") == 1


def test_a_retry_in_show_f(cntrl, srv):
    srv.script = lambda t: (t.wait(), retried(t))
    cntrl("run", "-d", "x")
    threading.Timer(0.3, srv.turns[12].go.set).start()
    code, out, err = cntrl("show", "-f", "12")
    assert (code, out) == (0, "Let me look.\nIt is fixed.\n") and "VOID" not in err
    assert err.count("the provider is busy") == 1
    cntrl("run", "-d", "x")
    threading.Timer(0.3, srv.turns[13].go.set).start()
    code, out, err = cntrl("show", "-f", "13", "--json")
    rows = [json.loads(ln) for ln in out.splitlines()]
    assert [r for r in rows if r["type"] == "retry"] == [BUSY, BUSY, BUSY, CHECK, {"type": "retry"}]


def test_a_retry_at_a_terminal_starts_the_answer_on_a_new_line():
    """What streamed to a screen cannot be taken back: it is marked, and does not count as
    the answer, so the answer is printed whole."""
    out, err = io.StringIO(), io.StringIO()
    r = cn.Renderer(out, err)
    for ev in ({"type": "token", "text": "It is "}, BUSY, BUSY,
               {"type": "token", "text": "It is fixed."}):
        r.feed(ev)
    r.finish("It is fixed.")
    assert out.getvalue() == "It is \nIt is fixed.\n"
    assert err.getvalue() == "  · (the provider is busy; the text above does not count)\n"
    r = cn.Renderer(out := io.StringIO(), io.StringIO())
    r.feed({"type": "token", "text": "It is fixed."})
    r.feed(CHECK)
    r.finish("It is fixed.")                            # the new answer's tokens got lost
    assert out.getvalue() == "It is fixed.\nIt is fixed.\n"


# --- streams that end early -----------------------------------------------------------------------

def test_a_dropped_stream_is_picked_up_again(cntrl, srv):
    def script(turn):
        turn.token("half")
        turn.drop()
        turn.watched()
        turn.tool("run_code", command="pytest")
        turn.drop()
        turn.done("whole answer")
    srv.script = script
    code, out, err = cntrl("run", "x")
    assert (code, out) == (0, "whole answer\n") and "run_code" in err


def test_a_lost_final_event_is_noticed(cntrl, srv, monkeypatch):
    monkeypatch.setattr(cn, "RECHECK_S", 0.1)
    srv.script = lambda t: t.done("the answer", publish=False)
    assert cntrl("run", "x")[:2] == (0, "the answer\n")


def test_a_result_that_lags_behind_the_final_event(cntrl, srv):
    def script(turn):
        turn.pub({"type": "final", "content": "early", "conversation_id": turn.id})
        time.sleep(0.04)
        turn.done("early", publish=False)
    srv.script = script
    t = time.monotonic()
    assert cntrl("run", "x")[:2] == (0, "early\n")
    assert time.monotonic() - t < 5                 # not at the next recheck of the stream


def test_a_server_restart_in_between(cntrl, srv, monkeypatch):
    def script(turn):
        srv.away = 3
        turn.settle("failed", error="the server restarted")
        turn.drop()
    srv.script = script
    code, out, err = cntrl("run", "x")
    assert code == 3 and "the server restarted" in err


def test_a_server_that_was_never_there_fails_at_once(cntrl, srv, monkeypatch):
    monkeypatch.setenv("CNTRL_SERVER", "127.0.0.1:9")
    t = time.monotonic()
    code, out, err = cntrl("run", "x")
    assert code == 1 and out == "" and "refuses connections on :9" in err
    assert time.monotonic() - t < 5


def test_the_id_is_there_before_the_first_event(cntrl, srv):
    """-d must not wait for a turn that has nothing to say yet, nor lose its first event."""
    def script(turn):
        turn.wait()
        turn.done("ok")
    srv.script = script
    quiet = srv.begin
    def begin(body):
        turn = quiet(body)
        turn.first.queue.clear()                # not even `start`
        return turn
    srv.begin = begin
    t = time.monotonic()
    assert cntrl("run", "-d", "x")[:2] == (0, "12\n") and time.monotonic() - t < 5
    srv.turns[12].go.set()


def test_a_server_without_the_id_header(cntrl, srv):
    srv.no_header = True
    assert cntrl("run", "x")[:2] == (0, "answer to x\n")
    assert cntrl("run", "-d", "x")[:2] == (0, "13\n")


# --- -d, --timeout, ctrl+c -------------------------------------------------------------------------

def test_detached_prints_the_id_and_leaves_the_run_alone(cntrl, srv):
    srv.script = lambda t: (t.wait(), t.done("later"))
    code, out, err = cntrl("run", "-d", "long job")
    assert (code, out) == (0, "12\n")
    code, out, err = cntrl("run", "-d", "--json", "another")
    assert code == 0 and json.loads(out)["status"] == "running"
    assert srv.running() == 2 and not srv.stops
    srv.turns[12].go.set()
    assert cntrl("wait", "12")[:2] == (0, "later\n")


def test_timeout_stops_the_run(cntrl, srv):
    srv.script = lambda t: t.wait()
    code, out, err = cntrl("run", "x", "--timeout", "0.3", "--json")
    assert code == 124 and json.loads(out)["status"] == "stopped" and srv.stops == [12]
    assert "longer than 0.3 s" in err


def test_ctrl_c_stops_the_run_it_waits_for(srv):
    srv.script = lambda t: t.wait()
    p = spawn("run", "x")
    assert srv.until(lambda: 12 in srv.turns)
    assert "run 12 started" in p.stderr.readline()
    p.send_signal(signal.SIGINT)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 130 and out == "" and srv.stops == [12]
    assert "stopping run 12" in err and "Traceback" not in err


def test_a_second_ctrl_c_leaves_at_once(srv):
    srv.script, srv.hang_stop = lambda t: t.wait(), 6.0
    p = spawn("run", "x")
    p.stderr.readline()
    p.send_signal(signal.SIGINT)
    assert srv.until(lambda: srv.stops)
    t = time.monotonic()
    p.send_signal(signal.SIGINT)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 130 and time.monotonic() - t < 4 and "Traceback" not in err


def test_ctrl_c_before_the_server_said_the_id_still_stops_it(srv):
    srv.script, srv.hang_post = lambda t: t.wait(), 1.0
    p = spawn("run", "x")
    assert srv.until(lambda: 12 in srv.turns)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=20)
    assert p.returncode == 130 and srv.stops == [12]


def test_a_stop_that_does_not_get_through_is_said(srv, tmp_path):
    srv.script = lambda t: t.wait()
    p = spawn("run", "x")
    p.stderr.readline()
    srv.away = 99
    p.send_signal(signal.SIGINT)
    _, err = p.communicate(timeout=30)
    assert p.returncode == 130 and "could not stop run 12" in err and "Traceback" not in err


def test_ctrl_c_on_a_plan_stops_the_plan_too(srv):
    srv.script = lambda t: t.wait()
    p = spawn("run", "--plan", "--project", "demo", "x")
    p.stderr.readline()
    plan_under(srv, 12)
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=20)
    assert p.returncode == 130 and srv.runs[40]["status"] == srv.runs[41]["status"] == "stopped"


def test_ctrl_c_on_wait_and_show_leaves_the_runs(srv):
    srv.script = lambda t: t.wait()
    subprocess.run([sys.executable, str(CLI), "run", "-d", "x"], check=True,
                   stdin=subprocess.DEVNULL, capture_output=True)
    for argv in (["wait", "12"], ["show", "-f", "12"]):
        n = len(srv.calls)
        p = spawn(*argv)
        assert srv.until(lambda: "GET /api/chat/12/stream" in srv.calls[n:])
        p.send_signal(signal.SIGINT)
        out, err = p.communicate(timeout=20)
        assert p.returncode == 130 and "Traceback" not in err
    assert not srv.stops and srv.running() == 1


# --- stdin ----------------------------------------------------------------------------------------

def test_a_dash_inside_a_message_is_just_a_dash(cntrl, srv, monkeypatch):
    """Only the last word can stand for stdin."""
    pipe_in(monkeypatch, "PIPED")
    assert cntrl("-p", "compute", "a", "-", "b", "-")[0] == 0
    assert srv.posts[-1]["message"] == "compute a - b\n\nPIPED"
    monkeypatch.setattr(sys, "stdin", open(os.devnull))
    assert cntrl("-p", "compute", "a", "-", "b")[0] == 0
    assert srv.posts[-1]["message"] == "compute a - b"
    srv.add(id=40, status="done", final="x")
    pipe_in(monkeypatch, "PIPED")
    assert cntrl("send", "40", "use", "a", "-", "b")[0] == 0
    assert srv.posts[-1]["message"] == "use a - b"


def test_run_reads_stdin_for_a_dash_only(cntrl, srv, monkeypatch):
    pipe_in(monkeypatch, "diff --git\n")
    assert cntrl("run", "review this", "-")[0] == 0
    pipe_in(monkeypatch, "from the pipe\n")
    assert cntrl("run", "-")[0] == 0
    w = pipe_in(monkeypatch, None)
    assert cntrl("run", "hello")[0] == 0
    os.close(w)
    assert [p["message"] for p in srv.posts] == ["review this\n\ndiff --git", "from the pipe",
                                                 "hello"]


def test_print_mode_takes_a_pipe_and_does_not_hang_on_an_open_one(cntrl, srv, monkeypatch):
    pipe_in(monkeypatch, "piped\n")
    assert cntrl("-p", "look at")[1] == "answer to look at\n\npiped\n"
    pipe_in(monkeypatch, "piped only\n")
    assert cntrl("-p")[1] == "answer to piped only\n"
    pipe_in(monkeypatch, "no -p at all\n")
    assert cntrl()[1] == "answer to no -p at all\n"
    w = pipe_in(monkeypatch, None)
    code, out, err = cntrl("-p", "hi")
    assert (code, out) == (0, "answer to hi\n") and "nothing on stdin" in err
    code, out, err = cntrl()
    assert code == 2 and "cntrl --help" in err
    code, out, err = cntrl("chat", "hi")                # chat MESSAGE never read stdin
    assert (code, out) == (0, "answer to hi\n") and "stdin" not in err
    os.close(w)


def test_a_message_in_a_command_substitution_prints_its_answer(srv):
    """x=$(cntrl "hi"): stdin is a terminal and stdout is not."""
    master, slave = pty.openpty()
    try:
        p = spawn("hi", stdin=slave)
        out, err = p.communicate(timeout=20)
    finally:
        os.close(master)
        os.close(slave)
    assert (p.returncode, out) == (0, "answer to hi\n"), err


def test_print_mode_uses_model_agent_and_the_latest_chat(cntrl, srv):
    cntrl("-p", "hi", "--model", "x/y", "--agent", "coder")
    assert srv.posts[-1] == {"message": "hi", "project_mode": "none", "agent": "coder",
                             "model": "x/y"}
    srv.add(id=31)
    assert cntrl("-p", "-c", "go on", "--model", "x/y")[0] == 0
    assert srv.posts[-1] == {"message": "go on", "conversation_id": 31, "model": "x/y"}
    assert cntrl("-r", "12", "and", "then")[0] == 0
    assert srv.posts[-1] == {"message": "and then", "conversation_id": 12}
    code, out, _ = cntrl("-p", "--json", "hi")
    assert code == 0 and json.loads(out)["final"] == "answer to hi"


def test_print_mode_into_a_busy_chat_says_how(cntrl, srv):
    srv.script = lambda t: t.wait()
    cntrl("run", "-d", "x")
    code, out, err = cntrl("-p", "-r", "12", "hi")
    assert code == 1 and "cntrl send 12" in err


# --- the login ------------------------------------------------------------------------------------

def test_the_environment_wins_over_the_saved_login(cntrl, srv, monkeypatch):
    cn.save_credentials("127.0.0.1:9", "jvd_saved")
    assert cntrl("run", "x")[0] == 0 and srv.auth[-1] == "Bearer jvd_x"
    out = io.StringIO()
    assert cn.cmd_whoami(cn.parse_args(["whoami"]), out) == 0
    assert out.getvalue() == f"device:test @ http://{srv.address}\n"
    # each on its own
    monkeypatch.delenv("CNTRL_TOKEN")
    srv.token = "jvd_saved"
    assert cntrl("ps")[0] == 0 and srv.auth[-1] == "Bearer jvd_saved"
    monkeypatch.delenv("CNTRL_SERVER")
    cn.save_credentials(srv.address, "jvd_old")
    monkeypatch.setenv("CNTRL_TOKEN", "jvd_saved")
    assert cntrl("ps")[0] == 0 and srv.auth[-1] == "Bearer jvd_saved"
    # --server wins over both, and an empty variable is none
    monkeypatch.setenv("CNTRL_SERVER", "127.0.0.1:9")
    assert cntrl("ps", "--server", srv.address)[0] == 0
    monkeypatch.setenv("CNTRL_SERVER", "")
    assert cntrl("ps")[0] == 0
    assert cn.load_credentials()["token"] == "jvd_old"           # the file is not touched


def test_no_login_and_a_refused_one_exit_6(cntrl, srv, monkeypatch):
    srv.token = "another"
    code, out, err = cntrl("ps")
    assert (code, out) == (6, "") and "CNTRL_TOKEN" in err
    monkeypatch.delenv("CNTRL_SERVER")
    code, out, err = cntrl("ps")
    assert code == 6 and "CNTRL_SERVER" in err
    monkeypatch.delenv("CNTRL_TOKEN")
    code, out, err = cntrl("run", "x")
    assert code == 6 and "cntrl login" in err


# --- fan out --------------------------------------------------------------------------------------

def prompts(tmp_path, *lines) -> str:
    (tmp_path / "prompts.txt").write_text("\n".join(lines) + "\n")
    return str(tmp_path / "prompts.txt")


def test_each_runs_every_line_at_most_n_at_a_time(cntrl, srv, tmp_path):
    def script(turn):
        time.sleep(0.03)
        turn.done(f"did {turn.body['message']}")
    srv.script = script
    f = prompts(tmp_path, *(f"job {i}" for i in range(9)), "", "  job 9 ")
    code, out, err = cntrl("run", "--each", f, "-j", "3", "--project", "demo")
    assert code == 0 and srv.most == 3
    assert sorted(p["message"] for p in srv.posts) == [f"job {i}" for i in range(10)]
    assert all(p["project"] == "demo" for p in srv.posts)
    assert out.count("==> ") == 10 and "==> 12 done: job 0 <==\ndid job 0\n" in out
    assert "(1 of 10: job 0)" in err and "10 runs: 10 done" in err


def test_each_goes_on_when_one_fails_and_exits_3(cntrl, srv, tmp_path):
    def script(turn):
        if "bad" in turn.body["message"]:
            turn.fail("boom")
        else:
            turn.done("fine")
    srv.script = script
    srv.refuse = [(400, "no such model: x")]
    f = prompts(tmp_path, "never starts", "bad", "good", "good too")
    code, out, err = cntrl("run", "--each", f, "-j", "1", "--json")
    rows = [json.loads(ln) for ln in out.splitlines()]
    assert code == 3 and [(r["n"], r["id"], r["status"]) for r in rows] == [
        (1, None, "failed"), (2, 12, "failed"), (3, 13, "done"), (4, 14, "done")]
    assert all(set(KEYS) <= set(r) for r in rows)
    assert "no such model" in rows[0]["error"] and rows[1]["error"] == "boom"
    assert rows[2]["prompt"] == "good" and rows[2]["final"] == "fine"
    code, out, err = cntrl("run", "--each", f)
    assert code == 3 and "failed: bad <==\nerror: boom\n" in out


def test_each_goes_on_when_a_question_cannot_be_read(cntrl, srv, tmp_path):
    srv.script = lambda t: t.ask() if t.body["message"] == "a" else t.done("ok")
    srv.asks_500 = True
    code, out, err = cntrl("run", "--each", prompts(tmp_path, "a", "b", "c"), "-j", "1")
    assert code == 5 and len(srv.posts) == 3 and out.count("ok\n") == 2
    assert "run 12 needs you" in err and "3 runs: 2 done, 1 not" in err


def test_each_prints_a_result_as_soon_as_it_is_there(srv, tmp_path):
    srv.script = lambda t: (t.wait() if t.body["message"] == "slow" else None, t.done("ok"))
    p = spawn("run", "--each", prompts(tmp_path, "slow", "fast"), "--json")
    assert json.loads(p.stdout.readline())["prompt"] == "fast"
    srv.turns[next(i for i, t in srv.turns.items() if t.body["message"] == "slow")].go.set()
    out, _ = p.communicate(timeout=20)
    assert json.loads(out)["prompt"] == "slow" and p.returncode == 0


def test_no_room_is_waited_for(cntrl, srv, tmp_path):
    srv.refuse = [(429, "too many runs"), (503, "no room for another box"), (429, "still")]
    f = prompts(tmp_path, "a", "b")
    code, out, err = cntrl("run", "--each", f, "-j", "1")
    assert code == 0 and err.count("no room on the server") == 3
    assert [p["message"] for p in srv.posts] == ["a", "a", "a", "a", "b"]


def test_a_run_let_in_without_room_is_said_again_in_the_same_chat(cntrl, srv):
    srv.scripts = [lambda t: t.fail("no room: 24 boxes run"), lambda t: t.done("made it")]
    code, out, err = cntrl("run", "x")
    assert (code, out) == (0, "made it\n") and list(srv.runs) == [12]
    assert srv.posts[1] == {"conversation_id": 12, "message": "x"}


def test_a_run_that_worked_and_then_failed_is_not_said_again(cntrl, srv):
    srv.script = lambda t: (t.tool("run_code"), t.fail("no room in the model's context"))
    code, out, err = cntrl("run", "x")
    assert code == 3 and len(srv.posts) == 1


def test_no_room_forever_gives_up(cntrl, srv, monkeypatch):
    monkeypatch.setattr(cn, "ROOM_GIVE_UP_S", 0.1)
    srv.refuse = [(429, "too many runs")] * 99
    code, out, err = cntrl("run", "x")
    assert code == 1 and "still has no room" in err


def test_a_dead_login_stops_the_whole_fan_out(cntrl, srv, tmp_path):
    srv.token = "another"
    assert cntrl("run", "--each", prompts(tmp_path, *"abcdef"), "-j", "1")[0] == 6
    assert len(srv.calls) == 1


def test_ctrl_c_on_a_fan_out_stops_every_run_and_starts_no_more(srv, tmp_path):
    srv.script = lambda t: t.wait()
    p = spawn("run", "--each", prompts(tmp_path, *"abcdef"), "-j", "3")
    for _ in range(3):
        p.stderr.readline()
    p.send_signal(signal.SIGINT)
    _, err = p.communicate(timeout=20)
    assert p.returncode == 130 and sorted(srv.stops) == [12, 13, 14] and len(srv.posts) == 3
    assert "Traceback" not in err


def test_each_detached_needs_room_for_all_of_them(cntrl, srv, tmp_path, monkeypatch):
    f = prompts(tmp_path, "a", "b", "c")
    code, out, err = cntrl("run", "-d", "--each", f, "-j", "2")
    assert code == 2 and "-j 3" in err and not srv.posts
    assert cntrl("run", "-d", "--each", f)[:2] == (0, "12\n13\n14\n")
    pipe_in(monkeypatch, "x\ny\n")
    code, out, _ = cntrl("run", "--each", "-", "--json")
    assert code == 0 and {json.loads(ln)["prompt"] for ln in out.splitlines()} == {"x", "y"}


# --- ps, wait, show ----------------------------------------------------------------------------------

def test_ps_lists_what_runs_and_waits(cntrl, srv):
    srv.add(id=20, status="running", title="Fix the login", project="demo")
    srv.add(id=21, parent_id=20, status="needs_you", kind="agent", agent="coder",
            title="Write\x1b[2J tests", needs="waiting on your answer: ship it?")
    srv.add(id=22, status="done", title="Old one", final="x")
    code, out, err = cntrl("ps")
    lines = out.splitlines()
    assert code == 0 and lines[0].split() == ["ID", "STATUS", "AGE", "AGENT", "PROJECT", "TITLE"]
    assert "running" in lines[1] and lines[1].endswith("Fix the login")
    assert "needs you" in lines[2] and "@coder" in lines[2] and "\x1b" not in out
    assert lines[2].endswith("  Write [2J tests (waiting on your answer: ship it?)")
    assert len(lines) == 3 and "chats=1" in srv.calls[-1]
    assert "Old one" in cntrl("ps", "-a")[1]
    code, out, _ = cntrl("ps", "-a", "--json")
    rows = json.loads(out)
    assert [r["id"] for r in rows] == [20, 21, 22] and all(set(r) == set(KEYS) for r in rows)
    assert rows[1]["agent"] == "coder" and rows[0]["final"] is None
    assert [r["id"] for r in json.loads(cntrl("ps", "--project", "demo", "--json")[1])] == [20]


def test_ps_with_nothing_running(cntrl):
    code, out, err = cntrl("ps")
    assert (code, out) == (0, "") and "nothing is running" in err
    assert cntrl("ps", "--json")[1] == "[]\n"


def test_wait_for_several_prints_each_and_the_worst_code(cntrl, srv):
    srv.add(id=20, status="done", final="first", title="One")
    srv.add(id=21, status="failed", error="boom", title="Two")
    code, out, err = cntrl("wait", "20", "21", "20")
    assert code == 3
    assert out == "==> 20 done: One <==\nfirst\n\n==> 21 failed: Two <==\nerror: boom\n\n"
    code, out, _ = cntrl("wait", "21", "20", "--json")
    assert code == 3 and [r["id"] for r in json.loads(out)] == [21, 20]
    assert cntrl("wait", "20") == (0, "first\n", "")
    code, out, err = cntrl("wait", "20", "99")
    assert code == 1 and "no run 99" in err


def test_errors_and_closed_pipes_leave_no_traceback(srv):
    p = spawn("wait", "98", "99")
    out, err = p.communicate(timeout=20)
    assert p.returncode == 1 and err.startswith("cntrl: no run 9") and err.count("\n") == 1
    srv.add(id=20, final="x" * 300_000)
    p = spawn("show", "20")
    p.stdout.close()                                # cntrl show 20 | head
    assert p.wait(timeout=20) == 1
    assert "Traceback" not in p.stderr.read() and p.stderr.close() is None


def test_a_plan_that_outlives_its_orchestrator_is_waited_for(cntrl, srv):
    """Its turn may end with the plan at work: `run --plan && deploy` must not go on then."""
    def script(turn):
        plan_under(srv, turn.id)
        turn.done("The plan is running.")
    srv.script = script

    def end(**how):
        threading.Timer(0.3, lambda: srv.runs[40].update(
            ended_at="2026-12-24 10:09:00", **how)).start()
    end(status="done", final="All three parts are in.")
    code, out, err = cntrl("run", "--plan", "--project", "demo", "x")
    assert (code, out) == (0, "All three parts are in.\n")
    assert "The plan is running." in err and "its plan goes on as run 40" in err
    end(status="failed", error="two items failed")
    code, out, err = cntrl("run", "--plan", "--project", "demo", "x", "--json")
    run = json.loads(out)
    assert code == 3 and (run["id"], run["status"], run["error"]) == (
        max(srv.turns), "failed", "two items failed")
    # wait does the same for a run started with -d
    end(status="done", final="All in.")
    rid = cntrl("run", "-d", "--plan", "--project", "demo", "x")[1].strip()
    code, out, err = cntrl("wait", rid)
    assert (code, out) == (0, "All in.\n")
    # a chat that has no plan at work is just done, whatever its project
    srv.runs.pop(40), srv.runs.pop(41)
    srv.add(id=60, project="demo", final="ok")
    assert cntrl("wait", "60")[:2] == (0, "ok\n")


def test_done_with_something_left_for_you_is_done_and_says_so(cntrl, srv):
    srv.add(id=20, final="Pushed it.", needs="commit waiting for approval")
    code, out, err = cntrl("wait", "20")
    assert (code, out) == (0, "Pushed it.\n") and "commit waiting for approval" in err


def test_a_chat_that_has_just_answered_takes_the_next_message(cntrl, srv):
    """The server still puts the last turn away for a moment after its answer."""
    cntrl("run", "a")
    srv.refuse = [(409, "turn_in_progress")] * 2
    code, out, _ = cntrl("-p", "-r", "12", "b")
    assert (code, out) == (0, "answer to b\n") and len(srv.posts) == 4
    srv.refuse = [(409, "turn_in_progress")] * 2
    assert cntrl("send", "12", "c")[0] == 0
    srv.script = lambda t: t.wait()
    cntrl("run", "-d", "x")
    code, _, err = cntrl("-p", "-r", "13", "b")
    assert code == 1 and "run 13 is busy" in err and "cntrl send 13" in err


def test_wait_any_comes_back_with_the_first(cntrl, srv):
    srv.script = lambda t: (t.wait(), t.done(f"r{t.id}"))
    for _ in range(3):
        cntrl("run", "-d", "x")
    threading.Timer(0.2, srv.turns[13].go.set).start()
    code, out, _ = cntrl("wait", "12", "13", "14", "--any", "--json")
    assert code == 0 and [r["final"] for r in json.loads(out)] == ["r13"] and srv.running() == 2


def test_wait_timeout_leaves_the_runs_going(cntrl, srv):
    srv.script = lambda t: t.wait()
    cntrl("run", "-d", "x")
    code, out, err = cntrl("wait", "12", "--timeout", "0.2", "--json")
    assert code == 124 and json.loads(out)[0]["status"] == "running"
    assert "still going" in err and not srv.stops and srv.running() == 1


def test_show_a_run(cntrl, srv):
    srv.add(id=20, status="done", final="the answer", title="One", role="chat")
    code, out, err = cntrl("show", "20")
    assert (code, out) == (0, "the answer\n") and "run 20 done: One" in err
    assert set(KEYS) <= set(json.loads(cntrl("show", "20", "--json")[1]))
    assert cntrl("show", "99")[0] == 1
    srv.script = lambda t: t.wait()
    cntrl("run", "-d", "x")
    code, out, err = cntrl("show", "21")
    assert (code, out) == (0, "") and "run 21 running" in err


def test_show_f_follows_live(cntrl, srv):
    def script(turn):
        turn.wait()
        work(turn)
    srv.script = script
    cntrl("run", "-d", "x")
    threading.Timer(0.3, srv.turns[12].go.set).start()
    code, out, err = cntrl("show", "12", "-f")
    assert (code, out) == (0, "Let me look.\nIt is fixed.\n") and "read_file" in err
    cntrl("run", "-d", "x")
    threading.Timer(0.3, srv.turns[13].go.set).start()
    code, out, err = cntrl("show", "-f", "13", "--json")
    rows = [json.loads(ln) for ln in out.splitlines()]
    assert [r["type"] for r in rows] == ["token", "tool", "tool_result", "token", "token",
                                         "final", "run"]
    assert rows[-1]["final"] == "It is fixed." and rows[-1]["status"] == "done"


# --- send, stop, inbox ---------------------------------------------------------------------------------

def test_send_into_a_running_turn_returns_once_it_was_read(cntrl, srv):
    def script(turn):
        srv.until(lambda: turn.inbox)
        turn.pub({"type": "operator_message", "text": turn.inbox[0]})
        turn.wait()
    srv.script = script
    cntrl("run", "-d", "x")
    code, out, err = cntrl("send", "12", "also", "add", "tests")
    assert (code, out) == (0, "") and "read it" in err
    assert srv.messages == [(12, "also add tests")] and len(srv.posts) == 1


def test_send_that_the_turn_did_not_read_becomes_a_new_turn(cntrl, srv):
    def script(turn):
        srv.until(lambda: turn.inbox)
        turn.done("bye", undelivered=list(turn.inbox))
    srv.scripts = [script]
    cntrl("run", "-d", "x")
    code, out, err = cntrl("send", "12", "one more thing", "--json")
    assert code == 0 and srv.posts[-1] == {"conversation_id": 12, "message": "one more thing"}
    assert json.loads(out)["id"] == 12


def test_send_survives_a_broken_stream(cntrl, srv):
    """Whether it was read is then in the transcript, or still to come: never said twice."""
    def script(turn):
        srv.until(lambda: turn.inbox)
        turn.drop()
        turn.watched()
        turn.pub({"type": "operator_message", "text": turn.inbox[0]})
        turn.wait()
    srv.script, srv.transcript = script, []
    cntrl("run", "-d", "x")
    code, out, err = cntrl("send", "12", "tests too")
    assert code == 0 and "read it" in err and srv.messages == [(12, "tests too")]
    srv.turns[12].go.set()
    srv.script = lambda t: (srv.until(lambda: t.inbox), t.drop(), t.done("bye", publish=False))
    srv.transcript = ["tests too"]                  # ended while nobody watched, having read it
    cntrl("run", "-d", "x")
    n = len(srv.posts)
    assert cntrl("send", "13", "tests too")[0] == 0 and len(srv.posts) == n


def test_send_to_an_idle_run_starts_a_turn(cntrl, srv):
    srv.add(id=20)
    code, out, err = cntrl("send", "20", "go on")
    assert (code, out) == (0, "") and "cntrl wait 20" in err
    assert srv.posts == [{"conversation_id": 20, "message": "go on"}]
    assert cntrl("wait", "20")[1] == "answer to go on\n"
    code, _, err = cntrl("send", "99", "hello")
    assert code == 1


def test_send_to_a_run_that_asks_something(cntrl, srv):
    srv.script = lambda t: t.ask()
    cntrl("run", "x")
    code, out, err = cntrl("send", "12", "hurry")
    assert code == 5 and srv.messages == [(12, "hurry")] and "cntrl inbox" in err


def test_send_to_a_head_that_takes_no_messages(cntrl, srv):
    """The server would take it as a new chat turn beside the plan."""
    plan_under(srv, 12)
    srv.message_409 = True
    code, _, err = cntrl("send", "40", "hey")
    assert code == 1 and "one of its agents" in err and not srv.posts


def test_stop(cntrl, srv):
    srv.script = lambda t: t.wait()
    for _ in range(4):
        cntrl("run", "-d", "x")
    srv.add(id=30)
    code, out, err = cntrl("stop", "12", "30")
    assert (code, out) == (0, "") and "stopped 12" in err and "30 was not running (done)" in err
    code, out, _ = cntrl("stop", "13", "--json")
    assert code == 0 and [r["status"] for r in json.loads(out)] == ["stopped"]
    code, _, err = cntrl("stop", "99", "14")
    assert code == 1 and "stopped 14" in err
    code, out, err = cntrl("stop", "--all", "--json")
    assert code == 0 and [r["id"] for r in json.loads(out)] == [15] and "stopped 15" in err
    assert "nothing was running" in cntrl("stop", "--all")[2]


def plan_under(srv, top: int, **more):
    """A plan `top` launched, with one agent at work: runs 40 and 41."""
    srv.add(id=40, kind="head", parent_id=top, status="running", project="demo", **more)
    srv.add(id=41, kind="agent", parent_id=40, status="running", project="demo")


def test_stop_takes_the_whole_tree_and_says_what(cntrl, srv):
    srv.script = lambda t: t.wait()
    cntrl("run", "-d", "--plan", "--project", "demo", "x")
    plan_under(srv, 12)
    srv.add(id=42, kind="agent", parent_id=12, status="needs_you", needs="a commit waits")
    code, _, err = cntrl("stop", "12")
    assert code == 0 and "stopped 12, and 40, 41 under it" in err and "42" not in err
    # the orchestrator is done, its plan is not
    srv.runs.pop(42)
    srv.add(id=50, kind="chat", project="demo")
    plan_under(srv, 50)
    code, _, err = cntrl("stop", "50")
    assert code == 0 and "50 was over (done); stopped 40, 41 under it" in err


def test_stop_does_not_depend_on_the_list_of_runs(cntrl, srv):
    srv.script = lambda t: t.wait()
    cntrl("run", "-d", "x")
    srv.nodes_500 = True
    code, _, err = cntrl("stop", "12")
    assert code == 0 and srv.stops == [12] and "stopped 12" in err


def test_a_permission_ask_shows_the_whole_command_and_takes_a_person(cntrl, srv):
    command = "rm -rf build &&\n  echo \x1b[2Kdone " + "x" * 200
    srv.script = lambda t: t.ask("Run rm -rf build?", ("Yes", "No"), kind="permission",
                                 detail=command)
    code, out, err = cntrl("run", "x")
    assert code == 5 and out == "" and "\x1b" not in err
    assert "    rm -rf build &&\n      echo \ufffd[2Kdone " + "x" * 200 + "\n" in err
    assert "a person" in err
    assert "x" * 200 in cntrl("inbox")[1]
    assert json.loads(cntrl("inbox", "--json")[1])[0]["detail"] == command
    srv.person = False
    code, out, err = cntrl("inbox", "answer", "12", "1")
    assert (code, out) == (5, "") and "a person has to answer" in err
    assert srv.asks and not srv.turns[12].answers
    srv.person = True
    assert cntrl("inbox", "answer", "12", "1")[0] == 0


def test_the_inbox_lists_questions_and_whatever_else_waits(cntrl, srv):
    assert cntrl("inbox")[2] == "nothing waits for you\n"
    srv.script = lambda t: t.ask()
    cntrl("run", "x")
    srv.add(id=30, status="needs_you", title="Deploy", needs="plan item failed: boom")
    code, out, err = cntrl("inbox")
    assert code == 0 and "run 12 (Fix login) asks:" in out and "1  Postgres" in out
    assert "run 30 (Deploy): plan item failed: boom" in out
    rows = json.loads(cntrl("inbox", "--json")[1])
    assert [r["id"] for r in rows] == ["ask_12", None] and rows[1]["conversation_id"] == 30
    code, _, err = cntrl("inbox", "answer", "12", "use", "MySQL")       # by the run, in words
    assert code == 0 and srv.answers[-1][1]["answers"] == [{"selected": [], "text": "use MySQL"}]
    assert cntrl("inbox", "answer", "12", "1")[0] == 1                  # it is gone


def test_answers_by_number_words_or_several():
    q = {"options": ["Postgres", "SQLite", "5"], "multi_select": False}
    assert cn.pick_answer(q, "2") == {"selected": ["SQLite"], "text": None}
    assert cn.pick_answer(q, "sqlite") == {"selected": ["SQLite"], "text": None}
    assert cn.pick_answer(q, "5") == {"selected": ["5"], "text": None}
    assert cn.pick_answer(q, "1,2") == {"selected": [], "text": "1,2"}
    many = {**q, "multi_select": True}
    assert cn.pick_answer(many, "1, sqlite") == {"selected": ["Postgres", "SQLite"], "text": None}
    for bad in ("7", " "):
        with pytest.raises(cn.UsageError):
            cn.pick_answer(q, bad)


def test_an_ask_with_two_questions_and_a_skipped_one(cntrl, srv):
    qs = [{"question": "A?", "options": ["x", "y"], "multi_select": False},
          {"question": "B?", "options": ["p", "q"], "multi_select": False}]
    srv.script = lambda t: t.ask(questions=qs)
    code, _, err = cntrl("run", "x")
    assert code == 5 and "cntrl inbox answer ask_12 1 1" in err
    assert cntrl("inbox", "answer", "ask_12", "1")[0] == 2
    assert cntrl("inbox", "answer", "ask_12", "y", "1")[0] == 0
    assert [a["selected"] for a in srv.answers[-1][1]["answers"]] == [["y"], ["p"]]
    cntrl("run", "x")
    assert cntrl("inbox", "answer", "13", "--skip")[0] == 0
    assert srv.answers[-1] == (13, {"id": "ask_13", "skipped": True})


# --- the plain REPL ---------------------------------------------------------------------------------

def test_a_repl_turn_that_breaks_off_is_an_error():
    import httpx
    body = 'data: {"type": "start", "conversation_id": 7}\n\ndata: {"type": "token", "text": "ha"}\n\n'
    with httpx.Client(base_url="http://h:1", transport=httpx.MockTransport(
            lambda r: httpx.Response(200, text=body))) as c:
        with pytest.raises(cn.CliError, match="cntrl show 7"):
            cn.run_turn(c, "hi", None, None, io.StringIO())


def test_without_the_tui_libraries_the_first_message_is_still_said(cntrl, srv, monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True
    out = Tty()
    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(cn, "tui_available", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *a: "exit")
    args = cn.parse_args(["fix", "it"])
    assert cn.cmd_tui(args) == 0
    assert srv.posts[0]["message"] == "fix it" and "answer to fix it" in out.getvalue()


# --- cntrl server ------------------------------------------------------------------------------------

@pytest.fixture
def server_box(tmp_path, monkeypatch):
    """This machine is the server: server.json, and what would have been run."""
    top = tmp_path / "CNTRL"
    top.mkdir()
    cn.config_dir().mkdir(parents=True, exist_ok=True)
    (cn.config_dir() / "server.json").write_text(json.dumps(
        {"checkout": str(top), "unit": "cntrl.service", "config_dir": "/etc/x"}))
    monkeypatch.delenv("CNTRL_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CNTRL_CONFIG_DIR", "")
    monkeypatch.delenv("CNTRL_CONFIG_DIR")
    ran: list = []
    monkeypatch.setattr(cn.os, "chdir", lambda d: ran.append(("cd", str(d))))
    monkeypatch.setattr(cn.os, "execvp", lambda exe, cmd: ran.append(cmd))
    codes: dict = {}

    def call(cmd, cwd=None):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, codes.get(cmd[0], 0))
    monkeypatch.setattr(subprocess, "run", call)
    return top, ran, codes


def test_server_verbs_run_the_servers_own_tools(cntrl, server_box):
    top, ran, codes = server_box
    py = str(top / ".venv" / "bin" / "python")
    assert cntrl("server", "doctor", "--json")[0] == 0
    assert ran == [("cd", str(top)), [py, "-m", "backend.cli", "doctor", "--json"]]
    assert os.environ["CNTRL_CONFIG_DIR"] == "/etc/x"
    for verb in ("setup", "link"):
        cntrl("server", verb)
        assert ran[-1] == [py, "-m", "backend.cli", verb]
    cntrl("server", "link", "--browser", "--user", "op", "--json")
    assert ran[-1] == [py, "-m", "backend.cli", "link", "--browser", "--user", "op", "--json"]
    cntrl("server", "logs", "-f")
    assert ran[-1] == ["journalctl", "--user", "-u", "cntrl.service", "--no-pager", "-n", "100",
                       "-f"]
    assert cntrl("server", "restart")[0] == 0
    assert ran[-1] == ["systemctl", "--user", "restart", "cntrl.service"]
    del ran[:]
    assert cntrl("server", "upgrade", "--dev")[0] == 0
    assert ran == [["git", "pull", "--ff-only"], ("cd", str(top)),
                   ["bash", "scripts/install.sh", "--dev"]]
    del ran[:]
    codes["git"] = 128
    code, _, err = cntrl("server", "upgrade")
    assert code == 128 and ran == [["git", "pull", "--ff-only"]] and "nothing was installed" in err


def test_server_on_another_machine_says_so(cntrl, srv):
    code, out, err = cntrl("server", "doctor")
    assert code == 1 and "not the CNTRL server" in err and not srv.calls
    code, out, _ = cntrl("server")
    assert code == 0 and "doctor" in out and "upgrade" in out
    cn.config_dir().mkdir(parents=True, exist_ok=True)
    (cn.config_dir() / "server.json").write_text('{"checkout": "/no/such/dir"}')
    assert "is gone" in cntrl("server", "logs")[2]
