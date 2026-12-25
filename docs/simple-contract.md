# Simple and strong: the CLI, setup and many agents (contract)

Base: branch `dev` at the commit that adds this file. Every agent starts with
`git reset --hard <that sha>` and touches ONLY what it owns below.

## What the operator asked for (2026-12-24)

- **A.** The CLI as powerful but as SIMPLE as possible. Today it is clunky and hard to navigate.
- **B.** Easy to use and easy to set up.
- **C.** The best results as an agentic harness: run lots of agents, and let agents orchestrate agents.
- Then it goes on a server with Docker and **no KVM**.
- GitHub keeps two branches, `main` and `dev`. **Never push.** Work stays on your local branch.

Nothing loses power: a merged or hidden command keeps working under its old name.

## The run object (server and client agree on this)

A run is any conversation that does work: a chat turn, a named agent, a plan, a plan item, a sub-agent.

```json
{"id": 12, "parent_id": null, "kind": "chat", "status": "running|needs_you|done|failed|stopped",
 "title": "...", "agent": null, "project": null, "model": "...", "started_at": "...", "ended_at": null,
 "final": null, "error": null, "needs": null, "cost_usd": 0.0123}
```

`final` is the last answer once `done`. `error` is set only when `failed`. `needs` is one line saying what it
waits for. A field with no value is null, never missing.

| Endpoint (`require_actor`) | Does |
|---|---|
| `GET /api/chat/{id}/result` | One run object. 404 for an unknown id |
| `GET /api/chat/agents?...&chats=1` | As today, plus plain chats that spawned nothing. Without `chats` nothing changes |
| `POST /api/chat` | Also answers with an `X-Conversation-Id` header |
| `POST /api/chat/{id}/stop` | Stops any run in the tree (chat, agent run, plan, plan item), not only chat turns |
| `GET /api/chat/asks` | `{"items": [{"id", "conversation_id", "kind": "question" or the permission kind, "label", "questions"}]}` |

**Token scope `agent`** (new, beside cli/desk/browser), for a program or another agent driving CNTRL. It reaches
what `cli` reaches, except: it never answers a permission ask (403), never sets a permission mode looser than
the default, and stops or messages only runs it started or their descendants. A person's `cli` token keeps
answering asks as today. Created from a full login only.

## The headless commands (client)

| Command | Does |
|---|---|
| `cntrl run [-d] [--agent S] [--project S] [--model M] [--plan] [--each FILE] [-j N] [--timeout SEC] PROMPT` | Waits and prints the answer. `-d` prints the id and leaves. `-` reads stdin. `--each` runs one prompt per line, N at a time (default 8). `--plan` hands it to the orchestrator |
| `cntrl ps [-a] [--project S]` | What is running or waiting; `-a` adds finished |
| `cntrl wait ID... [--any]` | Blocks until done, prints results |
| `cntrl show ID [-f]` | The result; `-f` follows it live |
| `cntrl send ID MESSAGE` | Into a running turn, or a new turn when idle |
| `cntrl stop ID... \| --all` | Stops runs |
| `cntrl inbox [answer ID CHOICE]` | Everything waiting for you |
| `cntrl server doctor\|setup\|restart\|logs\|upgrade\|link` | On the server machine only |

- Every one takes `--json`: run objects, an array for `ps` and `wait`, one JSON object per line for `show -f`.
  Answers go to stdout; tool lines and progress go to stderr.
- `CNTRL_SERVER` and `CNTRL_TOKEN` win over the saved login.
- Exit codes: 0 done, 1 client/network/server error, 2 usage, 3 run failed, 4 stopped, 5 needs an answer,
  6 not logged in or needs a full login, 124 timed out, 130 ctrl+c.
- `run` never waits forever on a question: it prints what is asked and exits 5; the run stays alive.
- Always send `project`, or `project_mode: "none"` (`"own"` with a named agent: its own project, or none), so parallel runs never follow the server's active project.

## The interactive client

- About 18 core commands in four groups; everything else still works and shows up when typed or under "all":
  Chat `/new /sessions /stop /retry /copy /export` · Agents `/agents /plan /waiting` ·
  Project `/project /undo /history` · Setup `/model /mode /login /status /help /exit`.
- Help fits one 80x24 screen; `/help all` and `/help <command>` have the rest.
- One word per thing: **tile** (not panel), **waiting** (not queue or review), **agent** (not persona).
- The status row says what is waiting and what is running. Escape always goes back where you came from.
- Starting a chat, switching chat, project or model works while a turn runs.

## Ownership

| Agent | Owns |
|---|---|
| B1 run API | The endpoints and token scope above: `backend/agenttree.py`, `backend/devicetokens.py`, `auth.py`, `devices_api.py`, the endpoint half of `backend/chat.py` (from the `/chat/running` route on), `permissions.may_set`; the token choice in the web Settings page |
| C1 commands | `clients/cntrl/cntrl`: `Command`, `PAGE_SPECS`, `_commands`, popup, palette, help, leader, `Picker`, and the network rows of `SecurityPage` |
| C2 first run and status | `clients/cntrl/cntrl`: `Home`, startup, login, the status row, prompt meta, the "waits for the turn" gate, going back; `clients/cntrl/install.sh` |
| C3 headless | `clients/cntrl/cntrl`: `parse_args`, `main`, `cmd_*`, `Renderer`, `run_turn`, credentials, new code placed just above `parse_args` |
| L1 loop | `backend/agent/loop.py`, `adapters.py`, `model.py` |
| L2 search, edit, context | `backend/codeindex.py`, `tools/{search_codebase,edit_file,list_files,read_file}`, `backend/compaction.py` and its call sites in the turn half of `chat.py` |
| L3 prompt and tool list | `backend/memory.py`, `backend/agent/tools/`, `docs/tool-map.md` |
| I1 installer | `scripts/install.sh`, `bootstrap.sh`, units, `backend/gitea_setup.py`, `docs/AGENT-INSTALL.md` |
| I2 Docker-only runtime | `backend/vm/`, `backend/orchestrator.py` (`job_workspace`), `backend/docker_setup.py`, box caps in `config.py` |
| I3 setup and doctor | `backend/cli.py`, `setup_api.py`, `doctor.py`, `frontend/src/pages/Setup.jsx` |
| O orchestration | `backend/plan.py`, `agents_run.py`, `agentmsg.py`, `tools/{orchestrate,spawn_agent,spawn_temp_agent,plan_*}` (starts after its audit) |

The integrator owns README, CHANGELOG, `docs/SELF.md`, SECURITY-RESIDUAL-RISK.md and `tests/tui_snapshots/`.
A tiny edit outside your part is fine when your change cannot work without it: say so in your report.

## Rules every agent keeps

- For a bug, write the failing test first and see it fail. Never weaken a test to make it pass. A test that pins
  behavior this contract changes on purpose may be updated: list each one and why.
- Run tests with the shared runner the brief names (it limits how many run at once on this Mac), your own and the
  directly related files only, never the whole suite. Split a slow set into parallel runs. Python 3.11 and up.
- Tests never touch the network or the real `~/.config`. DB tests use the `tmp_env` fixture and `init_db()`.
- Do not regenerate TUI snapshots: name the ones your change moves; the integrator regenerates and reads them.
- No model calls and no server access. Do not weaken a guard: write chokepoint, approvals, isolation, taint.
- Match the surrounding code: comment density, naming, plain-English comments. American spelling, sentence case.
- Commit on your branch, in small commits. Report under 500 words: what changed, tests run with results, tests
  updated and why, what you could not verify, and anything another agent or the docs must know.
