# CNTRL

CNTRL is a server you run yourself. It gives AI agents real work (code,
research, files, git, scheduled jobs) and keeps them contained while they do it.
The name is short for "controlled".

An agent works inside a sandbox: a virtual machine, or a locked-down Docker
container. The sandbox holds no API key, no secrets and no database. Those stay
on the server. When an agent wants something outside its sandbox (a model call,
a web page, a new network host, a git push), it asks the server. The server
checks the request, applies your rules and keeps a record.

You use it from a web app and from a terminal client, `cntrl`. Scripts and other
agents can use the same client.

The project was called Jav3 before version 0.1.0; see
[Upgrading from Jav3](#upgrading-from-jav3).

- [Install](#install)
- [The first five minutes](#the-first-five-minutes)
- [Scripts and other agents](#scripts-and-other-agents)
- [Where agents run](#where-agents-run)
- [Network access for agents](#network-access-for-agents)
- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Settings](#settings)
- [Security model](#security-model) and [known limitations](#known-limitations)

## Install

### What you need

- Linux on x86_64 or arm64, with apt (Debian, Ubuntu) or pacman (Arch). There is
  a branch for dnf (Fedora) that no test covers.
- About 4 GB of RAM. A Raspberry Pi 4 with 4 GB runs it. The installer checks
  the disk space before it downloads anything.
- A normal user account with systemd user services, not root.
- KVM or Docker, for the sandbox. The installer uses KVM when the machine has it
  and Docker when it does not. With neither, it offers to install Docker.
- An API key for a model provider, or a local model server such as Ollama.

### One command

Run this as the user the server will run as:

```sh
curl -fsSL https://raw.githubusercontent.com/Grindlewalt/cntrl/main/scripts/bootstrap.sh | sh
```

It gets the code into `~/cntrl` and starts `scripts/install.sh`. If git is
missing it installs that first, with `sudo`. A checkout that
is already there is updated and used. You can also clone the repository yourself
and run `bash scripts/install.sh` in it.

### What it asks

1. **May it run the root step?** It first lists what that step does. If you say
   yes, `sudo` asks for your password.
2. **A user name and a password** for CNTRL (at least 8 characters).
3. **A model provider and its key.** The key is tested, then you pick a model
   from the ones it can use. You can skip this and add a provider later.

Everything else gets a default. The last lines are the web address (a link that
signs your browser in once) and the next command: `cntrl`. If agents cannot run
yet, a line says why and what to do.

Without a terminal it asks nothing. It prints the root command for you to run,
and a one-time link that finishes the setup in a browser.

### What it changes on your system

The root step, only for what is missing:

- installs packages: Python, git, curl and `acl`; for KVM also QEMU, its firmware
  and a tool that writes the VM's seed image. It never upgrades a package you
  have;
- for KVM, loads the `kvm` and `vhost_vsock` modules now and at every boot, and
  adds you to the `kvm` group;
- when agents will run in Docker, adds you to the `docker` group. **Whoever is in
  that group can become root on the machine.** It installs Docker itself only on
  a machine that has neither KVM nor Docker;
- lets your services run after you log out (systemd linger).

It ends with a list of what it changed and the command that undoes each change.

The rest runs as you, and stays in your home directory:

| What | Where |
| --- | --- |
| the code, its Python libraries, the web app | `~/cntrl` |
| settings and keys | `~/.config/cntrl` |
| projects, chats, memory, the database, the VM image | `~/.local/share/cntrl` |
| the services `cntrl`, `cntrl-pages` and `cntrl-backup` | `~/.config/systemd/user` |
| the `cntrl` command | `~/.local/bin` |

If the system has no Node that can build the web app, or its Python is older than
3.11 or newer than 3.14, the installer downloads a private copy into
`~/cntrl/.private` and checks its checksum. Nothing else on the machine uses it.

**Ports.** The web app takes the first free port from 8000, published pages the
first free one from 8090. A port you choose with `--port` is never swapped for
another.

**Git server.** [Gitea](docs/gitea.md), a local git server where agents open
pull requests, is not installed unless you ask: add `--gitea`, or run
`~/cntrl/.venv/bin/python -m backend.cli gitea-setup` in `~/cntrl` later.

### Options

Flags go after `sh -s --`:

```sh
curl -fsSL https://raw.githubusercontent.com/Grindlewalt/cntrl/main/scripts/bootstrap.sh | sh -s -- --port 8780 --gitea
```

| Flag | What it does |
| --- | --- |
| `--check` | reports what is missing and changes nothing (`--json` for a program) |
| `--port N` | the web app's port |
| `--gitea` | also sets up Gitea |
| `--no-docker` | does not use Docker |
| `--private-python` | uses a private Python, not the system's |
| `--name NAME` | a second, separate install on the same machine |
| `--state-dir DIR` | keeps projects and data somewhere else |
| `--from HOST:PATH` | copies the data of another install first |
| `--yes` | asks nothing |

`bash scripts/install.sh --help` lists them all. Before the pipe, `CNTRL_DIR`
chooses where the code goes and `CNTRL_REF` a branch or tag.

A coding agent can install it for you: give it
[docs/AGENT-INSTALL.md](docs/AGENT-INSTALL.md).

### Check, upgrade, remove

On the server:

```sh
cntrl server doctor     # what works, what does not, and the command that fixes it
cntrl server logs -f    # the server's log
cntrl server link       # a line that logs another computer in, once (--browser: a link)
cntrl server upgrade    # gets the newest version and installs it
```

Running the installer again is always safe. It checks each step before it acts.

To remove CNTRL:

```sh
systemctl --user disable --now cntrl cntrl-pages cntrl-backup.timer
cd ~/.config/systemd/user && rm cntrl.service cntrl-pages.service cntrl-backup.*
systemctl --user daemon-reload
rm -rf ~/cntrl ~/.local/bin/cntrl
rm -rf ~/.config/cntrl ~/.local/share/cntrl     # your keys, projects and chats
```

If you set up Gitea, first stop and remove its service too
(`cntrl-gitea-<port>.service`). With Docker, `docker image ls 'jav3-guest-*'`
lists the images that were built. The root step printed the commands that undo
it.

## The first five minutes

On the server, `cntrl` is already installed. On any other computer (Python 3.11
or newer), get it from your server:

```sh
curl -fsSL http://<host>:<port>/cli/install.sh | sh
```

1. **Start it and log in:** `cntrl`. On another computer a login form opens, with
   the server's address filled in. On the server you are already logged in, but
   for chat only: type `/login`. Your user name and password give full access,
   which the steps below need.
2. **Say something.** Type a question and press enter. `esc` twice stops the
   agent.
3. **Give it a project.** `/project`, then "New project". A project is a git
   repository on the server. The agent reads and writes its files.
4. **Give it work,** for example: `write a small command line timer in Python,
   with tests, and run them`. Tool steps show as single lines; `ctrl+o` opens
   them.
5. **Answer when it asks.** Commits, new network hosts and extra packages wait
   for you. `/waiting` shows them: `y` approves, `n` denies. The web app shows
   the same list under **Security**.

`/help` is short on purpose:

| Commands | |
| --- | --- |
| Chat | `/new` `/sessions` `/stop` `/retry` `/copy` `/export` |
| Agents | `/agents` `/plan` `/waiting` |
| Project | `/project` `/undo` `/history` |
| Setup | `/model` `/mode` `/login` `/status` `/help` `/exit` |

| Keys | |
| --- | --- |
| `enter` / `ctrl+j` | send / new line |
| `shift+tab` | change the mode (how much the agent asks) |
| `←` `→` on an empty prompt | your agents / your chats |
| `ctrl+x`, then a letter | more shortcuts; `ctrl+x` shows them |
| `ctrl+p` | find a command |
| `ctrl+t` / `ctrl+w` | one more chat beside this one / close it |

`/help all` lists every command, and `/help <command>` explains one.

Good to know:

- There are two kinds of login. Your password gives full access. The line from
  the web app (**Settings > Access > Add computer**) works once and gives a login
  that can only chat: no new projects, no `/undo`, `/history` or `/waiting`, no
  security pages. It can still read and delete every chat. You can paste it into
  the same login form.
- `/project <name>` in a chat that has begun starts a new chat in that project.
  `/project move <name>` moves the chat you are in.
- You can close the client while an agent works. The work goes on, on the server.
  `cntrl -c` opens the latest chat again.

`/update` gets a newer client when the server has one.

## Scripts and other agents

The same `cntrl` runs single commands, so a script or another AI agent can start
agents here, follow them and collect their answers.

```sh
cntrl run "What does this repo do?" --project shop     # waits, prints the answer
git diff | cntrl run "review this" -                   # with a pipe as input
cntrl run -d "audit auth.py" --project shop            # prints an id and returns
```

| Command | What it does |
| --- | --- |
| `cntrl run PROMPT` | runs an agent and prints its answer. `-d` prints only its id |
| `cntrl run --each FILE` | one agent for each line of a file, 8 at a time (`-j N`) |
| `cntrl run --plan --project P PROMPT` | makes a plan and runs a team of agents on it |
| `cntrl ps` | what runs or waits for you (`-a`: finished ones too) |
| `cntrl wait ID...` | waits for runs and prints their answers (`--any`: the first) |
| `cntrl show ID` | the answer, or how it stands (`-f` follows it) |
| `cntrl send ID MESSAGE` | says something to a run |
| `cntrl stop ID...` | stops runs, with the agents under them (`--all`: all you may stop) |
| `cntrl inbox` | the questions that wait for you; `cntrl inbox answer ID CHOICE` |

Every command has `--help`. A prompt is one argument, so quote it. Without
`--project` a run works in no project; with `--agent` it works in that agent's
own project, if it has one.

**Output.** Answers go to stdout, progress to stderr. With `--json`, `run` and
`show` print one object, `ps` and `wait` an array, and `run --each` one object
per line. A run looks like this:

```json
{"id": 42, "parent_id": null, "kind": "chat", "status": "done", "title": "...",
 "agent": null, "project": "shop", "model": "...", "started_at": "...",
 "ended_at": "...", "final": "the answer", "error": null, "needs": null, "cost_usd": 0.01}
```

`status` is `running`, `needs_you`, `done`, `failed` or `stopped`. `final` is set
only when it is done, `error` only when it failed.

**Exit codes.**

| Code | Meaning |
| --- | --- |
| 0 | done |
| 1 | the client, the network or the server had an error |
| 2 | wrong usage |
| 3 | the run failed |
| 4 | the run was stopped |
| 5 | the run needs an answer (`cntrl inbox`) |
| 6 | login needed, or not allowed |
| 124 | `--timeout` ran out: `run` stops its run, `wait` leaves the runs going |
| 130 | ctrl+c |

When the server has no room for one more run, `cntrl run` tries again for up to
15 minutes.

### A login for an agent

Give an agent a token of its own, not yours. In the web app open **Settings >
Access** and press **Add agent**. It shows a line that works once, for 10
minutes. Then, where the agent runs:

```sh
export CNTRL_SERVER=<host>:<port>
export CNTRL_TOKEN=$(cntrl login --print-token)     # asks for that line
```

These two win over a saved login, and nothing is written to disk. With this token
an agent can start runs in any project. It can message, stop and delete only the
runs it started and the runs under those. It can answer their questions, but it
cannot approve anything or make a run ask less. It can read every chat. Revoking
it in the same place stops everything it started.

### One agent that starts several

```sh
a=$(cntrl run -d --project shop "Write tests for cart.py. Run them.")
b=$(cntrl run -d --project shop "Write tests for checkout.py. Run them.")
c=$(cntrl run -d --project shop "List the API routes that have no tests.")

cntrl wait $a $b $c --json --timeout 1800 > results.json
case $? in
  0)   echo "all done" ;;
  5)   cntrl inbox ;;            # one of them asks something
  124) cntrl ps ;;               # still working
  *)   echo "look at status and error in results.json" ;;
esac
```

Runs in the same project write to the same files. Give each its own files, or
use `cntrl run --plan`: there every item works on a branch of its own, and you
get one pull request to approve.

## Where agents run

The installer picks by looking at the machine. `cntrl server doctor` says which
one you have.

**With KVM: a virtual machine.** One shared VM runs every chat and project. It is
built from a read-only image each time it starts. A project can have a VM or a
container of its own (its "Runs in" setting, or its security profile) once
Docker's step has run or `CNTRL_VM_BOXES_ENABLED=true` is set. Such a box stops
after 10 minutes without work.

**Without KVM: Docker containers.** Every project gets a container of its own,
and so does every chat outside a project. This is automatic, whatever the
project's setting says.

- What it gives you: the container has no network interface, no key and no
  secrets. Its system is read-only, it runs as an unprivileged user without
  capabilities, and its memory, CPU and processes are limited. It reaches the
  server over two sockets and nothing else.
- What it does not give you: a kernel of its own. A bug in the Linux kernel can
  let code out of a container; a VM would still hold it. Your user is also in the
  `docker` group, so whoever takes over the CNTRL server can become root.
- To make it stronger, install gVisor (`runsc`): CNTRL uses it when Docker has it.
- What is missing: background services and the `desktop` image (a screen and a
  browser) need KVM.

A chat or job that finds no free box waits up to 15 minutes, and says so. When a
box is lost, files that were already handed over are safe on the server.

Details: [docs/docker-runtime.md](docs/docker-runtime.md),
[docs/desktop.md](docs/desktop.md).

## Network access for agents

A new install gives the sandbox no network at all. Web search and reading web
pages still work, because the server does them. Search needs a
[SearXNG](https://docs.searxng.org) that you run yourself (`CNTRL_SEARXNG_URL`,
port 8080 on this machine by default).

To give agents a network, set `CNTRL_VM_EGRESS=1` in `~/.config/cntrl/env` and
restart. Where agents run in Docker that is all. With KVM the server also needs
nftables, dnsmasq and tcpdump, and a sudoers rule that lets your user run
`sudo -n bash ~/cntrl/vm/net/net_up.sh …` (and `net_box.sh`) without a password.
The installer does not do this.

Then the only way out is a proxy on the server:

- The project's security profile says what is allowed. The default allows a short
  list of package registries and GitHub hosts. Any other host waits for you.
- Approving a host adds it to the profile, so every project on that profile can
  reach it. "Allow 1 h" is for one project and changes no list. For approvals
  that stay with one project, give it a profile of its own.
- "Auto review" (on by default) is a model that looks at waiting hosts every five
  minutes and may approve routine ones. You can switch it off under Security.
- The proxy counts bytes per host and cuts a host off when the traffic looks like
  a leak. It does not look inside HTTPS.
- Your local network stays closed. You can open listed addresses for a project.

## What it does

- **Chats and projects.** File changes land in the project at once. Each batch is
  also kept in a hidden history, so `/undo` and `/history` can bring files back.
  Commits and pushes wait for you. `git clone http://<host>:<port>/git/<slug>`
  gets you a copy.
- **Any model.** Providers from the [models.dev](https://models.dev) catalogue,
  or a local server. Keys stay on the server, and tokens and cost are counted for
  each call. When a provider is busy, the server waits and tries again for up to
  10 minutes.
- **Four modes for each chat** (`/mode`):
  - `safe-yolo`, the default: works freely in the sandbox. Requests that reach
    outside it wait for you.
  - `auto`: a second model looks at each write and command, and asks you when it
    is not sure.
  - `ask`: asks before every write and command.
  - `yolo`: asks nothing. Requests are approved as they are made, and each one is
    logged. Needs a login with your password.
- **One list for what waits.** Network hosts, packages, commits and pushes,
  skills, services, published pages, memory notes and schedules. Each has a short
  summary, and "Inspect" opens the chat at the step that asked.
- **Teams of agents.** An agent can start one or many others, or turn a big job
  into a plan. In a plan each item works on its own branch. An item can have a
  check command that must pass before its "done" counts, and a reviewer can send
  work back. At the end you approve one pull request. A plan that a restart cut
  off can be resumed.
- **Research.** Reads many pages at once and writes a report with its sources.
- **Memory you control.** Plain files. A note an agent writes stays out of its
  prompt until you approve it.
- **Schedules.** Daily, or every 15 minutes or more. One that an agent proposes
  starts paused.
- **Published pages.** An agent can ask to publish a static page. A separate,
  read-only server shows it to anyone who has the link.
- **Computer and browser use.** Off until you pair a device and allow it (below).
- **Voice.** Experimental, needs a machine with a GPU
  ([docs/voice.md](docs/voice.md)).

### Computer and browser use

To let an agent use a computer, install `cntrl-desk` on it (from
`http://<host>:<port>/cli/cntrl-desk`), pair it with the line from **Settings >
Access > Add computer**, and allow screen, input or shell in Settings. Shell also
needs `cntrl-desk allow-shell` typed at that computer. Input is as strong as a
shell: an agent that may type can open a terminal.

The Chromium extension (`http://<host>:<port>/cli/cntrl-browser.zip`) pairs the
same way, and you allow it for each project. See
[docs/navigation.md](docs/navigation.md).

### Backups

Off until you set an rclone remote in **Settings > System**, then hourly: memory,
projects, agents, skills and the database. The installer does not install
[rclone](https://rclone.org); the same page says how to get it. Secrets are
included only if you turn that on, and only through an rclone crypt remote. To
restore, run `.venv/bin/python -m backend.cli restore` in `~/cntrl`.

## How it works

```
   web app        terminal (cntrl)      paired computer / browser
        \               |                    /
         \______________|___________________/
                        | HTTP on your network
 +----------------------v-------------------------------------- host --+
 |  approvals and the Security queue      model gateway (keys, cost)   |
 |  tool broker: web, memory, git, publish, ...                        |
 |  write checks -> projects (git)        secrets (by name)            |
 |  memory, agents, schedules, logs       egress proxy (when on)       |
 +--------------^--------------------------------------^---------------+
                | vsock (VM) or unix sockets (Docker)   | the only way out
 +--------------+---------------------- sandbox --------+---------------+
 |  the agent loop, code execution, a copy of the project              |
 |  no API key, no secrets, no database, no network unless you allow it |
 +----------------------------------------------------------------------+
```

1. The server builds the prompt and starts a turn in the sandbox.
2. The agent loop runs in the sandbox. For a model call it asks the server, which
   adds the key, makes the call and streams the answer back.
3. Code and file tools work on the sandbox's copy of the project. Every other
   tool is a request to the server, which checks that this agent was given the
   tool, and then applies your rules.
4. File changes come back through one place on the server. It refuses tricks with
   paths and any file that holds one of your secrets, flags suspicious changes,
   and writes the rest to the project.

## Settings

Settings are lines like `CNTRL_LAN_PORT=8000` in `~/.config/cntrl/env`. Restart
after a change: `cntrl server restart`. `backend/config.py` has all of them. Most
people need none. The ones you may want:

| Setting | Default | What it does |
| --- | --- | --- |
| `CNTRL_VM_EGRESS` | off | gives the sandbox a network, through the proxy |
| `CNTRL_SEARXNG_URL` | port 8080 on this machine | your search server |
| `CNTRL_COOKIE_SECURE` | off | turn it on once the server is behind HTTPS, not before: a browser then logs in over HTTPS only |
| `CNTRL_VM_GUEST_RAM_BUDGET_MB` | 60 % of the RAM | the most all sandboxes may use together |
| `CNTRL_DOCKER_BOX_MEM_MB` | 1/12 of the RAM | memory of a project's container |
| `CNTRL_DOCKER_BOX_CPUS` | 1/3 of the CPUs | CPUs of a container |
| `CNTRL_DOCKER_CHAT_BOX_MEM_MB` | 1/40 of the RAM | memory of the container of a chat outside a project |
| `CNTRL_VM_BOX_WAIT_SECONDS` | 900 | how long a turn waits for a free sandbox (0: not at all) |
| `CNTRL_AGENTS_MAX_WORKING` | from CPUs and RAM, 3 to 32 | how many agents work at once on the whole server; the rest queue |
| `CNTRL_MODEL_BUSY_WAIT_SECONDS` | 600 | how long to wait for a busy model provider |
| `CNTRL_UNKNOWN_MODEL_CONTEXT` | 64000 | context size of a model the catalogue does not know. Set it lower for a local model with less |

## Upgrading from Jav3

Run the one command above, or in the old checkout `git pull --ff-only && bash
scripts/install.sh`. The installer finds `~/jarvis`, replaces the old `jarvis`
services with the `cntrl` ones, and moves `~/.config/jarvis` and
`~/.local/share/jarvis` to their new names. It overwrites nothing and names what
it could not move. The old state path stays as a link to the new one. `bash
scripts/install.sh --rename-only` does only this.

These keep working: `JARVIS_*` settings, the `jav3` command, your logins and
paired devices, and `jav3-desk` (now `cntrl-desk`). Your server still answers as
`jav3.local`. The [changelog](CHANGELOG.md#upgrading-from-jav3) has the details.

## Security model

CNTRL treats the agent as untrusted. If a web page or a file tricks an agent into
running bad code, that code lands in a sandbox with no key, no secrets and no
database. Without network access it has no network. With it, its traffic goes
through the proxy. The checks on file writes and on git hold in every mode;
`yolo` only answers the approvals for you.

It does not protect you from:

- what you approve, or let Auto review or `yolo` approve;
- text that steers an agent within what it is allowed to do;
- a flaw in the hypervisor, the kernel, Docker or CNTRL's own server code.

[SECURITY-RESIDUAL-RISK.md](SECURITY-RESIDUAL-RISK.md) lists the remaining risks
one by one. Read it before you give an agent a new ability.

## Known limitations

- **Writes are live.** Agent file writes land in the project immediately. The
  diff checks are heuristics and only raise events. Look at `git diff` before
  you run project code you didn't write.
- **The Run panel runs on the host.** A project's Run panel runs one of the
  project's Python files on the host as the server's user, with resource limits
  and a timeout but no sandbox. Only you can start it, but the file may be one
  the agent wrote.
- **Exfiltration through an allowed host.** Anomaly detection limits how fast
  and in what shape something can leak to a host you allowed; it can't rule it
  out. HTTPS payloads are opaque to the proxy, secrets can't be filled into
  HTTPS requests from the sandbox, and DNS is a logged side channel.
- **Secret values aren't scrubbed everywhere.** `web_read` after a
  substitution, `/local` tool results and service logs replace secret values
  with placeholders; files the agent reads and `run_code` output reach the
  model as they are.
- **Captured model context.** The exact messages sent on each model call are
  stored on the host (on by default, kept 7 days, adjustable in Logs). They
  aren't scrubbed, they outlive a deleted chat, and they ride along in the
  unencrypted database backup.
- **No single audit log.** Security events, the egress log, the model call log,
  box history and the computer-use audit are separate views.
- **Plain HTTP.** The server speaks HTTP on your network, so logins, cookies and
  device tokens travel in the clear unless you put TLS in front of it.
- **Backups** upload the database (including password hashes) unencrypted.
- **Attribution on the shared VM.** When several projects run turns in the
  shared VM at the same time, their network traffic can't be told apart. Boxes
  of their own are attributed exactly.
- **Image updates.** The monthly image-rebuild timer
  (`scripts/cntrl-image-rebuild.*`) isn't installed by the installer.
- **Two instances on one host share the sandbox plumbing.** Their VMs use the
  same vsock port unless you set `CNTRL_VM_VSOCK_PORT` for one of them, so only
  the instance that starts first can run VM turns. Docker containers are named
  after their project or chat, so two projects with the same name, or two chats
  with the same number, collide.
- **Docker is weaker isolation** than a VM (see
  [Where agents run](#where-agents-run)).
- **Computer and browser use** act with your own accounts and sessions on the
  sites and apps you allow.
- **An agent token can read every chat**, not only the runs it started.

## For developers

`main` is the stable branch, and it is what the install above gives you. `dev`
is where changes are tested before they reach `main`: it is for developers and
testers, not for everyday use, and it can break. The dev install puts it on a
machine (or beside a stable install) with a ready-made project, `dev-agent`,
in which a CNTRL agent works through every feature and reports what to
improve. See [docs/DEV-INSTALL.md](docs/DEV-INSTALL.md).

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn backend.main:app --reload       # API on :8000
cd frontend && npm ci && npm run dev              # web app, proxying to :8000
```

Tests: `.venv/bin/python -m pytest -q` and `cd frontend && npm test`.
`scripts/test_on_linux.sh user@host` runs the suite on a Linux machine without
touching a live install there, and CI runs it on Ubuntu with Python 3.13.
Tests that need KVM, vsock or other host features skip themselves where those
are missing.

Further reading: [docs/SELF.md](docs/SELF.md) (the agent's own manual of the
system), [docs/docker-runtime.md](docs/docker-runtime.md),
[docs/desktop.md](docs/desktop.md), [docs/gitea.md](docs/gitea.md),
[docs/TUI-TESTING.md](docs/TUI-TESTING.md).

## Third-party

rclone (MIT) runs as a separate program for backups; the provider catalogue is
data from [models.dev](https://models.dev) (MIT); the web app ships Schibsted
Grotesk and Martian Mono (SIL OFL 1.1). See [NOTICE](NOTICE).

## License

Apache License 2.0. See [LICENSE](LICENSE).
