# Changelog

## Unreleased (dev)

A shorter terminal client, `cntrl` for scripts and other agents, an install that
asks three things, servers without KVM, and teams of agents that check their own
work.

### Before you upgrade

- `cntrl server upgrade`, or run the installer again. Your settings and data
  stay. A Gitea that is already set up stays on; a new install gets one only with
  `--gitea`.
- On a server without KVM, projects set to the shared VM and chats outside a
  project now run, each in a Docker container of its own.
- An approved network host goes on the project's security profile, so every
  project on that profile can reach it. Lists that projects had were moved to
  their profile; nothing was dropped.
- Sandbox sizes and limits follow the machine's RAM and CPUs unless you set them.
- `/permissions` is now `/mode`, and `/new-panel` is `/tile`. The old names still
  work.

### Installing

- One command does it. The root step is one question, says what it will do, and
  ends with what it changed and how to undo it. The install then goes on by
  itself.
- Setup asks for a login and a model provider, nothing else. The key is tested
  first, then you pick from the models it can really use. A local model server on
  the same machine is offered first. The web setup page asks the same.
- KVM is no longer needed. A machine without it uses Docker, and a machine with
  neither is offered Docker.
- Ports that are taken are stepped around. Disk space is checked before anything
  is downloaded.
- Less goes on your system: Node is a private copy when the system has no good
  one, so is Python with `--private-python`, and rclone is not installed until
  you want backups.
- At the end the client on the server is logged in, and one link signs your
  browser in.
- `cntrl server doctor`, `setup`, `link`, `restart`, `logs` and `upgrade` look
  after the server from its own terminal. The doctor asks the running service
  where agents would run and gives one command for each problem.

### The terminal client

- `/help` fits an 80x24 terminal: 18 commands and the keys that matter.
  `/help all` has the rest, and everything still works when typed.
- One login form on the first start, with the server filled in: your password, or
  the line from the web app.
- `/new`, `/sessions`, `/project` and `/model` work while an agent does. The turn
  goes on, on the server.
- `/project <name>` in a chat that has begun starts a new chat there.
  `/project move <name>` moves the chat.
- The status row says what waits for you and how many runs work elsewhere.
- A waiting request shows why the agent asks, in its own words.
- When a model provider is busy, the running line says so and counts down.

### Scripts and other agents

- New commands: `cntrl run`, `ps`, `wait`, `show`, `send`, `stop` and `inbox`,
  with `--json` and fixed exit codes. `cntrl run --each FILE` runs one agent for
  each line of a file.
- `CNTRL_SERVER` and `CNTRL_TOKEN` log a program in without a saved login;
  `cntrl login --print-token` makes the token.
- "Add agent" under Settings > Access makes a token for another agent. It can
  start runs and control only its own; it cannot approve anything.

### Agents and teams

- An agent can start many others at once, go on working, and collect their
  results. Each result keeps what CNTRL recorded apart from what the agent
  claims. An agent can work in a copy of the project, to merge or drop
  afterwards.
- A plan's item can have a check command that must pass before "done" counts. An
  item that changed nothing and ran nothing is asked why. Reviewers can send work
  back, and the merged branch is tested before you get the pull request.
- An agent can bring its own list of items for a plan, and add, change, cancel or
  retry items while it runs. A plan that a restart cut off says so, and one step
  resumes it.
- Turns, jobs and plans wait for room instead of failing, and say what they wait
  for.
- Runs say how they ended. A failed or stopped run keeps its reason and is marked
  in Runs, the task board and the job tree.
- Long turns finish more often: long results are cut in the middle, an empty
  reply is asked for once more, and code that was edited but never run gets one
  reminder.
- When a chat gets too long for its model, the summary keeps the first task and
  is sized for that model.
- Research names each page it could not read, keeps the links to its sources, and
  reads past the first part of a page.
- File edits say what is nearest when the text is not found, take several edits
  at once, and keep Windows line endings. Search sees what this turn wrote.
- A shorter prompt, and at most 11 tools listed at the start of a turn.

### Models

- A provider that refuses calls because it is busy is waited for, up to 10
  minutes, and the chat says so. In a plan this costs no attempt.
- DeepSeek gets its own reasoning back, as its API requires for tool use. The
  reasoning is stored with the answer, sent to DeepSeek only, and never shown.

### Sandboxes

- A lost sandbox loses no files that were handed over, and says why it was lost.
  Work that could not be saved fails, and is not called done.
- An agent that calls a tool it was not given is refused by the server, and the
  refusal is logged.

### The web app

- Pinned projects, right-click menus and a title search in the sidebar. "Deep
  search" reads the text of messages.
- A home page for each project: a composer, recent chats, instructions that go
  into every prompt, context files, memory and schedules.
- A chat's top bar opens a side panel with the project's security settings, its
  files (with a viewer and an editor) and its runs.
- Files you save there pass the same checks as an agent's writes.
- Agents: click one to chat with it. Import skills from a link, a folder or a
  zip; they stay off until you grant them.
- Security starts with what waits for you. Each request leads with a summary the
  agent must write, with Deny, Inspect and Approve.
- Network shows the last 30 decisions with their profile, and a page with all of
  them.
- One searchable drop-down everywhere, with full keyboard use.

### New settings

`CNTRL_VM_BOX_WAIT_SECONDS`, `CNTRL_DOCKER_CHAT_BOX_MEM_MB`,
`CNTRL_MODEL_BUSY_WAIT_SECONDS`, `CNTRL_UNKNOWN_MODEL_CONTEXT`,
`CNTRL_PLAN_CHECK_TIMEOUT`, `CNTRL_PLAN_CHECK_TRIES`, `CNTRL_PLAN_REVIEW_ROUNDS`,
`CNTRL_AGENTS_MAX_WORKING` (how many agents work at once on the whole server) and
`CNTRL_AGENTS_MAX_BATCH`. `CNTRL_PLAN_MAX_CONCURRENT` is now sized from the
machine. The [README](README.md#settings) says what the common ones do.

## 0.1.0 (2026-11-10)

First public release, under the Apache License 2.0. The project was called
Jav3 (internally Jarvis) until this version; see
[Upgrading from Jav3](#upgrading-from-jav3). The version is in
`backend/version.py`; `/api/health`, `doctor`, the installer and
`cntrl --version` report it.

### Runtime and VMs

- Every agent turn runs its loop inside a disposable sandbox with no model
  key, no database and no secrets. There is no host-side agent loop.
- The default sandbox is one shared KVM guest, reachable from the host only
  over vsock, booted from a read-only golden image with a fresh overlay on each
  start. `vm/build_base.sh` builds the image (Debian, with Python, Node, npm,
  git and pytest); a versioned rebuild and a monthly timer unit are included (the installer
  does not install the timer).
- Boxes (`CNTRL_VM_BOXES_ENABLED`, off by default): a project can run in a VM
  or a Docker container of its own, chosen per security profile or per project
  ("Runs in"), or join another project's box. Idle project boxes stop after 10
  minutes; a RAM budget caps how many run at once, and an idle box gives way to
  a turn that needs the room.
- A hardened Docker runtime for boxes: no network interface, rootless or
  user-namespace remapping supported, all capabilities dropped, read-only root,
  memory and process limits, and the host reached only over two unix sockets.
  `backend.cli docker-setup` (run by the installer when Docker works) builds the
  image and switches it on. On a host without KVM, projects set to their own
  container can still run turns.
- Service boxes for background services an agent asks for and you approve,
  with an optional relay to loopback or a dedicated LAN address.
- Image variants: `main` and `desktop` (a screen and a browser), extra packages
  through approved package requests, and environment requests that move a
  project onto an image or propose a new one.
- A live view of a desktop box in the web app (noVNC); clicking the screen
  takes control from the agent until you hand it back.
- A memory guard: code and screenshots run in a capped memory group, so an
  out-of-memory browser no longer kills the turn, and a lost guest's cause is
  reported.
- An operator shell into the shared guest (a Terminal panel and
  `backend.cli guest-shell`).
- The VMs page and `/vms`: each box's state, projects, RAM, idle timer and
  history, with restart, stop and a cleanup of leftover processes.
- Process and connection telemetry from each box, checked against the host's
  own view; unexpected processes raise alerts.

### Network and egress

- Egress is off by default; a fresh install leaves the sandbox with no network.
- With egress on, the only route out is a host proxy behind an nftables floor
  that drops the LAN and anything bypassing the proxy, with DNS through a
  logged host resolver.
- Security profiles carry the network rule (ask about each new site, allow new
  sites, or no network), allow and deny lists, secret grants and where projects
  run; each project keeps its own lists on top. One profile is the default and
  is set at first run.
- New hosts wait in an approval queue: allow always, allow for an hour, or
  deny, onto the project's own list.
- A triage reviewer ("Auto review", on by default): an isolated model call with
  no tools that clears routine queue items and flags the rest. A separate
  egress auto mode (off by default) can allow hosts for a limited time.
- Byte metering, a live network feed, and an automatic cut of a host on
  exfiltration-shaped traffic (volume, entropy, cadence); a cut can be undone.
- `{{secret:NAME}}` placeholders injected on the wire for plain HTTP, only for
  secrets the project is granted. HTTPS is tunnelled, not inspected.
- Per-project LAN access to listed addresses, off by default.

### Tools, approvals and permission modes

- Tools are folders (`tools/<name>/TOOL.md` and a handler) that reload on edit.
  The model sees a core of ten tools plus a `tools` loader; the rest load by
  section on demand, and old tool names still work.
- Tool arguments are checked against the schema and the handler, and a
  misspelled key is named back to the model.
- Permission modes per chat: safe-yolo (the default), auto (a context-free
  judge reviews each write or command and risky ones ask), ask (every write or
  command asks), and yolo (every request is approved as it is made and logged).
  Yolo needs a password login and a confirmation; shift+tab never reaches it.
  "Always allow" rules are per project and revocable.
- `ask_user`: the agent asks you one or more questions and waits.
- Approval queue for packages, environments and images, skill installs,
  services, git requests, published pages, memory notes and held journal lines.
  Deciding a request clears its alert.
- Skills: write them in the web app, import one from a folder, a .zip or a
  GitHub link (pinned, ungranted), or approve one an agent asks for.
- `report_harness_fault`: the agent reports a tool that misbehaves; reports
  get their own list in the queue.

### Security events and logs

- Security events record the run, conversation and box that caused them, are
  grouped one card per run, and have tiers, coalesced repeats, rate limits and
  per-kind notification settings. Rules can file normal work quietly.
- Do not disturb in the web app and the terminal (`/dnd`).
- Actions on an alert: revert a file, un-cut a host, allow a program.
- Logs: transcripts, the model calls log with gateway refusals, token and cost
  totals, and captured model context (on by default, compressed, kept 7 days,
  adjustable, with a storage warning). Incognito chats capture nothing.
- Box history for each box's starts, stops and actions.

### Memory

- File-backed memory: a persona, standing notes, user and environment files,
  assembled into each turn's context with your rules restated last.
- Notes the agent writes are pending until you approve them on the Memory
  page; a write onto an approved note becomes a proposal with a diff; deleted
  notes go to a trash you can restore from.
- Taint: a note written in a turn that read outside content (web, screen,
  files, another agent's report, network bytes) carries a warning naming the
  source, and taint passes from child agents to their parent.
- Always-loaded files: you choose which project files ride every prompt, and a
  tainted turn's change to one is held for approval.
- Notes that would weaken a guard are refused.

### Projects, git, Gitea and orchestrator PRs

- Every project is a git repo from creation. Agent writes land at once through
  one host chokepoint that refuses path escapes and stored secret values, with
  advisory diff checks that raise security events.
- Commits, remotes and pushes wait for approval; a new commit request replaces
  the pending one. Harness files stay out of commits.
- Edit history: every batch of agent writes is kept on a hidden ref and handed
  home about every minute during a turn; `/history` and `/undo` bring files
  back.
- Committed work is served read-only over HTTP with your login
  (`git clone http://<host>:<port>/git/<slug>`); `/pull` prints the commands.
- GitHub remotes with a `GITHUB_TOKEN` secret.
- Gitea on the host (`backend.cli gitea-setup`, run by the installer): agents
  file pull requests from `agent/*` branches with `git_push_request`, you merge
  them on the Git page; other accounts get read access to every repo.
- Orchestrator plans can run items on branches and end in one pull request you
  approve; approving merges it into main.
- Projects have a trash with restore.

### Agents, plans and schedules

- Agents are folders with a prompt, tools and model; sub-agents, throwaway
  copies (`spawn_temp_agent`) and agent presets (`/persona`).
- The orchestrator turns a request into a plan of items run by agents that can
  message each other, with soft dependencies, per-item round caps, retries and
  a Plan panel.
- Operator messages into a running turn; a turn that died can be resumed.
- A tree of every running chat, plan, schedule and sub-agent, in the web app
  and the terminal.
- Schedules the agent proposes start paused until you approve them; deleted
  schedules go to a trash.
- Providers from the models.dev catalogue (OpenAI-compatible APIs, local
  servers, Anthropic and Google adapters), keys kept on the host, model choice
  per chat, agent and schedule, and a plain warning when a provider's balance
  runs out.

### Research, search and web reading

- `web_read` fetches pages host-side behind an SSRF guard, with no silent cut
  (`#part=N`), fallbacks for thin pages, and PDFs a slice at a time; a scanned
  PDF page comes back as an image for a model that takes images.
- Web search through a SearXNG instance you run (not installed by the
  installer). It reports degraded engines, leaves out off-topic results and
  asks again without the engines that gave junk; `doctor` checks it.
- A research pipeline (scout, readers, synthesis) that stops on junk results.
- `headless_browser` (with boxes on) for pages that need JavaScript, and
  `screenshot` to render a page or a project file.

### Published pages

- An agent can ask to publish a static page from its project. After you
  approve it, `cntrl-pages.service` (port 8090) serves the snapshot to anyone
  with the link, under a sandbox CSP that keeps it away from your session.

### Web app

- Work: the chat with its project's windows beside it (up to four), slash
  commands, inline approvals and questions, a running view of tool steps, and a
  stop menu for this project or everything.
- Pages for Agents, Security (queue, network, profiles, secrets, logs,
  persistent processes), VMs, Tools, Settings (Models, Alerts, Access, System),
  Memory, Schedules, Git and a terminal-style Shell.
- One shared event stream per browser, whatever the number of tabs.
- Phone layouts.
- A restyle in the look of the project's website, with self-hosted fonts.

### Terminal client

- `cntrl` (formerly `jav3`): a full-screen client with tabs and tiles, an
  agents drawer and a sessions drawer, a sidebar, the model's thinking under
  ctrl+o, and `/security` and `/vms` pages.
- Logs in with a chat-only device code or a password session.
- `/local` chats run file and shell tools on the client's own machine, asking
  before every write and command.
- Updates itself from its server (`/update`, `cntrl update`), and `/restart`
  keeps open tabs and chats.
- Themes (built-in and your own), `/screenshot`, `/export`, `/transcript`,
  `/pull`, `/helper`, `/history`, `/undo`, `/dnd`, `/resume`.
- Says when the connection or the model has gone quiet, and re-attaches to a
  turn after a dropped stream.

### Computer and browser use

- `jav3-desk` pairs a macOS or Linux computer: screenshots with a list of
  clickable elements, clicks by element, description or coordinates, typing,
  keys and opening apps. Server-side grants sit under a ceiling set at the
  computer; shell stays off until allowed at its keyboard; `jav3-desk panic`
  stops everything. Locked or sleeping screens are refused.
- A Chromium extension pairs a browser with per-project Read and Act grants,
  its own window, per-site consent and real mouse clicks.
- A grounding model finder (Settings > Access) tests which enabled image
  model clicks best on labelled test screens; a screenshot sent to it is logged as a security event.
- Nothing is on until you pair and grant.

### Voice

- An experimental `/voice` page: wake word, interruption, a local fast model
  tier, music and a projector. It needs the separate `voicebox` speech sidecar
  on a GPU machine, set up by hand (docs/voice.md), and HTTPS for the
  microphone.

### Install, upgrade and the rename

- A one-line bootstrap (`scripts/bootstrap.sh`) and a re-runnable installer
  with a read-only check (`--check`, `--json`, `--target` for another
  machine), one root phase that installs only missing packages and never
  upgrades installed ones, named second instances (`--name`), a chosen port
  and state directory, and state migration from another host (`--from`). A new
  named instance gets its own state directory and its own pages and Gitea
  ports; one that already exists keeps what it had.
- First-run setup in the terminal or a browser (a one-time link), and
  `backend.cli doctor` (with `--json`) for what is still missing.
- `docs/AGENT-INSTALL.md`: a guide and a prompt for a coding agent to do the
  install for you.
- Device login by a single-use code; device tokens expire after 90 days, or 30
  unused, and revoking one stops its running turns. Failed logins are
  throttled.
- Backups of the state directory with rclone, hourly once a remote is set;
  secrets only through an rclone crypt remote.
- The server advertises itself on the LAN over mDNS.
- The rename to CNTRL, with the old names still working (below).

### Upgrading from Jav3

Update the old checkout and run `scripts/install.sh` (or the bootstrap, which
picks up `~/jarvis`). `bash scripts/install.sh --rename-only` does only the
move below, installs the new units and restarts.

- The old user units (`jarvis.service`, `jarvis-pages.service`,
  `jarvis-backup.*`, `jarvis-image-rebuild.*`, or `jarvis-<name>-…`) are
  stopped, disabled and removed, their drop-ins moved, and the `cntrl` units
  installed. An installed image-rebuild timer comes back as
  `cntrl-image-rebuild.*`.
- Gitea's `jav3-gitea-<port>.service` becomes `cntrl-gitea-<port>.service` on
  the same data.
- `~/.config/jarvis` moves to `~/.config/cntrl` and `~/.local/share/jarvis` to
  `~/.local/share/cntrl` when the install uses those default locations and the
  new directory holds none of the server's files. Nothing is overwritten;
  anything left behind is named. The old state path stays as a symlink to the
  new one.
- `JARVIS_` lines in the env file become `CNTRL_` (the old file is kept as
  `env.bak`), and `CNTRL_INSTANCE_NAME=jav3` keeps the server answering as
  `jav3.local`.
- `JARVIS_*` settings are still read when the `CNTRL_*` one is unset, and the
  app runs from the old directories until they are moved.
- The `jav3` command stays as a second launcher, and the server still serves
  `/cli/jav3` and `/cli/jav3-browser.zip`. The new terminal client installs
  into `~/.local/share/cntrl-cli` and moves `~/.config/jav3` to
  `~/.config/cntrl` on first start; into the server's own `~/.config/cntrl`
  on the same machine its files move one by one, a name already there winning,
  so you stay logged in. The computer-use desktop client's `desk*` files follow.
- The computer-use client is `cntrl-desk` (`/cli/cntrl-desk`). A saved
  `jav3-desk` file and `/cli/jav3-desk` keep working, and its service keeps the
  name `jav3-desk.service` (`local.jav3.desk` on macOS) so an installed one is
  replaced, not doubled.
- The session cookie, the device token prefix, the database file
  (`jarvis.db`) and the Gitea bot account keep their names, so logins and
  paired devices stay valid.
