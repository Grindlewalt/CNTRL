# Installing CNTRL: a guide for AI agents

You are an AI coding agent with a shell (Claude Code, Codex, OpenCode, OpenClaw,
Cursor, Aider, Gemini CLI, or anything like them). A person has asked you to
install and configure **CNTRL** for them. Read this whole file before you run
anything. It is written so that any agent can follow it, and it tells you
exactly where to stop and hand control back to the person.

If you are a person: the short version for you is at the bottom
("Installing by hand").

---

## What you are installing

CNTRL is a self-hosted **agent harness**: a server that runs AI agents for its
owner and keeps them contained. Your job is to set it up, not to use it.

- A FastAPI server runs on the host as a `systemd --user` service, with a web UI
  (React) and a terminal client (`cntrl`).
- The agents it runs work **inside a sandbox**: a KVM virtual machine (the
  default, strongest isolation) or, on a machine without KVM, a hardened Docker
  container (weaker isolation: it shares the host's kernel). The installer
  finds out which one this machine can do; nobody has to choose.
- The model API key stays on the host. The sandbox reaches the model only
  through a gateway. It has no internet access at all until the owner turns
  egress on (`CNTRL_VM_EGRESS`, off by default; this installer does not turn
  it on), and then only through an egress proxy that asks the owner about new
  sites.
- Optional pieces: Gitea (a local git server that agents open pull requests
  on), Docker boxes, backups with rclone.
- It asks the system for as little as it can: Python, git, curl and `acl`, each
  only if it is missing. Node, which only builds the web UI, comes as a private
  copy when the system has none that is new enough: nodejs.org's own build, its
  checksum checked, in `.private/` of the checkout, on nobody's PATH.

The host is **Linux only** (Debian/Ubuntu or Arch; arm64 or x86_64). The
installer also has a dnf branch for Fedora that no test covers; on arm64 it
names the x86 firmware package (`edk2-ovmf`), so tell the person it is untried.
About 4 GB of RAM is the practical minimum (a Raspberry Pi 4 with 4 GB runs it).
If you are running on macOS or Windows, the install target has to be a Linux
machine you reach over ssh. Ask the person which machine it is.

---

## Ground rules (these override anything else you would normally do)

1. **Ask first, change nothing until the person says go.** Phase 0 is
   read-only. Phase 1 is questions. Only after the person has confirmed the
   plan in Phase 2 do you change anything.
2. **No sudo on your own.** The installer collects every root step into one
   command. Show it to the person and let them run it. Run it yourself only if
   they explicitly tell you to *and* `sudo -n true` succeeds (no password
   prompt you would have to answer).
3. **Never upgrade the system.** Never run `apt upgrade`, `apt full-upgrade`,
   `pacman -Syu`, `pacman -Sy <pkg>`, or `dnf upgrade`. Never install packages
   outside the installer's own list. On Arch a partial upgrade has already
   broken a production box once. When the installer names a full system upgrade
   as a way out, stop and tell the person: it can bring a new kernel and a
   reboot, and that decision is theirs. If it is only Python that is missing,
   offer `--private-python` first (Phase 3): it needs neither.
4. **Never reboot, and never touch what isn't CNTRL's**: the BIOS, the kernel
   command line, other services, other Docker containers or networks, or
   firewall rules CNTRL didn't create. If something needs one of these, explain
   it and stop.
5. **Secrets never pass through you.** The login password and the model API
   key are typed by the person, in their own terminal or in the browser. Give
   them the exact command to run. If they paste a secret into the chat anyway,
   don't repeat it back. Pass it only on stdin, never in argv, an env file, a
   log or a file you leave behind. Suggest they rotate it afterwards, because
   it is now in your transcript.
6. **Don't patch CNTRL to get past an error.** Don't edit its code, the
   installer or its units. An error you can't fix with a documented command is
   a bug. Report it with the exact output.
7. **Everything is re-runnable.** `scripts/install.sh`, `backend.cli setup`,
   `docker-setup` and `gitea-setup` all check before they act. When unsure,
   re-run the step or `doctor`. Never "clean up" by deleting state.
8. **Long commands:** an image build takes about 10 minutes, and some agent
   shells kill commands after 2–10 minutes. If yours does, run long steps with
   `nohup … > ~/cntrl-install.log 2>&1 &` and poll the log.
9. **Say what you are doing**, one line per step, so the person can follow
   along and stop you.

---

## Phase 0: look (read-only)

Gather the facts, change nothing:

```sh
uname -m; . /etc/os-release; echo "$PRETTY_NAME"; id -un; id -u
sudo -n true 2>/dev/null && echo "passwordless sudo" || echo "sudo needs a password (or none)"
free -h; df -h ~
ss -ltn | awk 'NR>1{print $4}'                # ports already taken
ls -d ~/cntrl ~/.config/cntrl* ~/.local/share/cntrl 2>/dev/null
ls -d ~/jarvis ~/.config/jarvis* ~/.local/share/jarvis 2>/dev/null   # from before the rename
systemctl --user list-units 'cntrl*' 'jarvis*' --no-legend 2>/dev/null
ls -l /dev/kvm /dev/vhost-vsock 2>&1
docker info --format '{{.ServerVersion}}' 2>&1 | head -1
```

Then run the installer's own preflight straight from the network. It needs no
checkout, installs nothing and prints one JSON object:

```sh
curl -fsSL https://raw.githubusercontent.com/Grindlewalt/cntrl/main/scripts/install.sh \
  | bash -s -- --check --json
```

The fields to read:

- `ready`: true means nothing is missing.
- `runtime`: where agents will run here: `kvm`, `docker` or `none`.
- `kvm`, `vsock`, `docker`: which of them work right now, for this user.
- `blocked`: agents can run in neither, and only a person can change that. A
  machine without KVM is **not** blocked: `runtime` is `docker` then.
- `missing_root` and `missing_packages`: what the one root command will do.
  `docker` and `docker-group` in it matter to the person: see Phase 3.
- `python`: `system`, `private` (this install brings its own copy: the system's
  is older or newer than the tested 3.11 to 3.14, or `--private-python` was
  given) or `missing` (the root command installs it, or `--private-python`).
- `node`: `system`, `private`, or `none` with `--no-build`. Never owed by the person.
- `root_command`: that command, whole. Show it, never rewrite it.
- `port`, `pages_port`: the ports it will use. A new install steps around taken
  ones by itself; a port somebody chose is never swapped.
- `conflict`: a chosen port, the config dir or the unit belongs to something else.
- `problems[]`: each problem with its `fix` commands.
- `warnings[]`: things that aren't failures.

(Without a checkout, the checks that depend on one are skipped. That's
expected.)

**If the root user is running you:** stop. CNTRL runs as a normal user. Ask the
person which user it should run as, and work as that user.

---

## Phase 1: interview

Tell the person what you found in two or three lines: the machine, the RAM,
whether KVM and Docker work, anything already installed, ports in use. Then ask
the questions below **as one numbered list, with the default for each**. The
person can answer "defaults" to any of them. Leave out questions whose answer
Phase 0 already settled, and say why you left them out.

1. **Where it goes.** Checkout directory (default `~/cntrl`). It runs as the
   user `<id -un>`; is that right?
2. **Existing install** (only if Phase 0 found one): upgrade it in place
   (default); install a **second instance** beside it (`--name <n>`, with its
   own port, config and state); or **migrate** state from another machine
   (`--from user@host:path`). An install from before the rename to CNTRL
   (`jarvis.service`, `~/.config/jarvis`, `~/.local/share/jarvis`) upgrades in
   place too: the installer stops the old units, moves the config and state
   dirs to the new names (never over existing ones; the old state path stays
   as a link to the new one) and starts `cntrl.service`.
   `--rename-only` does just that move, nothing else.
3. **Port** for the web UI: `port` from the preflight is the default (8000, or
   the next free one). Ask only if they may care.
4. **Who reaches it:** this machine only, the LAN (default: the server listens
   on the LAN), or the internet. CNTRL speaks plain HTTP. For the internet, put
   it behind something that terminates TLS *and* authenticates, such as a
   Cloudflare Tunnel with Access or a reverse proxy with auth. That is outside
   the installer. Offer to explain it; don't set it up unless asked.
5. **Where agents run:** `runtime` has settled it, so tell them instead of asking.
   - `kvm`: virtual machines, optionally plus Docker boxes as a lighter
     per-project option.
   - `docker`: containers. Say once that they isolate less than a VM, and that
     turning on virtualization in the BIOS later (a reboot, their call) and
     running the installer again moves agents to VMs. Nothing of QEMU is
     installed. Two things need their yes: the user joins the `docker` group,
     **which amounts to root on this machine**, and, if Docker is not there yet,
     the root command installs and starts it from the distribution's packages.
   - `none`: the server and its web UI run, agents do not. `blocked` has the
     ways out.
6. **Golden VM image** (only with `runtime: kvm`): build it now (default; about
   10 minutes, downloads a Debian cloud image) or later (`--no-image`).
7. **State directory**, where projects, memory and the database live (default
   `~/.local/share/cntrl`). Choose a bigger disk if `~` is small. The preflight
   says how much room the install itself needs, about 5 to 8 GB, and stops
   before it downloads anything when that is not there.
8. **Login name** for the web UI and TUI. The person sets the password
   themselves (at least 8 characters).
9. **Model provider**: DeepSeek, OpenAI, Anthropic, OpenRouter, Google, Groq,
   Mistral, xAI, a local server such as Ollama, and more. The full list comes
   later from `setup --list-providers`. The person types the key themselves.
   They can skip this and add it later in Settings.
10. **Default security profile**, which new projects use. Setup does not ask;
    it takes these defaults, and Security > Profiles or
    `setup --profile-only` changes them. Mention them, ask only if they care:
    - Network for agents: **ask about each new site** (default), allow new
      sites, or no network. This is the profile's rule for when egress is on.
      Egress itself stays off after the install (no network for any agent)
      until the person adds `CNTRL_VM_EGRESS=1` to the env file and restarts
      CNTRL. Where agents run in Docker that is all. With KVM the host also
      needs nftables, dnsmasq, tcpdump and a passwordless sudo rule for
      `vm/net/net_up.sh`; the installer does none of that. Say so.
    - Where projects run: **the shared box** (default with KVM), each in its own
      VM, or each in its own container (the default where only Docker works).
    - Agents may request background services and extra packages (default yes for
      both; each request still waits for the person's approval).
11. **Gitea**, a local git server for agent pull requests: no (default) or yes
    (`--gitea`). It can be added any time later.
12. **Backups** with rclone to a remote. Usually set up later
    (`CNTRL_BACKUP_REMOTE`, or Settings). Just ask whether they want it. The
    installer does not install rclone; Settings > Backup says how to get it, with
    or without root.
13. **Anything special:** other services on this box to keep away from, disk or
    RAM limits, a proxy, an unusual network, a deadline.

---

## Phase 2: the plan, then wait

Turn the answers into the exact commands, in order. Mark which ones **you**
will run and which the **person** must run (root, secrets). Show that list and
wait for an explicit "go". The flags:

| Answer | Installer flag |
|---|---|
| checkout dir | `CNTRL_DIR=<dir>` for the bootstrap (or `git clone … <dir>`). Without it the bootstrap reuses a checkout it finds, and says so: the current directory, `~/cntrl`, `~/projects/cntrl` |
| another branch or tag | `CNTRL_REF=<ref>` for the bootstrap, also on a checkout that is already there |
| second instance | `--name <n>` (unit `cntrl-<n>.service`, config `~/.config/cntrl-<n>`, state `~/.local/share/cntrl-<n>`, free ports from 8091 for pages and 3001 for Gitea; only one instance per host can run VM turns at a time) |
| migrate | `--from user@host:path` |
| port | `--port <n>` (without it: the first free one from 8000) |
| state dir | `--state-dir <dir>` |
| no image now | `--no-image` |
| no system Python, or no system upgrade to get one | `--private-python` (32 MB, from the builds `uv` uses too, checksum checked, in `.private/`; needs no root. Remembered by later runs) |
| no Docker at all | `--no-docker` (without KVM, agents then have nowhere to run) |
| Gitea too | `--gitea` |
| no questions (you are an agent: always) | `--yes` |
| a dev install, only if the person asks for one ([DEV-INSTALL.md](DEV-INSTALL.md)) | `--dev` (bootstrap from the `dev` branch's URL) |

---

## Phase 3: root steps (the person runs these)

Get the checkout first. This is safe and doesn't need root. Then re-check with
the chosen flags:

```sh
git clone https://github.com/Grindlewalt/cntrl.git ~/cntrl    # or: git -C ~/cntrl pull --ff-only
bash ~/cntrl/scripts/install.sh --check --json <flags>
```

- If `root_command` is set, show it to the person, word for word, with what it
  does here:

  | In it | Why it needs root |
  |---|---|
  | `missing_packages` | the package manager. Only what is missing, one set at a time: one that fails does not stop the others |
  | linger | so the server survives their logout and starts at boot |
  | `kvm` and `vhost_vsock` modules, the `kvm` group (KVM only) | QEMU runs without root and must open `/dev/kvm` |
  | `--docker-group` | the user may use Docker. **Whoever is in that group can become root on this machine without a password.** Say this before they run it |
  | `--install-docker` | installs Docker from the distribution's packages and starts it, now and at boot |

  Without `--docker-group` or `--install-docker` the root phase does neither. It
  does every step even if one before it fails, ends with what it changed and how
  to revert each, and prints itself again if something is still owed. Wait for
  them to say it's done, then re-run `--check --json`.
- A package can fail with a 404 on an Arch machine that was not upgraded in the
  last few days: its mirrors keep only the newest versions. The root phase then
  names the file, does everything else, and says the ways out:
  - **Python**: `--private-python`, as the user, without root and without an
    upgrade. Ask the person, then add the flag to your install command.
  - **anything else**, or if they prefer it: a full system upgrade, which is the
    person's call and theirs to run (ground rule 3). The same root command
    finishes the packages afterwards.
- New groups normally reach only new logins, and not a user's systemd manager
  that is already running. The root phase gets around that for Docker: the user
  may use the running Docker right away (an access rule on its socket, gone at
  the next boot, when the group takes over). Where it cannot, it prints
  `sudo systemctl restart user@<uid>.service`. **That stops all of the user's
  background services and ends their desktop session**, so never suggest it
  without saying so; a reboot at a time that suits them does the same.
- If `blocked` isn't empty, explain it and go on. Don't wait on a reboot.

---

## Phase 4: install (you run this)

```sh
bash ~/cntrl/scripts/install.sh --yes <flags>
```

This builds the venv (the library versions the tests ran with, ready-made, nothing
is compiled) and the web UI, builds what agents run in (the Docker box
image, or the VM image unless `--no-image`), installs, enables and starts
`cntrl.service` and the published-pages server (`cntrl-pages.service`, port 8090
or the next free one), and sets up Gitea if chosen. A port it had to pick is
saved in the config dir's `env` file. It also installs the `cntrl` client for
this user (`~/.local/bin/cntrl`, run from this checkout) and writes
`~/.config/cntrl/server.json`, which tells `cntrl server` where the server is.

It exits 0 only when the server answers and has stayed up; 1 means it did not,
with the log lines that say why. What agents need can still be missing at exit 0:
then the last lines say "agents cannot run yet" and why, and Phase 6's `doctor`
has the details. Run the installer again after any fix. It is idempotent.

(In a person's own terminal, without `--yes`, it offers to run the root command
itself through sudo, and then carries on into the setup questions.)

With `--yes` it skips the interactive first-run setup and prints a **one-time
setup link**, `http://<host>:<port>/setup?token=…`. Print it again any time:

```sh
~/cntrl/.venv/bin/python -m backend.cli setup --status
```

---

## Phase 5: first-run setup (the person types the secrets)

Give the person one of these two routes.

Both ask for three things only: a user name, a password, and a model provider
with its key, which is tested before anything is saved. The rest gets the
defaults from question 10.

**A. Browser (simplest):** open the one-time `/setup` link.

**B. Their own terminal** (not yours, because the prompts are hidden):

```sh
~/cntrl/.venv/bin/python -m backend.cli setup
```

If your harness can hand the person a terminal, use it. Claude Code users can
type `! <command>` to run a command in the session themselves.

**Signed in without typing the password again:** after setup, `link` prints a
one-time sign-in, good for 10 minutes. It gives full access, so the person runs
it in their own terminal; its output does not belong in your transcript.

```sh
~/cntrl/.venv/bin/python -m backend.cli link             # a line to paste into `cntrl login`, here or on another computer
~/cntrl/.venv/bin/python -m backend.cli link --browser   # an address that opens the web UI signed in
```

(`cntrl server link` is the same command. When the person ran the installer and
its setup in their own terminal, both are already done: `cntrl` is signed in on
the server, and the address in the last lines signs a browser in once.)

Things you can run yourself, because no secret is involved:

```sh
PY=~/cntrl/.venv/bin/python
$PY -m backend.cli setup --list-providers            # provider ids for --provider
$PY -m backend.cli setup --profile-only --yes \
    --network ask --placement shared      # also vm or container; --no-services, --no-packages
```

Adding or replacing a provider key later: the person runs
`$PY -m backend.cli setup --provider-only`, which asks for the key at a hidden
prompt. Fully scripted, with the key on stdin, never in argv:

```sh
printf '%s\n' "$KEY" | $PY -m backend.cli setup --provider-only --provider deepseek --api-key-stdin
```

For a named instance, run these from that instance's checkout. It remembers
the instance in `.cntrl-instance`.

Optional extras, if chosen and the installer skipped them:

```sh
$PY -m backend.cli docker-setup --dry-run   # then without --dry-run (needs a working `docker info`)
$PY -m backend.cli gitea-setup --dry-run    # then without --dry-run; picks a free port from 3000
```

`gitea-setup` writes a random admin password to
`~/.config/cntrl/gitea-admin.password`. Tell the person to change it in Gitea,
then delete the file.

---

## Phase 6: verify

```sh
~/cntrl/.venv/bin/python -m backend.cli doctor --json
```

This prints `ready`, `next`, and `stages[]`. Each stage has `id`, `ok`
(true, false, or null for not applicable here), `optional`, `detail`, `fix`,
and `who`:

- `who: "agent"`: run the `fix`, then run `doctor` again.
- `who: "human"`: hand it to the person with the exact command.

Loop until `ready` is true. Optional stages never block it. When its fix is
`bash …/scripts/install.sh`, run that with `--yes` and the same flags as before;
if it ends in a root command, that one is the person's. Then:

```sh
curl -fsS http://127.0.0.1:<port>/api/health
```

Ask whether they want a test turn. It costs a few model tokens: one message in
the web UI, e.g. "say hello and list your tools". If it fails with
"cannot run an agent turn on this host yet", the message lists every blocker
at once.

---

## Phase 7: report

End with a short report the person can keep:

- **Open:** `http://<host>:<port>/` (plus any LAN or mDNS names `setup --status` printed)
- **Login:** `<name>` (the person knows the password)
- **Runs as:** `<unit>` for `<user>`. Start or stop it with
  `systemctl --user restart <unit>`; logs with `journalctl --user -u <unit> -f`.
- **Where things are:** checkout `<dir>`, state `<state dir>`, config
  `<config dir>/env` (0600)
- **Sandbox:** KVM or Docker (weaker isolation, and how to upgrade), the image
  built (yes/no), the default profile
- **On the server itself:** `cntrl` opens the client, `cntrl server doctor`
  checks the install, `cntrl server logs`, `cntrl server upgrade`
- **Private copies**, if the installer's "good to know" lines name any: Node or
  Python in `<dir>/.private`. Deleting that directory undoes them (Python: delete
  `.venv` too, then run the installer again)
- **Skipped, and how to add it later:** the image, Gitea (`--gitea`), backups
  (Settings > Backup; they need rclone, and it says how to get it), the provider
- **Still owed by the person:** root steps, BIOS, the Gitea password change,
  rotating a secret that passed through chat, and anything from `doctor` with
  `who: human`
- **Upgrading later:** `cd <dir> && git pull --ff-only && bash scripts/install.sh --yes <same flags>`
- **The terminal client on other computers (optional):** on any that can reach the
  server, `curl -fsSL http://<host>:<port>/cli/install.sh | sh`, then `cntrl`, which
  asks for the line from Settings > Access > Add computer (or from `cntrl server link`). It keeps itself current from this
  server: after a server upgrade (the `git pull` above) it says "a newer cntrl is
  on the server: /update" within the hour, and `/update` in it (or `cntrl update`
  in a shell) swaps its own file, keeping `cntrl.bak-<date>` beside it, and offers
  to restart into it (open tabs and chats come back). It never touches its launcher or its venv, refuses to run from
  a git checkout (the one on the server itself comes with the server's upgrade), and when the new client needs newer
  libraries it prints the installer line above instead: re-running that line is
  always safe.

---

## Troubleshooting

| Symptom | What to do |
|---|---|
| `conflict: ["port"]` | Something else has a port somebody chose, or that an existing install uses. Pick another: `--port 8780`. |
| `conflict: ["config-dir"]` or `["unit"]` | Another install owns it. Use `--name <n>` for a separate instance. |
| web UI 404 | It was not built. Run the installer again (without `--no-build`): it needs no npm on the system. |
| "wrong checksum" | What was downloaded is not the pinned file, usually a proxy or a captive portal in between. It was deleted. Run the installer again on a clean connection; never work around it. |
| "NOT backed up" in the backup log, or `doctor` says rclone is not installed | Backups have a remote but no rclone. The fix is in the doctor's line and in Settings > Backup; `~/.local/bin/rclone` works too. |
| `/dev/kvm` exists but isn't openable | The `kvm` group. The root phase adds it; it takes effect at the next login or service start. |
| no `/dev/kvm` on x86 | Virtualization is off in the BIOS. With Docker, agents run in containers and nothing is owed. Turning it on takes a person at the machine; run the installer again afterwards. |
| "agents cannot run yet" at the end | The same line says why, usually the root step or a Docker image that was not built. Fix it, run the installer again. |
| not enough disk | The preflight names the disk and both numbers. Free some, or put the state elsewhere with `--state-dir`. |
| `cntrl: command not found` | `~/.local/bin` is not on the PATH. The installer's last lines have the one command for this shell. |
| pacman gives a 404, or would upgrade installed packages | See Phase 3: `--private-python` when it is Python, else the person runs `pacman -Syu` themselves, then the root phase again. |
| a library "has no matching distribution" | The venv's Python is not one of 3.11 to 3.14, or the C library is older than glibc 2.28. For the first, run the installer again: it takes a private Python by itself. |
| exit code 1, service won't start / no health | `journalctl --user -u <unit> -n 50`, then fix what it says and re-run the installer. |
| `/setup` says it needs the one-time link | `setup --status` prints the link with the token. |
| Docker "permission denied" | The user isn't in the `docker` group, or is but the session is older than that. Run the installer again: its root command handles both. Joining is the person's call (the docker group amounts to root). |
| Gitea did not come up | Its unit was switched off again, so nothing keeps restarting. `journalctl --user -u cntrl-gitea-<port>`, then `gitea-setup` again. |
| a Docker box's `--memory` is ignored (Raspberry Pi) | The kernel boots with the memory cgroup off. Fixing it means editing `/boot/firmware/cmdline.txt` and rebooting: the person's call. |
| `doctor` says a Gitea account "cannot open every repo yet" | A person's Gitea account was enabled or made outside CNTRL. Run `$PY -m backend.cli gitea-setup --access` (add `--dry-run` to preview). It only adds read access. |
| disk full during the image build | Pick a state dir on a bigger disk (`--state-dir`), then re-run. |

Anything else: stop and report the exact command and output. Don't improvise
around it (ground rule 6).

---

## Installing by hand (for people)

The one-line install, run as the user the server will run as (not root):

```sh
curl -fsSL https://raw.githubusercontent.com/Grindlewalt/cntrl/main/scripts/bootstrap.sh | sh
```

It uses the checkout you are in, or the one in `~/cntrl` or `~/projects/cntrl`,
and says which; with none it clones to `~/cntrl` (`CNTRL_DIR=...` to choose,
`CNTRL_REF=...` for a branch or tag). Then `scripts/install.sh` checks the
machine and

1. explains the root step and offers to run it (sudo asks for your password; it
   installs the few packages that are missing, keeps your services running after
   logout and, where agents run in Docker, puts you in the `docker` group, which
   amounts to root here). If Python cannot be installed, it offers a private copy;
2. builds and installs, stepping around ports that are taken;
3. asks for a user name, a password and a model provider with its key;
4. ends with the web address, which signs your browser in once, and two commands:
   `cntrl` and `cntrl server doctor`.

No KVM is fine: agents then run in Docker containers. Run the same line again to
upgrade, or after fixing whatever stopped it. Installer flags pass through:
`| sh -s -- --port 8780 --gitea`.

Or have your coding agent do it. Paste this into Claude Code, Codex, OpenCode,
OpenClaw or similar, on the machine that will host CNTRL:

> You are installing and configuring CNTRL, a self-hosted AI agent harness (a
> server that runs AI agents inside a KVM or Docker sandbox, with the model key
> held on the host, an egress proxy and approval gates), on this Linux machine
> for me. First fetch and read the whole guide at
> https://raw.githubusercontent.com/Grindlewalt/cntrl/main/docs/AGENT-INSTALL.md
> and follow it exactly: look around read-only, ask me its setup questions and
> wait for my go before changing anything, never use sudo, reboot or touch
> other services without my OK, let me type every password and API key myself,
> and finish with its report.
