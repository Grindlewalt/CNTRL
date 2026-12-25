"""A scripted guest for tests that run many agents: everything around the model loop
is real (broker_dispatch, the registry, the handlers, agents_run, run_agent_turn,
the slots, the budgets), only the loop itself is a script.

    async def worker(g):                     # g: one turn
        await g.call("write_file", ...)      # a brokered call, as the gateway makes it
        return "the answer"

    guest = Guest(monkeypatch, lambda g: worker)       # picks the script of a turn

A brokered call runs in a task with an empty context, as a call that came over the
wire does: nothing reaches it but what the turn's envelope carries."""
import asyncio
import contextvars
import io
import json
import tarfile

from backend import worktrees
from backend.agent import budget as budget_mod
from backend.vm import broker, guest_turn as gt, workspace_xfer


class Turn:
    def __init__(self, cid, system, history, op, names, where=None):
        self.cid, self.system, self.op, self.names = cid, system, op, names
        self.where = where                # the project, or the copy of it, it works in
        self.history = list(history)
        self.task = history[-1]["content"]
        self.events: asyncio.Queue = asyncio.Queue()
        self._n = 0

    async def call(self, tool: str, _result: str | None = None, **args) -> str:
        """Run a host tool; with `_result`, one that ran in the guest and gave that."""
        self._n += 1
        cid = f"c{self._n}"
        self.events.put_nowait({"type": "tool", "id": cid, "name": tool, "args": args})
        out = _result
        if out is None:
            t = asyncio.create_task(broker.broker_dispatch(self.op, tool, args),
                                    context=contextvars.Context())
            broker.track_inflight(self.op, t)
            out = (await t)["result"]
        self.events.put_nowait({"type": "tool_result", "id": cid, "name": tool, "result": out})
        return out

    async def agents(self, _action: str, **args) -> str:
        return await self.call({"batch": "spawn_batch"}.get(_action, f"agents_{_action}"), **args)

    async def write(self, files: dict[str, str | bytes | None]) -> dict:
        """What the guest's write buffer brings home: files, and None = deleted."""
        buf = io.BytesIO()
        gone = json.dumps([p for p, b in files.items() if b is None])
        members = {**{p: b for p, b in files.items() if b is not None},
                   workspace_xfer.DELETED_MEMBER: gone}
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for name, data in members.items():
                data = data.encode() if isinstance(data, str) else data
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
        for p in files:                   # the guest had them: a deletion is honored
            f = worktrees.resolve(self.where).dir / p
            if f.is_file():
                workspace_xfer.note_shipped(self.where, p, f.read_bytes())
        return await workspace_xfer.apply_guest_writes(self.where, buf.getvalue(), self.op)

    def say(self, text: str) -> None:
        self.events.put_nowait({"type": "token", "text": text})

    def spend(self, tokens: int) -> bool:
        """One model call of this size. True when the budget is gone."""
        b = budget_mod.get(self.op)
        b.add({"prompt_tokens": tokens, "completion_tokens": 0})
        return b.over()


class Guest:
    def __init__(self, monkeypatch, pick):
        self.turns: list[Turn] = []
        self.pick = pick
        self.now = self.most = 0          # turns at work, and the most there were
        monkeypatch.setattr(gt, "guest_turn", self._turn)

    def of(self, word: str) -> list[Turn]:
        return [t for t in self.turns if word in t.task]

    async def _turn(self, conversation_id, system_prompt, history, *, tool_specs=None,
                    op_id=None, envelope=None, **kw):
        names = {s["function"]["name"] for s in tool_specs or []}
        g = Turn(conversation_id, system_prompt, history, op_id, names,
                 envelope.work_key or envelope.active_project)
        self.turns.append(g)
        owns = budget_mod.get(op_id) is None
        if owns:
            budget_mod.register(op_id, budget_mod.current() or budget_mod.Budget(10**9, 10**9))
        envelope.granted = frozenset(names)         # as the real one does
        broker.register_turn(envelope)
        run = asyncio.create_task(self.pick(g)(g))
        run.add_done_callback(lambda _: g.events.put_nowait(None))
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            while (ev := await g.events.get()) is not None:
                yield ev
            out = run.result()            # the answer, or (the answer, its reasoning)
            out, *why = out if isinstance(out, tuple) else (out,)
            stop = {"stop": "budget"} if budget_mod.get(op_id).over() else {}
            yield {"type": "final", "content": out, **stop, **({"reasoning": why[0]} if why else {})}
        finally:
            self.now -= 1
            run.cancel()
            broker.cancel_inflight(op_id)
            broker.release_turn(op_id)
            if owns:
                budget_mod.release(op_id)


def results(text: str) -> dict[int, dict]:
    """The result lines of a wait/cancel/inbox text, by agent id."""
    rows = [json.loads(ln) for ln in text.splitlines() if ln.startswith('{"id"')]
    return {r["id"]: r for r in rows}
