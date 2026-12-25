"""A small CNTRL server for the headless commands' tests: the run API of
docs/simple-contract.md (POST /api/chat, /result, /stream, /message, /stop, /asks,
/answer, /chat/agents) over real HTTP on 127.0.0.1, so a test can run the client in this
process or as a process of its own (ctrl+c, an open stdin).

Each run plays a script, a function of its Turn, in a thread of its own, and goes on
whoever listens: like the real server, a stream has no replay, ends with `final` or
`error`, and is one `idle` where nothing runs."""
import json
import queue
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEYS = ("id", "parent_id", "kind", "status", "title", "agent", "project", "model",
        "started_at", "ended_at", "final", "error", "needs", "cost_usd")
DROP, END = object(), object()
WAIT_S = 20.0


class Stopped(Exception):
    pass


class Turn:
    def __init__(self, srv, run: dict, body: dict) -> None:
        self.srv, self.run, self.body = srv, run, body
        self.subs: list[queue.Queue] = []
        self.stop, self.answer, self.go = (threading.Event() for _ in range(3))
        self.answers: list[dict] = []
        self.inbox: list[str] = []

    @property
    def id(self) -> int:
        return self.run["id"]

    def pub(self, *events) -> None:
        for ev in events:
            for q in list(self.subs):
                q.put(ev)

    def token(self, text: str) -> None:
        self.pub({"type": "token", "text": text})

    def tool(self, name: str, **args) -> None:
        self.pub({"type": "tool", "id": "1", "name": name, "args": args},
                 {"type": "tool_result", "id": "1", "name": name, "ok": True, "result": "r"})

    def wait(self, ev: threading.Event | None = None) -> None:
        """Until the test sets `ev` (default: .go); a stop ends it."""
        ev = ev or self.go
        end = time.monotonic() + WAIT_S
        while not ev.is_set():
            if self.stop.is_set():
                raise Stopped
            assert time.monotonic() < end, "the test never let this run go on"
            time.sleep(0.005)

    def watched(self) -> None:
        """Until someone streams this run (again)."""
        end = time.monotonic() + WAIT_S
        while not self.subs and time.monotonic() < end:
            time.sleep(0.005)

    def settle(self, status: str, **more) -> None:
        self.run.update(status=status, ended_at="2026-12-24 10:01:00", **more)

    def done(self, text: str, publish: bool = True, **ev) -> None:
        self.settle("done", final=text, cost_usd=0.01)
        if publish:
            self.pub({"type": "final", "content": text, "conversation_id": self.id, **ev})

    def fail(self, message: str) -> None:
        self.settle("failed", error=message)
        self.pub({"type": "error", "message": message})

    def drop(self) -> None:
        """Every open stream breaks; the run goes on."""
        self.pub(DROP)
        self.subs.clear()

    def ask(self, question="Which database?", options=("Postgres", "SQLite"), cid=None, **more):
        """Ask and wait for the answer, as operator_ask does."""
        aid = f"ask_{self.id}"
        item = {"id": aid, "conversation_id": cid or self.id, "kind": "question",
                "label": "Fix login",
                "questions": more.pop("questions", None) or [
                    {"question": question, "options": list(options), "multi_select": False}],
                **more}
        self.srv.asks[aid] = (item, self)
        if cid is None:
            self.run.update(status="needs_you", needs=f"waiting on your answer: {question}")
        self.pub({"type": "ask_user", "agent": "Fix login", **item})
        try:
            self.wait(self.answer)
        finally:
            self.srv.asks.pop(aid, None)
        self.run.update(status="running", needs=None)
        return self.answers[-1]


def simple(turn: Turn) -> None:
    turn.done(f"answer to {turn.body['message']}")


class RunServer:
    """`scripts`: one per POST /api/chat, in order; then `script` plays for the rest."""

    def __init__(self) -> None:
        self.token = "jvd_x"
        self.script = simple
        self.scripts: list = []
        self.refuse: list[tuple[int, str]] = []     # POST /api/chat answers these first
        self.runs: dict[int, dict] = {}
        self.turns: dict[int, Turn] = {}
        self.asks: dict[str, tuple[dict, Turn]] = {}
        self.posts: list[dict] = []
        self.messages: list[tuple[int, str]] = []
        self.answers: list[tuple[int, dict]] = []
        self.stops: list[int] = []
        self.calls: list[str] = []
        self.auth: list[str | None] = []
        self.hang_post = self.hang_stop = 0.0       # seconds before those are answered
        self.no_header = False                      # a server before X-Conversation-Id
        self.away = 0                               # this many requests die unanswered
        self.most = 0                               # the most runs there were at one time
        self.message_409 = False
        self.asks_500 = self.nodes_500 = False
        self.person = True                          # False: the token is an agent's
        self.codes = {"C" * 43: "jvd_new"}          # what POST /api/devices/login redeems
        self.transcript: list[str] = []             # what was said, as /messages has it
        self.lock = threading.RLock()
        srv = self

        class Handler(_Handler):
            server_of = srv
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.address = f"127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        for t in self.turns.values():
            t.stop.set()
        self.http.shutdown()
        self.http.server_close()

    def add(self, **more) -> dict:
        """A run that is simply there."""
        with self.lock:
            rid = more.pop("id", None) or max(self.runs, default=11) + 1
            run = self.runs[rid] = {**dict.fromkeys(KEYS), "id": rid, "kind": "chat",
                                    "status": "done", "title": f"run {rid}",
                                    "started_at": "2026-12-24 10:00:00", **more}
            return run

    def running(self) -> int:
        return sum(1 for t in self.turns.values() if t.run["ended_at"] is None)

    def begin(self, body: dict) -> Turn:
        with self.lock:
            cid = body.get("conversation_id")
            if cid is None:
                run = self.add(title=body["message"][:40], project=body.get("project"),
                               agent=body.get("agent"), model=body.get("model"))
            else:
                run = self.runs[cid]
            run.update(status="running", ended_at=None, final=None, error=None, needs=None)
            turn = self.turns[run["id"]] = Turn(self, run, body)
            self.most = max(self.most, self.running())
            script = self.scripts.pop(0) if self.scripts else self.script
        q: queue.Queue = queue.Queue()
        turn.subs.append(q)
        turn.first = q

        def play() -> None:
            try:
                turn.pub({"type": "start", "conversation_id": turn.id})
                script(turn)
            except Stopped:
                text = "[Request interrupted by the operator]"
                turn.settle("stopped")
                turn.pub({"type": "final", "content": text, "conversation_id": turn.id})
        threading.Thread(target=play, daemon=True).start()
        return turn

    def until(self, cond, seconds: float = 10.0) -> bool:
        end = time.monotonic() + seconds
        while not cond():
            if time.monotonic() > end:
                return False
            time.sleep(0.01)
        return True


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_of: RunServer

    def log_message(self, *a) -> None:
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionError, socket.timeout):
            pass

    def answer(self, status: int, data, headers=()) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def sse(self, q: queue.Queue, turn: Turn | None = None, headers=()) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("transfer-encoding", "chunked")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.close_connection = True

        def chunk(text: str) -> None:
            data = text.encode()
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()
        try:
            while True:
                try:
                    ev = q.get(timeout=0.1)
                except queue.Empty:
                    chunk(": keepalive\n\n")
                    continue
                if ev is DROP:
                    self.connection.shutdown(socket.SHUT_RDWR)      # cut mid-body
                    return
                if ev is not END:
                    chunk(f"data: {json.dumps(ev)}\n\n")
                if ev is END or ev.get("type") in ("final", "error", "idle"):
                    self.wfile.write(b"0\r\n\r\n")
                    return
        except OSError:
            pass
        finally:
            if turn is not None and q in turn.subs:
                turn.subs.remove(q)

    def do_GET(self) -> None:
        self.route("GET")

    def do_POST(self) -> None:
        self.route("POST")

    def route(self, method: str) -> None:
        srv = self.server_of
        path, _, query = self.path.partition("?")
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        body = json.loads(raw) if raw else {}
        srv.calls.append(f"{method} {self.path}")
        srv.auth.append(self.headers.get("authorization"))
        if srv.away:
            srv.away -= 1
            self.close_connection = True
            return
        if path == "/api/devices/login":
            token = srv.codes.pop(body["code"], None)
            return self.answer(200, {"ok": True, "token": token, "scope": "agent"}) if token \
                else self.answer(401, {"detail": "invalid or expired login code"})
        if self.headers.get("authorization") != f"Bearer {srv.token}":
            return self.answer(401, {"detail": "not authenticated"})
        parts = path.strip("/").split("/")
        rid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
        what = parts[3] if rid is not None and len(parts) > 3 else None
        if path == "/api/devices/whoami":
            return self.answer(200, {"username": "device:test"})
        if path == "/api/chat" and method == "POST":
            return self.post_chat(body)
        if path == "/api/chat/asks" and srv.asks_500:
            return self.answer(500, {"detail": "boom"})
        if path == "/api/chat/asks":
            return self.answer(200, {"items": [a for a, _ in srv.asks.values()]})
        if path == "/api/chat/agents" and srv.nodes_500:
            return self.answer(500, {"detail": "boom"})
        if path == "/api/chat/agents":
            active = [r for r in srv.runs.values() if r["status"] in ("running", "needs_you")]
            nodes = active if "scope=active" in query else [
                r for r in srv.runs.values() if r not in active]
            # the tree's own spelling of a node: no final/error, agent_slug
            return self.answer(200, {"nodes": [
                {**{k: r[k] for k in KEYS if k not in ("final", "error", "agent", "cost_usd")},
                 "agent_slug": r["agent"], "running": r["status"] == "running",
                 "role": "chat", "summary": ""} for r in nodes]})
        if path == "/api/chat/stop-all":
            hit = [i for i, t in srv.turns.items() if t.run["ended_at"] is None]
            for i in hit:
                srv.turns[i].stop.set()
            return self.answer(200, {"count": len(hit), "dry_run": False,
                                     "conversations": hit, "plans": []})
        if path == "/api/conversations":
            return self.answer(200, {"conversations": [
                {"id": i} for i in sorted(srv.runs, reverse=True)]})
        if parts[1] == "conversations" and what == "messages":
            return self.answer(200, {"messages": [{"role": "user", "content": m}
                                                  for m in srv.transcript]})
        if what == "stop" and rid not in srv.runs:
            return self.answer(200, {"stopped": False, "still_running": []})
        if rid is None or rid not in srv.runs:
            return self.answer(404, {"detail": "no such conversation" if rid else "Not Found"})
        turn = srv.turns.get(rid)
        live = turn is not None and turn.run["ended_at"] is None
        if what == "result":
            return self.answer(200, srv.runs[rid])
        if what == "stream":
            q: queue.Queue = queue.Queue()
            if not live:
                q.put({"type": "idle"})
                return self.sse(q)
            for item, t in list(srv.asks.values()):
                if t is turn:
                    q.put({"type": "ask_user", "agent": "Fix login", **item})
            turn.subs.append(q)
            return self.sse(q, turn)
        if what == "stop":
            srv.stops.append(rid)
            time.sleep(srv.hang_stop)
            if live:
                turn.stop.set()
            # a plan it launched is a run of its own, and goes on unless "tree" says so
            plans = [r for r in srv.runs.values() if r["parent_id"] == rid
                     and r["kind"] == "head" and r["ended_at"] is None]
            tree = bool(body.get("tree"))
            for r in [*plans, *(r for r in srv.runs.values() if r["parent_id"] in
                                {p["id"] for p in plans})] if tree else ():
                if r["status"] == "running":
                    r.update(status="stopped", ended_at="2026-12-24 10:01:00")
            return self.answer(200, {"stopped": live or (tree and bool(plans)),
                                     "still_running": [] if tree else [r["id"] for r in plans]})
        if what == "message":
            if not live or srv.message_409:
                return self.answer(409, {"detail": "no_turn_running"})
            srv.messages.append((rid, body["text"]))
            turn.inbox.append(body["text"])
            return self.answer(200, {"queued": True})
        if what == "answer":
            srv.answers.append((rid, body))
            if body["id"] not in srv.asks:
                return self.answer(404, {"detail": "no such pending question"})
            if not srv.person and srv.asks[body["id"]][0]["kind"] != "question":
                return self.answer(403, {"detail": "an agent token cannot answer a permission ask"})
            asker = srv.asks[body["id"]][1]
            asker.answers.append(body)
            asker.answer.set()
            return self.answer(200, {"ok": True})
        self.answer(404, {"detail": "Not Found"})

    def post_chat(self, body: dict) -> None:
        srv = self.server_of
        with srv.lock:
            srv.posts.append(body)
            no = srv.refuse.pop(0) if srv.refuse else None
        if no:
            return self.answer(no[0], {"detail": no[1]})
        cid = body.get("conversation_id")
        if cid in srv.turns and srv.turns[cid].run["ended_at"] is None:
            return self.answer(409, {"detail": "turn_in_progress"})
        turn = srv.begin(body)
        time.sleep(srv.hang_post)
        self.sse(turn.first, turn,
                 () if srv.no_header else [("x-conversation-id", str(turn.id))])
