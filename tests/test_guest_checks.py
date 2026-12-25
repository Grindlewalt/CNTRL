"""A copy stays as it is while a host-sent check runs in it (guest/backend/server.py mode
"check"). Every host step holds the copy it uses, so a swap or a drop normally comes after
the check; the case left is a check nobody waits for any more (its item was stopped). Its
command went on in the copy that the next attempt was about to get."""
import pytest

from backend import plan_checks
from backend.vm import guest_turn as gt
from tests.test_guest_unpack import _script
from tests.test_workspace_handoff import Box, turn

CHECK = """
def check(cmd, slug='alpha'):
    return ask({'mode': 'check', 'active_slug': slug, 'command': cmd, 'timeout': 30})
def drop(slug='alpha'):
    return ask({'mode': 'drop', 'active_slug': slug})
async def begun(path='/tmp/x', slug='alpha'):
    while not (root / slug / path).exists():
        await asyncio.sleep(0.02)
"""


@pytest.mark.parametrize("after", ["prime({'a.txt': 'two'})", "drop()"])
def test_a_copy_is_not_swapped_or_dropped_under_a_check(tmp_path, after):
    out = _script(tmp_path, CHECK + f"""
await prime({{'a.txt': 'one'}})
c = asyncio.create_task(check('touch begun; sleep 1; cat a.txt'))
await begun('begun')
other = asyncio.create_task({after})
await asyncio.sleep(0.3)
out['early'] = other.done()
out['check'] = await c
out['after'] = await other
out['left'] = (root / 'alpha' / 'a.txt').read_text() if (root / 'alpha').exists() else None
""")
    assert out["early"] is False
    assert out["check"][0]["ok"] and out["check"][0]["output"].startswith("exit 0")
    assert "one" in out["check"][0]["output"], "the copy changed under the check"
    assert out["after"][0]["ok"] and out["left"] == ("two" if "prime" in after else None)


def test_a_check_that_comes_during_a_swap_sees_the_new_files(tmp_path):
    out = _script(tmp_path, CHECK + """
import time
await prime({'a.txt': 'one'})
swap = server._unpack_workspace
def slow(*a):
    server.shutil.rmtree(root / 'alpha'); time.sleep(0.5); swap(*a)
server._unpack_workspace = slow
p = asyncio.create_task(prime({'a.txt': 'two'}))
await asyncio.sleep(0.2)
out['check'] = await check('cat a.txt')
await p
""")
    assert out["check"][0]["ok"] and "two" in out["check"][0]["output"]


def test_a_check_nobody_waits_for_is_ended_and_the_copy_can_go(tmp_path):
    out = _script(tmp_path, CHECK + """
import os, time
await prime({'a.txt': 'one'})
a, b = socket.socketpair(); a.setblocking(False); b.setblocking(False)
t = asyncio.create_task(server._handle(asyncio.get_running_loop(), b))
await asyncio.get_running_loop().sock_sendall(a, (json.dumps({'mode': 'check',
    'active_slug': 'alpha', 'command': 'echo $$ > pid.tmp; mv pid.tmp pid; sleep 20',
    'timeout': 30}) + '\\n').encode())
await begun('pid')
pid = int((root / 'alpha' / 'pid').read_text())
a.close()                                     # the operator stopped the item
t0 = time.monotonic()
out['dropped'] = await drop()
out['took'] = time.monotonic() - t0
await asyncio.sleep(0.2)
try:
    os.kill(pid, 0); out['alive'] = True
except ProcessLookupError:
    out['alive'] = False
""")
    assert out["dropped"][0]["ok"] and out["took"] < 5
    assert out["alive"] is False


async def test_a_finished_items_copy_goes_last(tmp_env, monkeypatch):
    """Its check runs in the copy, its edits come home, then the copy is deleted. The merge
    and its tests hold a copy of their own, sent from what came home."""
    async def applied(*a, **k):
        return {}
    monkeypatch.setattr(gt.workspace_xfer, "apply_guest_writes", applied)
    b = Box(monkeypatch)

    async def serve(spec):
        if spec.get("mode") == "check":
            yield {"type": "check", "ok": True, "output": "exit 0 · 0.10s\nfine"}
            return
        async for ev in b._ok(spec):
            yield ev
    b.serve = serve
    monkeypatch.setattr(gt, "is_work_key", lambda slug: "--" in slug)
    monkeypatch.setattr(gt, "project_of", lambda slug: slug.split("--")[0])

    async def open_gate(tool, args, **kw):
        return None
    monkeypatch.setattr("backend.permissions.gate", open_gate)
    for key in ("alpha--i1", "alpha--merge"):
        async with gt.hold_workspace(key):
            await turn(1, slug=key)
            res = await plan_checks.run(key, "make test")
            assert res["ok"] is True
    want = [(m, k) for k in ("alpha--i1", "alpha--merge")
            for m in ("prime", None, "check", "pull", "drop")]
    assert [(s.get("mode"), s["active_slug"]) for s in b.specs] == want


TURN = """
import os
from backend.agent.tools import registry
async def run_turn(cid, system_prompt, history, **kw):
    yield {'type': 'tool_call', 'name': 'run_code'}
    try:
        await registry._load_handler('run_code')(
            command='echo $$ > pid.tmp; mv pid.tmp pid; sleep 20', timeout_seconds=30)
    except asyncio.CancelledError:
        state['cancelled'] = True
        raise
    yield {'type': 'final', 'content': 'done'}
server.run_turn = run_turn
def alive(pid):
    try:
        os.kill(pid, 0); return True
    except ProcessLookupError:
        return False
"""


def test_a_stopped_turn_ends_its_quiet_command(tmp_path):
    """`cntrl stop` said stopped while the command ran on in the box until its own time
    limit: the guest only noticed the closed connection when it next had something to say."""
    out = _script(tmp_path, CHECK + TURN + """
await prime({'a.txt': 'one'})
a, b = socket.socketpair(); a.setblocking(False); b.setblocking(False)
t = asyncio.create_task(server._handle(asyncio.get_running_loop(), b))
await asyncio.get_running_loop().sock_sendall(a, (json.dumps(
    {'conversation_id': 1, 'system_prompt': '', 'active_slug': 'alpha'}) + '\\n').encode())
await begun('pid')
pid = int((root / 'alpha' / 'pid').read_text())
out['before'] = alive(pid)
a.close()
await asyncio.wait_for(t, 5)
await asyncio.sleep(0.2)
out['after'], out['cancelled'] = alive(pid), state.get('cancelled')
""")
    assert out == {"before": True, "after": False, "cancelled": True}


def test_a_turn_that_is_waited_for_runs_to_its_end(tmp_path):
    out = _script(tmp_path, CHECK + """
async def run_turn(cid, system_prompt, history, **kw):
    yield {'type': 'token', 'text': 'a'}
    await asyncio.sleep(0.3)
    yield {'type': 'final', 'content': 'done'}
server.run_turn = run_turn
out['ev'] = await ask({'conversation_id': 1, 'system_prompt': '', 'active_slug': 'alpha',
                       'workspace_tar_b64': tar({'a.txt': 'one'})})
""")
    assert [e["type"] for e in out["ev"]] == ["workspace", "token", "final", "staged"]
