#!/usr/bin/env bash
# CNTRL — one-shot installer.
#
#   bash scripts/install.sh                      # install or upgrade
#   bash scripts/install.sh --check              # report only, change nothing
#   sudo bash scripts/install.sh --root-phase    # only the part that needs root
#
# Re-runnable from any state: every step checks before it acts, so running this
# after a git pull is also the upgrade path. In a terminal it offers to run the
# root part itself, through sudo; without one it prints that one command.
#
# WHERE AGENTS RUN is decided by the machine: in a KVM virtual machine when the
# CPU's virtualization works, else in Docker containers (then nothing of QEMU is
# installed or built). A machine with neither is offered Docker as part of the
# root step.
#
# WHAT NEEDS ROOT, AND WHY (the list is deliberately short)
#   packages          only what is missing of: python, git, curl, acl; for KVM
#                     also qemu, its firmware and a seed-image tool (and rsync,
#                     with --from)
#   linger            so the systemd --user service survives logout/reboot
#   for KVM           the kvm and vhost_vsock modules, and the kvm group, so
#                     rootless qemu can open /dev/kvm
#   for Docker        the docker group, only when asked for (--docker-group):
#                     whoever is in it can become root on this machine. And
#                     Docker itself, only with --install-docker
#
# WHAT IT FETCHES FOR ITSELF, WITHOUT ROOT
#   Node              builds the web app. The system's is used when it is new
#                     enough, else a private copy: the official build, its
#                     checksum checked, in .private/ of this checkout, on
#                     nobody's PATH
#   Python            the same, with --private-python, or when the system's is
#                     older or newer than the tested ones
#   rclone            is not installed at all: only backups need it, and they are
#                     off until you set a remote
#
# WHY IT IS SPLIT IN TWO
# The old setup_pi.sh assumed passwordless sudo and `apt`. On the main server we
# have neither, so a single privileged script could not even start, and the
# failure came out as a wall of apt errors that said nothing about the real
# problem. So: the handful of things that genuinely need root are collected into
# ONE phase that is ONE command, and everything else runs unprivileged.
#
# An install from before the rename to CNTRL (jarvis.service, ~/.config/jarvis)
# is moved by a normal run: see rename_upgrade.
set -euo pipefail

# When piped over ssh (`--target`) there is no file and no checkout, and the
# naive dirname/.. lands on some unrelated directory. An empty REPO_DIR means
# "no checkout here" and the checkout-dependent checks skip themselves.
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
else
  REPO_DIR=""
fi

# ---------------------------------------------------------------- options ----
DO_CHECK=0 DO_ROOT=0 DO_USER=1 BUILD_FRONTEND=1 BUILD_IMAGE=1 RENAME_ONLY=0
FROM_HOST="" FORCE=0 ASSUME_YES=0 TARGET_HOST="" STATE_DIR_OPT="" PORT_OPT="" NAME_OPT="" CFG_DIR_OPT=""
DO_GITEA=auto GITEA_DRY=0 DO_DOCKER=1 DOCKER_GROUP=0 INSTALL_DOCKER=0 JSON_OUT=0 DEV=0 NESTED=0
PRIVATE_PYTHON=0
# The flags to repeat in every command this prints or runs next (the root phase,
# the run after it): all of them but the ones that only pick a mode.
KEPT=()
# Tests point this at a made-up /dev, /proc and /etc.
SYS="${CNTRL_TEST_ROOT:-}"
# $SUDO_USER is only meaningful when we are actually running under sudo. Taking
# it unconditionally means a stale value inherited from the environment wins
# over who we really are — which reported the wrong username inside a sandbox.
if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then
  TARGET_USER="$SUDO_USER"
else
  TARGET_USER="$(id -un)"
fi

usage() {
  sed -n '2,/^# WHY IT IS SPLIT/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//'
  cat <<'EOF'

Options
  --check              preflight only: report what is missing, change nothing
  --json               with --check (or --target): the report as ONE JSON object
                       on stdout (the human text goes to stderr), for scripts and
                       installing agents (docs/AGENT-INSTALL.md)
  --target <host>      run the preflight on a REMOTE host over ssh and report
                       what it is missing, changing nothing there. Needs no
                       checkout on the far side. e.g. --target claude@main
  --root-phase         run ONLY the privileged steps (run this under sudo)
  --user <name>        target user for the root phase (default: $SUDO_USER)
  --docker-group       with --root-phase: add the user to the docker group, so
                       agents can run in Docker containers. Whoever is in that
                       group can become root on this machine
  --install-docker     with --root-phase: install Docker from the distribution's
                       packages and start it, on a machine without KVM
  --from <host:path>   migrate durable state from an existing install first,
                       e.g. --from grindlewalt@atomostest:cntrl. <path> may be
                       the old checkout (state inside it) or a state dir.
  --state-dir <dir>    where durable state lives (default ~/.local/share/cntrl,
                       or CNTRL_STATE_DIR); a non-default one is written to
                       ~/.config/cntrl/env so the service uses it too
  --name <name>        install a second, independent instance beside another:
                       unit cntrl-<name>.service, config ~/.config/cntrl-<name>
                       (default: none = cntrl.service, ~/.config/cntrl)
  --config-dir <dir>   where env / secrets.json live (default per --name);
                       a non-default one is passed to the unit as CNTRL_CONFIG_DIR
  --port <n>           port the web UI listens on (default: CNTRL_LAN_PORT from
                       ~/.config/cntrl/env, else the first free one from 8000);
                       a non-default one is written there and into the unit
  --rename-only        only move an install from before the rename to CNTRL
                       (units, config dir, state dir, env file names), install
                       the new units and restart; nothing else is built
  --private-python     run on a private copy of Python (see above) instead of the
                       system's: no root, no system upgrade. Remembered: it stays
                       in use until .private/python is deleted
  --no-build           skip the frontend build
  --no-image           skip building the guest golden image (slow, ~10 min)
  --gitea              also set up Gitea, a local git server agents file pull
                       requests to (or later: python -m backend.cli gitea-setup).
                       One that is already set up is kept up to date without this
  --no-gitea           leave Gitea alone, also with --dev (which sets it up)
  --gitea-dry-run      print what the Gitea step would do, change nothing there
  --no-docker          do not use Docker (add it later: python -m backend.cli docker-setup)
  --dev                a dev install, for developers and testers (docs/DEV-INSTALL.md):
                       everything above, then the dev-agent project and its skill
                       (python -m backend.cli dev-agent-setup). With --name, the
                       instance also gets its own state dir (~/.local/share/cntrl-<name>)
                       and its own published-pages and Gitea ports, so it can run
                       beside a stable install
  --force              overwrite existing local state during --from
  --yes                do not prompt
  -h, --help           this text
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --target|--user|--from|--state-dir|--port|--name|--config-dir)
      [ $# -ge 2 ] || { echo "$1 wants a value" >&2; exit 64; } ;;
  esac
  case "$1" in
    --check)      DO_CHECK=1; DO_USER=0 ;;
    --json)       JSON_OUT=1 ;;
    --target)     TARGET_HOST="$2"; DO_CHECK=1; DO_USER=0; shift ;;
    --root-phase) DO_ROOT=1; DO_USER=0 ;;
    --nested)     NESTED=1 ;;          # the root phase, started by this script itself
    --docker-group) DOCKER_GROUP=1 ;;
    --install-docker) INSTALL_DOCKER=1 ;;
    --user)       TARGET_USER="$2"; shift ;;
    --rename-only) RENAME_ONLY=1 ;;
    --from)       FROM_HOST="$2"; KEPT+=("$1" "$2"); shift ;;
    --state-dir)  STATE_DIR_OPT="$2"; KEPT+=("$1" "$2"); shift ;;
    --port)       PORT_OPT="$2"; KEPT+=("$1" "$2"); shift ;;
    --name)       NAME_OPT="$2"; KEPT+=("$1" "$2"); shift ;;
    --config-dir) CFG_DIR_OPT="$2"; KEPT+=("$1" "$2"); shift ;;
    --private-python) PRIVATE_PYTHON=1; KEPT+=("$1") ;;
    --no-build)   BUILD_FRONTEND=0; KEPT+=("$1") ;;
    --no-image)   BUILD_IMAGE=0; KEPT+=("$1") ;;
    --force)      FORCE=1; KEPT+=("$1") ;;
    --gitea)      DO_GITEA=1; KEPT+=("$1") ;;
    --no-gitea)   DO_GITEA=0; KEPT+=("$1") ;;
    --no-docker)  DO_DOCKER=0; KEPT+=("$1") ;;
    --gitea-dry-run) GITEA_DRY=1; KEPT+=("$1") ;;
    --dev)        DEV=1; KEPT+=("$1") ;;
    --yes|-y)     ASSUME_YES=1; KEPT+=("$1") ;;
    -h|--help)    usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 64 ;;
  esac
  shift
done
# KEPT as it has to be typed: " --port 8780 --name x", or nothing
kept_flags() { [ ${#KEPT[@]} -eq 0 ] || printf ' %q' "${KEPT[@]}"; }

# ------------------------------------------------------------------ output ---
# --json: the human report moves to stderr and fd 3 keeps the real stdout for
# the one JSON object printed at the end.
if [ "$JSON_OUT" = 1 ]; then
  [ "$DO_CHECK" = 1 ] || { echo "--json needs --check (or --target)" >&2; exit 64; }
  exec 3>&1 1>&2
fi
BOLD=$'\033[1m'; RED=$'\033[31m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; OFF=$'\033[0m'
[ -t 1 ] && [ "$JSON_OUT" = 0 ] || { BOLD=""; RED=""; GREEN=""; YELLOW=""; OFF=""; }

step() { printf '\n%s== %s%s\n' "$BOLD" "$*" "$OFF"; }
ok()   { printf '  %sok%s    %s\n' "$GREEN" "$OFF" "$*"; }
warn() { printf '  %swarn%s  %s\n' "$YELLOW" "$OFF" "$*"; WARNINGS+=("$*"); FIX_TO=warn; }
# Every MISS and its fix lines are also kept for --json.
PROBLEMS=() PROBLEM_FIX=() WARNINGS=() FIX_TO=""
bad()  { printf '  %sMISS%s  %s\n' "$RED" "$OFF" "$*"; PROBLEMS+=("$*"); PROBLEM_FIX+=(""); FIX_TO=bad; }
# The fix for a failed check belongs next to that check, not in a summary at the
# bottom. A named failure with its own command is a 10-second job; the same
# failure discovered three screens from its remedy is a debugging session.
fix()  {
  printf '        fix: %s\n' "$*"
  local n=${#PROBLEM_FIX[@]}
  [ "$FIX_TO" = bad ] && [ "$n" -gt 0 ] && PROBLEM_FIX[n-1]+="$*"$'\n'
  return 0
}
die()  { printf '\n%serror:%s %s\n' "$RED" "$OFF" "$*" >&2; exit 1; }

# ------------------------------------------------------------------ detect ---
ARCH="$(uname -m)"
# Package names differ per arch as well as per distro. On Arch specifically,
# `qemu-base` is a headless metapackage that already depends on qemu-system-x86,
# qemu-img and edk2-ovmf — so it is the right minimal choice on x86_64, and the
# wrong one on aarch64, where it would pull the x86 emulator and no ARM firmware.
# (`qemu-desktop` and `qemu-full` also work but drag ~40 GUI/audio packages onto
# what is a headless server.)
case "$ARCH" in
  aarch64|arm64)
    ARCH=aarch64
    QEMU_ARCH_PKG_APT=qemu-system-arm; FW_PKG_APT=qemu-efi-aarch64
    QEMU_PKG_PAC=qemu-system-aarch64;  FW_PKG_PAC=edk2-aarch64; FW_PKG_DNF=edk2-aarch64 ;;
  x86_64|amd64)
    ARCH=x86_64
    QEMU_ARCH_PKG_APT=qemu-system-x86; FW_PKG_APT=ovmf
    QEMU_PKG_PAC=qemu-base;            FW_PKG_PAC=edk2-ovmf;    FW_PKG_DNF=edk2-ovmf ;;
  *) die "unsupported architecture $ARCH (need aarch64 or x86_64 — the guest runs under KVM, not emulation)" ;;
esac

if   command -v apt-get >/dev/null 2>&1; then PKG=apt
elif command -v pacman  >/dev/null 2>&1; then PKG=pacman
elif command -v dnf     >/dev/null 2>&1; then PKG=dnf
else PKG=unknown
fi

# The version this checkout installs (backend/version.py); empty without one.
VERSION=""
[ -z "$REPO_DIR" ] || VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' \
  "$REPO_DIR/backend/version.py" 2>/dev/null)"

# No os-release (macOS, where --target is run from) must not trip set -e.
DISTRO="$( . "$SYS/etc/os-release" 2>/dev/null && echo "${PRETTY_NAME:-unknown}" || uname -s )"

have() { command -v "$1" >/dev/null 2>&1; }

# ----------------------------------------------------------------- runtime ---
# RUNTIME is where this machine's agents run: kvm (a virtual machine, the
# strongest isolation), docker (KVM cannot work here) or none (nor may Docker be
# used, or there is no telling how to install it). It decides what is checked,
# installed and built.
kvm_module_loaded() {
  grep -qE '^(kvm|kvm_amd|kvm_intel) ' "$SYS/proc/modules" 2>/dev/null
}

cpu_flag() { grep -qw "$1" "$SYS/proc/cpuinfo" 2>/dev/null; }

# Older kernels keep the svm flag in cpuinfo when the BIOS has it switched off;
# the kernel log says so either way. (No grep -q: under pipefail the early exit
# would fail the pipe.)
kvm_off_in_log() {
  { dmesg; journalctl -k -b --no-pager; true; } 2>/dev/null \
    | grep -iE '(svm|vmx|kvm).*disabled \(?by bios' >/dev/null
}

# Can KVM work here, now or after the root phase has loaded its module?
# aarch64 has no cpuinfo flag to test and its kernels have KVM built in: there
# it is the device or nothing.
kvm_possible() {
  [ -e "$SYS/dev/kvm" ] && return 0
  kvm_module_loaded && return 0
  [ "$ARCH" = x86_64 ] || return 1
  cpu_flag vmx || cpu_flag svm || return 1
  ! kvm_off_in_log
}

if   kvm_possible; then RUNTIME=kvm
elif [ "$DO_DOCKER" = 1 ] && { have docker || [ "$PKG" != unknown ]; }; then RUNTIME=docker
else RUNTIME=none
fi

# What `docker info` says for this user: ok, denied (not allowed to use it) or
# down. DOCKER_ERR has its last line. A hung daemon is not waited for.
DOCKER_STATE="" DOCKER_ERR=""
docker_state() {
  [ -z "$DOCKER_STATE" ] || return 0
  local limit=()
  if have timeout; then limit=(timeout 20); fi
  if DOCKER_ERR="$(${limit[@]+"${limit[@]}"} docker info --format '{{.ServerVersion}}' 2>&1)"; then
    DOCKER_STATE=ok
    return 0
  fi
  DOCKER_ERR="$(printf '%s\n' "$DOCKER_ERR" | tail -1)"
  case "$DOCKER_ERR" in
    *[Pp]"ermission denied"*) DOCKER_STATE=denied ;;
    *) DOCKER_STATE=down; [ -n "$DOCKER_ERR" ] || DOCKER_ERR="no answer within 20 s" ;;
  esac
}
docker_works() {
  [ "$DO_DOCKER" = 1 ] && have docker || return 1
  docker_state
  [ "$DOCKER_STATE" = ok ]
}

# Is the target user in group $1? By name, so this reads the group database, not
# the groups this shell happened to start with.
in_group() { id -nG "$TARGET_USER" 2>/dev/null | tr ' ' '\n' | grep -x "$1" >/dev/null; }

# The user's systemd manager starts CNTRL, and with linger on it stays up through
# every login: it keeps the groups it started with. Does it run with group $1?
# True when it is not running: the one that starts next will.
manager_has_group() {
  local gid pid
  gid="$(getent group "$1" 2>/dev/null | cut -d: -f3 || true)"
  [ -n "$gid" ] || return 0
  pid="$(systemctl show "user@$(id -u "$TARGET_USER").service" -p MainPID --value 2>/dev/null || true)"
  case "$pid" in ''|0) return 0 ;; esac
  sed -n 's/^Groups://p' "$SYS/proc/$pid/status" 2>/dev/null | tr ' \t' '\n\n' | grep -x "$gid" >/dev/null
}
# Is $1 open to the user whatever their groups: to everyone, or by the ACL entry
# join_group makes?
open_anyway() {
  case "$(stat -c %a "$1" 2>/dev/null)" in *[67]) return 0 ;; esac
  have getfacl && getfacl -cp "$1" 2>/dev/null | grep "^user:$TARGET_USER:rw" >/dev/null
}
manager_can() { manager_has_group "$1" || open_anyway "$2"; }     # manager_can <group> <path>

# ---------------------------------------------------------- private copies ---
# What this install needs and the system lacks, fetched for it alone: the official
# build, its version and checksum pinned here, unpacked in .private/ of the
# checkout (git ignores it). No root, no package manager, on nobody's PATH.
#
# Node: nodejs.org's own builds. Checksums: https://nodejs.org/dist/v24.24.0/SHASUMS256.txt
# Python: the relocatable CPython builds uv installs too, of the version CI runs
# the tests with. Checksums: SHA256SUMS of the release in PY_URL.
NODE_VERSION=v24.24.0
PY_VERSION=3.13.18
PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261215"
case "$ARCH" in
  x86_64)
    NODE_DIR="node-$NODE_VERSION-linux-x64"
    NODE_SHA256=dde10a3a9dc4b3a942ecd0aef322dd9ed3ad869eebe7988cfba8101efd6ea937
    PY_SHA256=ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7 ;;
  aarch64)
    NODE_DIR="node-$NODE_VERSION-linux-arm64"
    NODE_SHA256=b6f6681e3560e4d61ffbcd6686e25640624276f4b6b28015647bbeee0fb9a5a8
    PY_SHA256=6ba18019c976442543df14609e3c8d32943a85dff417900cea3fc9290a61748d ;;
esac
PRIVATE="${REPO_DIR:-<checkout>}/.private"

# .sha256 in a copy says which download it is, so a re-run fetches nothing and a
# new pin replaces it. The checksum is checked before anything is unpacked.
private_copy() (   # private_copy <name> <url> <sha256> [members to unpack...]
  name="$1" url="$2" want="$3" tmp=""
  shift 3
  [ "$(cat "$PRIVATE/$name/.sha256" 2>/dev/null)" != "$want" ] || exit 0
  rm -rf "$PRIVATE"/new.*                          # of a run that was killed
  mkdir -p "$PRIVATE" && tmp="$(mktemp -d "$PRIVATE/new.XXXXXX")" || exit 1
  trap 'rm -rf "$tmp"' EXIT
  echo "  downloading $url"
  if ! curl -fsSL --retry 2 --connect-timeout 20 -o "$tmp/download" "$url"; then
    echo "  could not download it" >&2; exit 1
  fi
  got="$(sha256sum < "$tmp/download")"
  if [ "${got%% *}" != "$want" ]; then
    echo "  wrong checksum: ${got%% *}, expected $want. Deleted, nothing of it was run" >&2; exit 1
  fi
  mkdir "$tmp/out" && tar -xzf "$tmp/download" -C "$tmp/out" --strip-components=1 "$@" \
    && echo "$want" > "$tmp/out/.sha256" && rm -rf "${PRIVATE:?}/$name" && mv "$tmp/out" "$PRIVATE/$name"
)
private_node() {
  private_copy node "https://nodejs.org/dist/$NODE_VERSION/$NODE_DIR.tar.gz" "$NODE_SHA256" \
    "$NODE_DIR/bin" "$NODE_DIR/lib" "$NODE_DIR/LICENSE"
}
private_python() {
  private_copy python "$PY_URL/cpython-$PY_VERSION%2B${PY_URL##*/}-$ARCH-unknown-linux-gnu-install_only_stripped.tar.gz" "$PY_SHA256"
}

# The Pythons that tests/constraints.txt has ready-made builds for: 3.11 to 3.14.
# 0 when $1 is one of them, 3 when it is another, anything else when it does not run.
python_fits() { "$1" -c 'import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 14) else 3)' >/dev/null 2>&1; }

# PYTHON makes the venv. PYTHON_FROM: system, private, or missing (the root step
# installs it: there is none, or Debian's without the part that makes a venv).
PYTHON=python3 PYTHON_FROM=system
find_python() {
  local rc=0
  if [ "$PRIVATE_PYTHON" = 0 ] && [ ! -x "$PRIVATE/python/bin/python3" ]; then
    python_fits python3 || rc=$?
    if [ "$rc" = 0 ] && python3 -c 'import venv, ensurepip' >/dev/null 2>&1; then return 0; fi
    if [ "$rc" != 3 ]; then PYTHON_FROM=missing; return 0; fi
  fi
  PYTHON="$PRIVATE/python/bin/python3" PYTHON_FROM=private
}

# NODE_FROM: system when there is one that Vite takes (18, or 20 and newer: its
# "engines" in frontend/package-lock.json) with an npm that runs, else private.
# (none: --no-build, nobody asks)
NODE_FROM=none
find_node() {
  local v; v="$(node -v 2>/dev/null || true)"
  NODE_FROM=private
  case "${v%%.*}" in
    v18|v[2-9][0-9]) if npm -v >/dev/null 2>&1; then NODE_FROM=system; fi ;;
  esac
}

# ---------------------------------------------------------------- packages ---
# What is missing here, as sets that are installed one at a time, so that one the
# mirrors no longer have cannot stop the others:
#   "<what>|<must or nice>|<packages>"     nice: done without when it fails
# PACKAGES has them all in one list.
PKG_SETS=() PACKAGES=()
want_set() {
  PKG_SETS+=("$1|$2|$3")
  read -ra set_words <<<"$3"; PACKAGES+=("${set_words[@]}")
}

firmware_there() {
  # UEFI firmware, via the same resolver the VM scripts use, so preflight and
  # runtime can never disagree about where the firmware is. In remote mode there
  # is no checkout to source it from, so fall back to a plain path probe.
  if [ -n "$REPO_DIR" ] && [ -r "$REPO_DIR/vm/platform.sh" ]; then
    ( . "$REPO_DIR/vm/platform.sh" && jarvis_platform_detect ) >/dev/null 2>&1
    return
  fi
  local f
  for f in /usr/share/AAVMF/AAVMF_CODE.fd /usr/share/edk2/aarch64/QEMU_EFI.fd \
           /usr/share/OVMF/OVMF_CODE_4M.fd /usr/share/OVMF/OVMF_CODE.fd \
           /usr/share/edk2/x64/OVMF_CODE.4m.fd /usr/share/edk2/x64/OVMF_CODE.fd \
           /usr/share/edk2/ovmf/OVMF_CODE.fd; do
    [ ! -r "$f" ] || return 0
  done
  return 1
}

# Agents in Docker need nothing of QEMU. Docker itself is the root phase's to
# install only when it was told to (its command, as printed, says so). acl is
# setfacl: Docker boxes need it for their sockets, and join_group is glad of it.
plan_packages() {
  local py=python3 vm="" docker=docker.io vm_missing=()
  case "$PKG" in
    apt)    py=python3-venv      # brings python3, and the pip that a venv starts with
            vm="$QEMU_ARCH_PKG_APT qemu-utils $FW_PKG_APT cloud-image-utils" ;;
    pacman) py=python; docker="docker docker-buildx"
            vm="$QEMU_PKG_PAC qemu-img $FW_PKG_PAC libisoburn" ;;
    dnf)    docker=moby-engine; vm="qemu-kvm qemu-img $FW_PKG_DNF xorriso" ;;
  esac
  PKG_SETS=() PACKAGES=()
  find_python
  if [ "$PYTHON_FROM" = missing ]; then want_set python must "$py"; fi
  have git  || want_set git must git
  have curl || want_set curl must curl
  if [ -n "$FROM_HOST" ] && ! have rsync; then want_set "rsync (for --from)" must rsync; fi
  if [ "$RUNTIME" != docker ]; then
    have "qemu-system-$ARCH" || vm_missing+=("qemu-system-$ARCH")
    have qemu-img            || vm_missing+=("qemu-img")
    # any one of these can write the cloud-init seed ISO
    if ! have cloud-localds && ! have xorriso && ! have genisoimage && ! have mkisofs; then
      vm_missing+=("cloud-localds/xorriso (cloud-init seed)")
    fi
    firmware_there           || vm_missing+=("UEFI firmware for $ARCH")
    [ ${#vm_missing[@]} -eq 0 ] || want_set "${vm_missing[*]}" must "$vm"
  fi
  if ! have setfacl; then
    if [ "$RUNTIME" = docker ]; then want_set "setfacl (acl)" must acl; else want_set "setfacl (acl)" nice acl; fi
  fi
  if [ "$RUNTIME" = docker ] && ! have docker && { [ "$DO_ROOT" = 0 ] || [ "$INSTALL_DOCKER" = 1 ]; }; then
    want_set docker must "$docker"
  fi
}

# The packages of a set ($1) that are really not installed: see missing_pkgs.
set_needs() ( read -ra PACKAGES <<<"$1"; missing_pkgs )

# The command that installs packages $@ by hand.
pkg_command() {
  case "$PKG" in
    apt)    echo "sudo apt-get install -y --no-upgrade $*" ;;
    pacman) echo "sudo pacman -S $*" ;;
    dnf)    echo "sudo dnf install -y $*" ;;
    *)      echo "install by hand: $*" ;;
  esac
}
private_python_command() { echo "bash ${REPO_DIR:-<path-to-cntrl-checkout>}/scripts/install.sh --private-python$(kept_flags)"; }

# Only the packages that are NOT installed. Handing the full list to the
# package manager "upgrades" every one whose repo version moved on — on Arch
# that is a partial upgrade (pacman -S --needed skips only IDENTICAL versions),
# and it broke node on the operator's server (nodejs built against a newer
# abseil than the system had). So: never name an installed package.
missing_pkgs() {
  local p
  [ ${#PACKAGES[@]} -gt 0 ] || return 0
  case "$PKG" in
    pacman) pacman -T "${PACKAGES[@]}" 2>/dev/null || true ;;   # prints the unsatisfied
    apt)    for p in "${PACKAGES[@]}"; do
              dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' \
                || echo "$p"
            done ;;
    dnf)    for p in "${PACKAGES[@]}"; do
              rpm -q --whatprovides "$p" >/dev/null 2>&1 || echo "$p"
            done ;;
    *)      printf '%s\n' "${PACKAGES[@]}" ;;
  esac
}

# Settings are CNTRL_<NAME>; before the rename they were JARVIS_<NAME>, and the
# app still reads the old name when the new one is unset (backend/config.py).
# The value of <NAME> in env file $2, read the same way.
env_value() {
  local v
  v="$(sed -n "s/^CNTRL_$1=//p" "$2" 2>/dev/null | tail -1)"
  [ -n "$v" ] || v="$(sed -n "s/^JARVIS_$1=//p" "$2" 2>/dev/null | tail -1)"
  printf '%s' "$v" | tr -d "\"'"
}

# A checkout installed as a named instance remembers it (see user_phase), so a
# bare re-run or --check from it inspects that instance, not the default one.
# Before the rename the file was .jarvis-instance, with JARVIS_ names.
if [ -z "$NAME_OPT$CFG_DIR_OPT" ] && [ -n "$REPO_DIR" ]; then
  if [ -f "$REPO_DIR/.cntrl-instance" ]; then
    NAME_OPT="$(sed -n 's/^CNTRL_INSTANCE=//p' "$REPO_DIR/.cntrl-instance" | tail -1)"
    CFG_DIR_OPT="$(sed -n 's/^CNTRL_CONFIG_DIR=//p' "$REPO_DIR/.cntrl-instance" | tail -1)"
  elif [ -f "$REPO_DIR/.jarvis-instance" ]; then
    NAME_OPT="$(sed -n 's/^JARVIS_INSTANCE=//p' "$REPO_DIR/.jarvis-instance" | tail -1)"
    CFG_DIR_OPT="$(sed -n 's/^JARVIS_CONFIG_DIR=//p' "$REPO_DIR/.jarvis-instance" | tail -1)"
    # the old default for that name moves to the new default (rename_upgrade)
    [ "$CFG_DIR_OPT" != "$HOME/.config/jarvis${NAME_OPT:+-$NAME_OPT}" ] || CFG_DIR_OPT=""
  fi
fi

# Instance: the unit name and the config dir. Default is the one instance
# everything else assumes; --name keeps a second one (a test install, say) from
# overwriting the first one's unit, env file and secrets. The app reads the
# config dir from CNTRL_CONFIG_DIR (backend/config.py), set in the unit.
# OLD_UNIT is the same instance's name from before the rename.
case "$NAME_OPT" in
  "")                 UNIT=cntrl; OLD_UNIT=jarvis ;;
  *[!a-zA-Z0-9_-]*)   die "--name wants letters, digits, - or _ only, got '$NAME_OPT'" ;;
  *)                  UNIT="cntrl-$NAME_OPT"; OLD_UNIT="jarvis-$NAME_OPT" ;;
esac
DEFAULT_CFG_DIR="$HOME/.config/cntrl"
OLD_CFG_DIR="$HOME/.config/$OLD_UNIT"
CFG_DIR="${CFG_DIR_OPT:-${CNTRL_CONFIG_DIR:-${JARVIS_CONFIG_DIR:-$HOME/.config/$UNIT}}}"
CFG_DIR="${CFG_DIR/#\~/$HOME}"
# so every `python -m backend.cli ...` this script runs reads THIS instance
export CNTRL_CONFIG_DIR="$CFG_DIR"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
# `systemctl --user` needs this; a shell from su, or some ssh setups, lacks it
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ "$(id -u)" -ne 0 ] && [ -d "/run/user/$(id -u)" ]; then
  export XDG_RUNTIME_DIR="/run/user/$(id -u)"
fi

# The env file settings are read from: this instance's, or until rename_upgrade
# moves it, the same instance's from before the rename.
ENV_SRC="$CFG_DIR/env"
[ -f "$ENV_SRC" ] || [ "$CFG_DIR" != "$HOME/.config/$UNIT" ] || ENV_SRC="$OLD_CFG_DIR/env"

# Durable state (memory/ projects/ skills/ agents/ data/) lives in ONE dir
# outside the checkout — backend/config.py's state_dir. Same precedence as the
# app: --state-dir, then CNTRL_STATE_DIR from the environment or the env file,
# then the default.
DEFAULT_STATE_DIR="$HOME/.local/share/cntrl"
OLD_STATE_DIR="$HOME/.local/share/jarvis"
STATE_DIR="$STATE_DIR_OPT"
[ -n "$STATE_DIR" ] || STATE_DIR="${CNTRL_STATE_DIR:-${JARVIS_STATE_DIR:-}}"
[ -n "$STATE_DIR" ] || STATE_DIR="$(env_value STATE_DIR "$ENV_SRC")"
# A NEW named instance (--name, no env file yet) gets its own state dir: without
# this it used the default instance's (one database for two servers). A named
# instance that already exists keeps what it has been using; once written to its
# env file (user_phase), the line above finds it.
NEW_NAMED=0
[ -n "$NAME_OPT" ] && [ ! -f "$ENV_SRC" ] && NEW_NAMED=1
if [ -z "$STATE_DIR" ] && [ "$NEW_NAMED" = 1 ]; then
  STATE_DIR="$HOME/.local/share/cntrl-$NAME_OPT"
fi
STATE_DIR="${STATE_DIR:-$DEFAULT_STATE_DIR}"
STATE_DIR="${STATE_DIR/#\~/$HOME}"

# The port, same precedence: --port, CNTRL_LAN_PORT (env, then env file), 8000.
# backend/config.py's lan_port and the unit's --port must agree, so both are
# written from this one value. PORT_FIXED: somebody chose it, so it is never
# swapped for a free one (check_port).
PORT="$PORT_OPT" PORT_FIXED=1
[ -n "$PORT" ] || PORT="${CNTRL_LAN_PORT:-${JARVIS_LAN_PORT:-}}"
[ -n "$PORT" ] || PORT="$(env_value LAN_PORT "$ENV_SRC")"
[ -n "$PORT" ] || { PORT=8000; PORT_FIXED=0; }
case "$PORT" in *[!0-9]*) die "--port wants a number, got '$PORT'" ;; esac
# Published pages: CNTRL_PAGES_PORT, else 8090 or the next free one (check_pages_port).
PAGES_PORT="$(env_value PAGES_PORT "$ENV_SRC")" PAGES_FIXED=1
[ -n "$PAGES_PORT" ] || { PAGES_PORT=8090; PAGES_FIXED=0; }
# A unit file means this instance has been installed: people know its address.
installed_before() {
  [ -f "$SYSTEMD_USER_DIR/$UNIT.service" ] || [ -f "$SYSTEMD_USER_DIR/$OLD_UNIT.service" ]
}

# Where the guest images resolve, exactly as the app resolves them (an existing
# box may still run from the old in-checkout layout until migrate-state).
vm_dir() {
  if [ -n "$REPO_DIR" ] && [ -x "$REPO_DIR/.venv/bin/python" ]; then
    (cd "$REPO_DIR" && .venv/bin/python -m backend.cli paths vm_dir 2>/dev/null) && return
  fi
  echo "$STATE_DIR/data/vm"
}

# ---------------------------------------------------------------- preflight --
# Each check appends to MISSING_ROOT (needs the root phase) or MISSING_USER.
MISSING_ROOT=() MISSING_USER=() BLOCKED=() CONFLICT=()

# Said once per install, and only here.
docker_notice() {
  [ -z "${CNTRL_ROOT_DONE:-}" ] || return 0
  if [ "$ARCH" = x86_64 ]; then
    warn "Docker isolates agents less than a virtual machine does. Turning on virtualization in the BIOS later (Intel: VT-x, AMD: SVM Mode) and running this again moves them to VMs."
  else
    warn "Docker isolates agents less than a virtual machine does. If this machine gets a working /dev/kvm later, running this again moves them to VMs."
  fi
}

check_cpu_virt() {
  # A working /dev/kvm settles the question on every architecture — if the
  # kernel published the device, virtualization is on. Check that FIRST, before
  # any flag guessing.
  if [ -e "$SYS/dev/kvm" ]; then
    ok "virtualization enabled (/dev/kvm exists)"
    return 0
  fi

  # Device absent does NOT imply module absent. Inside a container, a sandbox,
  # or any minimal /dev, the module can be loaded on the host while the node is
  # simply not present in this namespace — and telling someone to modprobe a
  # module they already have loaded sends them to fix the wrong machine.
  # Same family of mistake as inferring firmware state from a cpuinfo flag.
  if kvm_module_loaded; then
    bad "/dev/kvm absent, but the kvm module IS loaded"
    fix "this is a namespaced or minimal /dev, not a module problem — bind the"
    fix "  node in (e.g. --dev-bind /dev/kvm /dev/kvm) rather than modprobing"
    MISSING_ROOT+=("kvm-device")
    return 0
  fi

  # KVM cannot work, Docker can: not a problem, a choice already made.
  if [ "$RUNTIME" = docker ]; then
    ok "no KVM on this machine: agents run in Docker containers"
    docker_notice
    return 0
  fi

  # No /dev/kvm. Why depends entirely on the architecture, and getting this
  # wrong is worse than not checking: `vmx`/`svm` are x86-only CPUID flags and
  # aarch64 does not advertise virtualization in /proc/cpuinfo at all, so the
  # naive grep reported "DISABLED IN FIRMWARE" on a working Raspberry Pi and
  # told the operator to go find a BIOS that does not exist.
  if [ "$ARCH" = x86_64 ]; then
    if [ "$RUNTIME" = kvm ]; then
      # Flag present but no device: the module simply is not loaded.
      warn "virtualization supported but /dev/kvm absent — the kvm module is not loaded"
      MISSING_ROOT+=("kvm-module")
    else
      # On AMD the sub-feature bits (svm_lock, npt, nrip_save…) still enumerate
      # when the base SVM bit is masked, which is exactly what a BIOS-disabled
      # machine looks like. This is the one failure no amount of sudo fixes.
      bad "CPU virtualization is DISABLED IN FIRMWARE, so there is no KVM"
      BLOCKED+=("Agents have nowhere to run yet. Either of these fixes it:")
      BLOCKED+=("  - Reboot into BIOS/UEFI and enable virtualization (Intel: VT-x. AMD:")
      BLOCKED+=("    'SVM Mode', usually under Advanced > CPU Configuration). Agents then")
      BLOCKED+=("    run in virtual machines, the strongest isolation.")
      BLOCKED+=("  - Install Docker (https://docs.docker.com/engine/install/), no reboot,")
      BLOCKED+=("    and run this again without --no-docker. Agents then run in containers.")
    fi
  else
    # aarch64: no cpuinfo flag exists to test. KVM needs the CPU to have booted
    # at EL2 and the kernel to have KVM support; both show up as the device
    # appearing, so there is nothing else to probe. Say what is true and do NOT
    # send anyone to a BIOS — a Pi has no such screen.
    bad "no /dev/kvm on $ARCH"
    fix "check the kernel has KVM support and the CPU booted at EL2: dmesg | grep -i kvm"
    fix "  or install Docker (not with --no-docker), and run this again: agents then run in containers"
  fi
}

# Docker, for this user. Required when it is where agents run; next to KVM it is
# an extra (lighter boxes), so there it is never a failure.
check_docker() {
  [ "$DO_DOCKER" = 1 ] || return 0
  if ! have docker; then
    [ "$RUNTIME" = docker ] || return 0
    bad "Docker is not installed, and agents have nowhere else to run here"
    fix "the root phase with --install-docker installs it from $DISTRO's packages and starts it,"
    fix "  and with --docker-group lets $TARGET_USER use it; note that whoever is in that"
    fix "  group can become root on this machine without a password"
    MISSING_ROOT+=("docker" "docker-group")
    return 0
  fi
  docker_state
  if [ "$DOCKER_STATE" = ok ] && [ "$RUNTIME" = docker ] && in_group docker \
     && ! manager_can docker "$SYS/run/docker.sock"; then
    bad "Docker works in this shell, but not for CNTRL's service: $TARGET_USER's service manager started before $TARGET_USER joined the docker group"
    fix "the root phase opens it right away; a reboot does too"
    MISSING_ROOT+=("docker-login")
  elif [ "$DOCKER_STATE" = ok ]; then
    ok "Docker works for $TARGET_USER"
  elif [ "$RUNTIME" != docker ]; then
    warn "Docker is installed but $TARGET_USER cannot use it ($DOCKER_ERR) — Docker boxes stay off, agents run in the VM"
  elif [ "$DOCKER_STATE" = denied ] && in_group docker; then
    bad "$TARGET_USER is in the docker group, but this login is older than that"
    if manager_has_group docker; then
      fix "log out and in again, then run this again"
      MISSING_USER+=("docker-login")
    else
      fix "the root phase opens Docker for it right away; a reboot does too"
      MISSING_ROOT+=("docker-login")
    fi
  elif [ "$DOCKER_STATE" = denied ]; then
    bad "$TARGET_USER may not use Docker (not in the docker group)"
    fix "the root phase with --docker-group adds $TARGET_USER; note that whoever is in"
    fix "  that group can become root on this machine without a password"
    MISSING_ROOT+=("docker-group")
  else
    bad "Docker is installed but does not answer: $DOCKER_ERR"
    fix "sudo systemctl enable --now docker.service"
    MISSING_ROOT+=("docker-daemon")
  fi
}

check_kvm() {
  if [ ! -e "$SYS/dev/kvm" ]; then
    # check_cpu_virt already diagnosed why and printed the right remedy for it;
    # repeating a second, differently-worded guess here only added noise.
    return 0
  fi
  if [ -r "$SYS/dev/kvm" ] && [ -w "$SYS/dev/kvm" ] && ! manager_can kvm "$SYS/dev/kvm"; then
    bad "/dev/kvm opens in this shell, but not for CNTRL's service: $TARGET_USER's service manager started before $TARGET_USER joined the kvm group"
    fix "the root phase opens it right away; a reboot does too"
    MISSING_ROOT+=("kvm-group")
  elif [ -r "$SYS/dev/kvm" ] && [ -w "$SYS/dev/kvm" ]; then
    ok "/dev/kvm readable and writable"
  else
    bad "/dev/kvm exists but $TARGET_USER cannot open it"
    fix "sudo usermod -aG kvm $TARGET_USER   (then log out and back in)"
    fix "  or grant it by udev rule if you would rather not use the group"
    MISSING_ROOT+=("kvm-group")
  fi
}

# What actually matters is whether the device OPENS, not how that was arranged.
# A udev rule granting 0666 makes group membership irrelevant, so demanding the
# group anyway reports a correctly-configured host as broken — the same mistake
# as testing a proxy for the thing instead of the thing.
check_kvm_group() {
  if [ -r "$SYS/dev/kvm" ] && [ -w "$SYS/dev/kvm" ]; then
    ok "kvm device is openable (group membership not required)"
  elif [ -e "$SYS/dev/kvm" ]; then
    : # unopenable device already reported by check_kvm, with the same fix
  elif in_group kvm; then
    ok "$TARGET_USER is in the kvm group"
  else
    # No device yet, so openability cannot be tested. Flag it as a likely need
    # rather than a definite failure.
    warn "$TARGET_USER is not in the kvm group — likely needed once /dev/kvm exists"
    fix "sudo usermod -aG kvm $TARGET_USER"
  fi
}

check_vsock() {
  if [ -e "$SYS/dev/vhost-vsock" ]; then
    ok "/dev/vhost-vsock present"
  else
    bad "/dev/vhost-vsock missing (vhost_vsock module not loaded)"
    fix "sudo modprobe vhost_vsock && echo vhost_vsock | sudo tee /etc/modules-load.d/vhost_vsock.conf"
    MISSING_ROOT+=("vhost-vsock")
  fi
}

check_packages() {
  local missing=() set what must pkgs list need
  plan_packages
  case "$PYTHON_FROM" in
    system)  ok "Python: the system's ($(python3 -V 2>&1 || true))" ;;
    private)
      if [ -x "$PYTHON" ]; then ok "Python: this install's own copy ($PRIVATE/python)"
      elif [ "$PRIVATE_PYTHON" = 1 ]; then ok "Python: a private copy ($PY_VERSION) goes into $PRIVATE, the system's stays as it is"
      else ok "Python: $(python3 -V 2>&1 || true) is not one of the tested ones (3.11 to 3.14), so a private copy ($PY_VERSION) goes into $PRIVATE; the system's stays as it is"
      fi ;;
  esac
  for set in ${PKG_SETS[@]+"${PKG_SETS[@]}"}; do
    IFS='|' read -r what must pkgs <<<"$set"
    if [ "$must" = must ]; then missing+=("$what")
    else warn "not installed: $what. Nothing waits for it; the root step installs it if it can"; fi
  done
  if [ ${#missing[@]} -eq 0 ]; then
    ok "system packages present"
  else
    printf -v list '%s, ' "${missing[@]}"
    bad "missing packages: ${list%, }"
    for set in "${PKG_SETS[@]}"; do
      IFS='|' read -r what must pkgs <<<"$set"
      need="$(set_needs "$pkgs")"
      # shellcheck disable=SC2086  # one word per package
      if [ "$must" = must ] && [ -n "$need" ]; then fix "$(pkg_command $need)"; fi
    done
    if [ "$PYTHON_FROM" = missing ]; then fix "or, for Python, no root at all: $(private_python_command)"; fi
    MISSING_ROOT+=("packages")
  fi
}

check_node() {
  [ "$BUILD_FRONTEND" = 1 ] || return 0
  find_node
  if [ "$NODE_FROM" = system ]; then ok "Node: the system's ($(node -v))"
  else ok "Node: none here that can build the web app, so a private copy ($NODE_VERSION) in $PRIVATE does; the system gets none"; fi
}

# rclone is for backups alone, and they are off until a remote is set.
BACKUPS=off                    # or on, or broken: on, without rclone
check_rclone() {
  if [ -n "$(env_value BACKUP_REMOTE "$ENV_SRC")" ] \
     || grep -E '"remote": *"[^"]' "${ENV_SRC%/env}/backup.json" >/dev/null 2>&1; then BACKUPS=on; fi
  if have rclone || [ -x "$HOME/.local/bin/rclone" ]; then return 0; fi
  if [ "$BACKUPS" = on ]; then
    BACKUPS=broken
    warn "a backup remote is set, but rclone is not installed: nothing is backed up (Settings > Backup says how to get it)"
  else
    ok "backups are off, so rclone is not installed (Settings > Backup says how to get it when you want them)"
  fi
}

# Something else on our port makes the service crash-loop with "address already
# in use" buried in the journal. Our own running service is not a conflict.
port_taken() { have ss && [ -n "$(ss -Hltn "sport = :$1" 2>/dev/null)" ]; }

# Is unit $1 what listens on port $2? A unit that dies on a taken port and is
# started again counts as active for a moment each time, so its process id has
# to be the listener's (ss names the user's own processes).
unit_listens() {
  systemctl --user is-active --quiet "$1" 2>/dev/null || return 1
  local pid; pid="$(systemctl --user show "$1" -p MainPID --value 2>/dev/null || true)"
  case "$pid" in ''|0) return 0 ;; esac
  ss -Hltnp "sport = :$2" 2>/dev/null | grep "pid=$pid," >/dev/null
}

next_free_port() {   # next_free_port <first> [ports to leave alone...]
  local p="$1" last=$(($1 + 200)) other used
  shift
  while [ "$p" -lt "$last" ]; do
    used=0
    if port_taken "$p"; then used=1; fi
    for other in "$@"; do [ "$p" != "$other" ] || used=1; done
    [ "$used" = 1 ] || { echo "$p"; return 0; }
    p=$((p + 1))
  done
  die "no free port between $((last - 200)) and $last"
}

check_port() {
  have ss || return 0
  local was="$PORT" free
  if ! port_taken "$PORT"; then
    ok "port $PORT is free"
  elif unit_listens "$UNIT" "$PORT"; then
    ok "port $PORT is in use by the running $UNIT.service"
  elif unit_listens "$OLD_UNIT" "$PORT"; then
    ok "port $PORT is in use by the running $OLD_UNIT.service (this install, before the rename)"
  else
    free="$(next_free_port "$((PORT + 1))" "$PAGES_PORT")"
    if [ "$PORT_FIXED" = 0 ] && ! installed_before; then
      PORT="$free"
      ok "port $was is taken by another program: the web UI will use $PORT"
    else
      bad "port $PORT is already taken by another program"
      fix "pick a free one: bash ${REPO_DIR:-.}/scripts/install.sh --port $free   (ss -ltnp shows who has $PORT)"
      CONFLICT+=("port")
    fi
  fi
}

# The published-pages server has its own port. Nobody is paired with it, so a
# port it could never get is swapped even on an install that exists.
check_pages_port() {
  [ "$NEW_NAMED" = 0 ] || return 0            # named_ports picks those
  have ss || return 0
  local was="$PAGES_PORT"
  if unit_listens "$UNIT-pages" "$was" || unit_listens "$OLD_UNIT-pages" "$was"; then return 0; fi
  if ! port_taken "$was" && [ "$was" != "$PORT" ]; then return 0; fi
  if [ "$PAGES_FIXED" = 1 ]; then
    warn "port $was (published pages, CNTRL_PAGES_PORT) is taken by another program: pages stay off until you pick another"
    return 0
  fi
  PAGES_PORT="$(next_free_port "$((was + 1))" "$PORT")"
  ok "port $was is taken by another program: published pages will use $PAGES_PORT"
}

# Room for what is still to be downloaded and built, per disk: a build that runs
# out half-way leaves a full system disk behind. The sizes are rounded up.
DISK_SHORT=0
disk_of() {   # "<device>|<free MB>|<mount point>" of the disk $1 is, or would be, on
  local d="$1"
  while [ ! -e "$d" ] && [ "$d" != / ]; do d="$(dirname "$d")"; done
  df -Pk "$d" 2>/dev/null | awk 'NR == 2 { printf "%s|%d|%s\n", $1, $4 / 1024, $6 }'
}
gb() { awk -v mb="$1" 'BEGIN { printf "%.1f GB", mb / 1024 }'; }
check_disk() {
  have df || return 0
  local want=() w mb dir what mount free need line
  if [ -n "$REPO_DIR" ]; then
    [ -d "$REPO_DIR/.venv" ] || want+=("600|$REPO_DIR|the python venv")
    if [ "$PYTHON_FROM" = private ] && [ ! -d "$PRIVATE/python" ]; then
      want+=("150|$REPO_DIR|a private Python")
    fi
    if [ "$BUILD_FRONTEND" = 1 ] && [ "$NODE_FROM" = private ] && [ ! -d "$PRIVATE/node" ]; then
      want+=("250|$REPO_DIR|a private Node")
    fi
    if [ "$BUILD_FRONTEND" = 1 ] && [ ! -d "$REPO_DIR/frontend/node_modules" ]; then
      want+=("900|$REPO_DIR|the web app build")
    fi
  fi
  if [ "$RUNTIME" != docker ] && [ "$BUILD_IMAGE" = 1 ] \
     && ! ls "$STATE_DIR"/data/vm/base-v*.qcow2 >/dev/null 2>&1; then
    want+=("6000|$STATE_DIR|the VM image")
  fi
  if { [ "$RUNTIME" = docker ] || docker_works; } && ! docker image inspect jav3-guest-turn:latest >/dev/null 2>&1; then
    dir="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
    case "$dir" in /*) ;; *) dir=/var/lib/docker ;; esac
    want+=("4000|$dir|the Docker image")
  fi
  # what shares a disk shares its free space: added up per device
  while IFS='|' read -r mount free need what; do
    if [ "$free" -ge "$need" ]; then
      ok "disk $mount: $(gb "$free") free, this needs about $(gb "$need") there ($what)"
    else
      bad "disk $mount: only $(gb "$free") free, this needs about $(gb "$need") there ($what)"
      line="make room on it"
      case "$what" in *VM*) line="$line, or keep the state on a bigger disk: --state-dir <dir>" ;; esac
      fix "$line"
      MISSING_USER+=("disk"); DISK_SHORT=1
    fi
  done < <(
    for w in ${want[@]+"${want[@]}"}; do
      IFS='|' read -r mb dir what <<<"$w"
      printf '%s|%s|%s\n' "$(disk_of "$dir")" "$mb" "$what"
    done | awk -F'|' 'NF == 5 { free[$1] = $2; mount[$1] = $3; need[$1] += $4
                               what[$1] = what[$1] (what[$1] ? ", " : "") $5 }
                      END { for (d in need) print mount[d] "|" free[d] "|" need[d] "|" what[d] }')
}

check_linger() {
  local l; l="$(loginctl show-user "$TARGET_USER" -p Linger --value 2>/dev/null || echo no)"
  if [ "$l" = yes ]; then
    ok "systemd linger enabled for $TARGET_USER"
  else
    bad "linger disabled for $TARGET_USER (the service would die at logout)"
    fix "sudo loginctl enable-linger $TARGET_USER"
    MISSING_ROOT+=("linger")
  fi
}

# Everything that depends on there being a checkout. Skipped in remote mode,
# where we are asking "can this machine host CNTRL", not "is it installed".
check_user_side() {
  if [ -z "$REPO_DIR" ] || [ ! -d "$REPO_DIR/backend" ]; then
    warn "no CNTRL checkout here — skipping install-state checks"
    return 0
  fi
  [ "$DO_CHECK" != 1 ] || check_built
  check_conflicts
  [ "$DO_CHECK" != 1 ] || check_installed
}

# What this very script builds: reported by --check, not by the run that is
# about to build it.
check_built() {
  if "$REPO_DIR/.venv/bin/python" -m pip --version >/dev/null 2>&1; then ok "python venv built"
  elif [ -e "$REPO_DIR/.venv" ]; then
    bad ".venv is half-made (no pip): the install rebuilds it"; fix "bash $REPO_DIR/scripts/install.sh"; MISSING_USER+=("venv")
  else bad "no .venv"; fix "bash $REPO_DIR/scripts/install.sh"; MISSING_USER+=("venv"); fi

  if [ -f "$REPO_DIR/frontend/dist/index.html" ]; then ok "frontend built"
  else bad "frontend not built"; fix "bash $REPO_DIR/scripts/install.sh"; MISSING_USER+=("frontend"); fi
}

RENAMING=0
check_conflicts() {
  # An install from before the rename: a full run moves it (rename_upgrade),
  # so "create the env file / install the unit" would be the wrong advice.
  if ! rename_pending; then :
  elif [ "$DO_CHECK" != 1 ]; then
    ok "an install from before the rename to CNTRL ($OLD_UNIT.service): this run moves it to $UNIT.service"
    RENAMING=1
  else
    bad "an install from before the rename to CNTRL ($OLD_UNIT.service, $OLD_CFG_DIR)"
    fix "bash $REPO_DIR/scripts/install.sh   (moves it to $UNIT.service and $CFG_DIR; or --rename-only)"
    MISSING_USER+=("rename")
    RENAMING=1
  fi

  # Another app (or another CNTRL checkout) already owning this instance's
  # config dir or unit name: installing would overwrite it. --name avoids both.
  if [ "$RENAMING" = 1 ]; then :
  elif [ -d "$CFG_DIR" ] && [ ! -s "$CFG_DIR/env" ] && [ -n "$(foreign_files "$CFG_DIR")" ]; then
    bad "$CFG_DIR already holds files from something else (no CNTRL env file in it)"
    fix "install beside it: bash $REPO_DIR/scripts/install.sh --name <name>   (or --config-dir <dir>)"
    CONFLICT+=("config-dir")
  fi
  local unitf="$HOME/.config/systemd/user/$UNIT.service" wd
  if [ -f "$unitf" ]; then
    wd="$(sed -n 's/^WorkingDirectory=//p' "$unitf" | head -1)"
    if [ -n "$wd" ] && [ "$wd" != "$REPO_DIR" ]; then
      bad "$UNIT.service belongs to another checkout ($wd)"
      fix "install beside it: bash $REPO_DIR/scripts/install.sh --name <name>"
      CONFLICT+=("unit")
    fi
  fi
}

check_installed() {
  # after a conflict (or with a rename owed), "create the env file / install
  # the unit" is exactly the wrong advice, so those two lines stay quiet
  if [ ${#CONFLICT[@]} -gt 0 ] || [ "$RENAMING" = 1 ]; then :
  elif [ -f "$CFG_DIR/env" ]; then ok "config file present"
  else bad "no $CFG_DIR/env"; fix "mkdir -p $CFG_DIR && touch $CFG_DIR/env && chmod 600 $CFG_DIR/env"; MISSING_USER+=("config"); fi

  if [ ${#CONFLICT[@]} -gt 0 ] || [ "$RENAMING" = 1 ]; then :
  elif [ -f "$HOME/.config/systemd/user/$UNIT.service" ]; then ok "systemd user unit $UNIT.service installed"
  else bad "$UNIT.service not installed"; fix "bash $REPO_DIR/scripts/install.sh"; MISSING_USER+=("unit"); fi

  local vmd; vmd="$(vm_dir)"
  if [ "$RUNTIME" = docker ]; then :         # no VM, no VM image
  elif ls "$vmd"/base-v*.qcow2 >/dev/null 2>&1; then ok "guest golden image present ($vmd)"
  else bad "no guest golden image"; fix "VM_DIR=$vmd bash $REPO_DIR/vm/build_base.sh"; MISSING_USER+=("image"); fi

  if [ -f "$REPO_DIR/data/jarvis.db" ] && [ ! -f "$STATE_DIR/data/jarvis.db" ]; then
    warn "state is still inside the checkout ($REPO_DIR) — it keeps working there"
    fix "systemctl --user stop $UNIT && $REPO_DIR/.venv/bin/python -m backend.cli migrate-state && systemctl --user start $UNIT"
  fi
}

preflight() {
  step "preflight${VERSION:+ for CNTRL $VERSION} — $DISTRO, $ARCH, package manager: $PKG, user: $TARGET_USER"
  check_cpu_virt
  if [ "$RUNTIME" != docker ]; then
    check_kvm
    check_kvm_group
    check_vsock
  fi
  check_docker
  check_packages
  check_node
  check_rclone
  check_linger
  check_port
  check_pages_port
  check_disk
  check_user_side
}

# --------------------------------------------------------------- root phase --
# What the root phase changed on the system, printed at the end so it can be
# reverted; and whether any step failed (never reported as ok).
CHANGES=() ROOT_FAILED=0

# NOT -Sy (a partial upgrade, unsupported on Arch). And if the local sync db is
# newer than the system, even installing only the missing packages can drag
# installed libraries forward as dependencies: the same breakage. So ask pacman
# what it WOULD install, and refuse if any of it is already installed.
pacman_install() {
  local need=("$@") plan=() q upgrades=() planned
  # the way out of each: a decision for the person, as other services run here too
  local upgrade="A full system upgrade, the only kind Arch supports, fixes that
       (sudo pacman -Syu; it can bring a new kernel, and then wants a reboot)."
  planned="$(pacman -Sp --print-format '%n' "${need[@]}" 2>/dev/null)" \
    || die "pacman cannot resolve: ${need[*]}. If a package is 'not found', the
       package database is stale. $upgrade"
  mapfile -t plan <<<"$planned"
  for q in "${plan[@]}"; do
    [ -n "$q" ] || continue
    if pacman -Q "$q" >/dev/null 2>&1; then upgrades+=("$q"); fi
  done
  if [ ${#upgrades[@]} -gt 0 ]; then
    die "installing ${need[*]} would also upgrade installed packages: ${upgrades[*]}
       (the sync db is newer than your system: a partial upgrade, which Arch
       does not support). $upgrade"
  fi
  if ! run_install pacman -S --noconfirm "${need[@]}"; then
    [ -n "$GONE" ] || die "pacman could not install: ${need[*]}"
    die "pacman could not install: ${need[*]}. The mirrors no longer have
       $GONE (404): they have moved on from this machine's
       package database. $upgrade"
  fi
}

# Run a package manager's install. When it fails, GONE has the files its mirrors
# answered 404 for: a wall of output, and that is the part that matters.
GONE=""
run_install() {
  local log rc=0
  log="$(mktemp)"
  LC_ALL=C DEBIAN_FRONTEND=noninteractive "$@" 2>&1 | tee "$log" || rc=1
  GONE="$(sed -nE -e "s/.*failed retrieving file '([^']*)'.* 404.*/\1/p" \
                  -e 's/.*Failed to fetch [^ ]*\/([^ \/]*) +404 .*/\1/p' \
                  -e 's/.*Status code: 404 for [^ ]*\/([^ \/]*) .*/\1/p' "$log" | sort -u | tr '\n' ' ')"
  GONE="${GONE% }"
  rm -f "$log"
  return "$rc"
}

# Load a module now and persist it for boot, but only when that means
# something: a built-in module needs neither (and a modules-load entry for one
# logs a failure at boot on some kernels), and a failed modprobe (blacklisted,
# or module loading locked on a hardened kernel) is reported, not persisted.
load_module() {
  local mod="$1" conf="$2" fn
  fn="$(modinfo -F filename "$mod" 2>/dev/null || true)"
  if [ -z "$fn" ]; then
    bad "this kernel has no $mod module"; ROOT_FAILED=1; return 0
  fi
  if [ "$fn" = "(builtin)" ]; then
    ok "$mod is built into the kernel — nothing to load or persist"; return 0
  fi
  if ! modprobe "$mod"; then
    bad "modprobe $mod failed (blacklisted, or module loading locked on this kernel?) — not persisted"
    ROOT_FAILED=1; return 0
  fi
  if grep -qx "$mod" "$conf" 2>/dev/null; then
    ok "$mod loaded (already persisted in $conf)"
  else
    printf '%s\n' "$mod" >> "$conf"
    CHANGES+=("$conf: $mod   (revert: remove the line; modprobe -r $mod)")
    ok "$mod loaded and persisted in $conf"
  fi
}

install_packages() {
  case "$PKG" in
    apt)    run_install apt-get install -y -qq --no-upgrade "$@" \
              || die "apt-get could not install: $*${GONE:+. The mirrors do not have $GONE (404)}" ;;
    pacman) pacman_install "$@" ;;
    dnf)    run_install dnf install -y -q "$@" \
              || die "dnf could not install: $*${GONE:+. The mirrors do not have $GONE (404)}" ;;
    *)      die "unknown package manager — install these by hand: $*" ;;
  esac
}

root_packages() {
  step "packages ($PKG)"
  local set what must pkgs need=() any=0 undo
  plan_packages
  for set in ${PKG_SETS[@]+"${PKG_SETS[@]}"}; do
    IFS='|' read -r what must pkgs <<<"$set"
    mapfile -t need < <(set_needs "$pkgs")
    [ ${#need[@]} -gt 0 ] || continue
    if [ "$any" = 0 ] && [ "$PKG" = apt ]; then
      apt-get update -qq || warn "apt-get update failed: going on with the package lists that are here"
    fi
    any=1
    echo "  installing only what is missing: ${need[*]}"
    # in a subshell, so that its `die` ends only this set: the others, the groups
    # and linger below do not depend on it and must not wait for it
    if (install_packages "${need[@]}"); then
      ok "installed: ${need[*]}"
      case "$PKG" in
        pacman) undo="pacman -Rs" ;;
        apt)    undo="apt-get remove" ;;
        *)      undo="dnf remove" ;;
      esac
      CHANGES+=("packages installed: ${need[*]}   (revert: $undo ${need[*]})")
    elif [ "$must" = must ]; then
      bad "not installed: ${need[*]} (why is above)"; ROOT_FAILED=1
      if [ "$what" = python ]; then
        fix "for Python there is another way, without root and without an upgrade: a copy for CNTRL alone."
        fix "  As $TARGET_USER: $(private_python_command)"
      fi
    else
      warn "not installed: ${need[*]} (why is above). Nothing waits for it, this goes on"
    fi
  done
  [ "$any" = 1 ] || ok "all packages already installed — nothing to do (installed ones are never upgraded here)"
}

root_kvm() {
  if [ "$RUNTIME" = docker ]; then
    ok "no KVM on this machine, agents run in Docker: no kernel module or kvm group needed"
    return 0
  fi
  step "kvm + vsock kernel modules"
  local kvm_mod="" failed_before="$ROOT_FAILED"
  if cpu_flag vmx; then kvm_mod=kvm_intel; fi
  if cpu_flag svm; then kvm_mod=kvm_amd; fi
  if [ -e "$SYS/dev/kvm" ]; then
    ok "/dev/kvm present — nothing to load"
  elif [ -z "$kvm_mod" ]; then
    warn "no vmx/svm flag — virtualization is off in firmware; skipping modprobe"
    warn "enable VT-x / SVM Mode in BIOS and re-run this phase"
  else
    load_module "$kvm_mod" "$SYS/etc/modules-load.d/kvm.conf"
  fi
  if [ -e "$SYS/dev/vhost-vsock" ]; then
    ok "/dev/vhost-vsock present (module loaded or built in) — nothing to load"
  else
    load_module vhost_vsock "$SYS/etc/modules-load.d/vhost_vsock.conf"
  fi
  if [ "$ROOT_FAILED" != "$failed_before" ] && [ ! -e "$SYS/dev/kvm" ] && [ "$DO_DOCKER" = 1 ] && have docker; then
    # not a failure of the install: agents have Docker to run in
    ROOT_FAILED="$failed_before"
    warn "KVM does not load on this machine: agents run in Docker containers instead"
  fi

  step "kvm group"
  # /dev/kvm and /dev/vhost-vsock are group kvm; the service user must be in it
  # or rootless qemu cannot open them.
  if ! getent group kvm >/dev/null; then
    if groupadd -r kvm; then CHANGES+=("group kvm created   (revert: groupdel kvm)"); fi
  fi
  join_group kvm "$SYS/dev/kvm" "$SYS/dev/vhost-vsock"
}

# Put the target user in group $1, and open what the group is for ($2...).
#
# A group reaches only what starts after the next login, and the user's running
# systemd manager not even then (manager_has_group). An ACL entry for the user on
# the device or socket itself works at once and for every process of theirs. It
# lasts until the next boot, which is also when the group takes over.
OLD_MANAGER=()
join_group() {
  local group="$1" path new=0 opened=1 paths=()
  shift
  if in_group "$group"; then
    ok "$TARGET_USER is already in group $group"
  elif usermod -aG "$group" "$TARGET_USER"; then
    CHANGES+=("$TARGET_USER added to group $group   (revert: gpasswd -d $TARGET_USER $group)")
    ok "$TARGET_USER added to group $group"
    new=1
  else
    bad "could not add $TARGET_USER to group $group"; ROOT_FAILED=1
    return 0
  fi
  for path in "$@"; do
    if [ ! -e "$path" ] || open_anyway "$path"; then continue; fi
    # (a new member's shell needs it too, whatever the manager has)
    if [ "$new" = 0 ] && manager_has_group "$group"; then continue; fi
    if have setfacl && setfacl -m "u:$TARGET_USER:rw" "$path" 2>/dev/null; then paths+=("$path"); else opened=0; fi
  done
  if [ ${#paths[@]} -gt 0 ]; then
    CHANGES+=("$TARGET_USER may use ${paths[*]} until the next boot (or until it is made anew), without a new login   (revert: setfacl -x u:$TARGET_USER ${paths[*]})")
    ok "$TARGET_USER can use it right away, no new login needed"
  fi
  [ "$opened" = 1 ] || OLD_MANAGER+=("$group")
}

# The one command that gives a running manager its new groups, and what it costs.
manager_restart_note() {
  local uid; uid="$(id -u "$TARGET_USER")"
  printf '  %s'"'"'s background services started before it joined %s, and a new login does\n' "$TARGET_USER" "$1"
  printf '  not change that. Reboot when it suits you, or run:\n\n'
  printf '      sudo systemctl restart user@%s.service\n\n' "$uid"
  printf '  Careful: that stops every other background service %s runs too, and ends\n' "$TARGET_USER"
  printf '  a desktop session of theirs if one is open.\n'
}

root_docker() {
  [ "$DO_DOCKER" = 1 ] || return 0
  if ! have docker; then
    [ "$RUNTIME" != docker ] || warn "Docker is not installed: agents cannot run here until it is (--install-docker)"
    return 0
  fi
  if [ "$INSTALL_DOCKER" = 1 ] && ! docker_works; then
    step "Docker"
    if systemctl enable --now docker.service; then
      CHANGES+=("docker.service starts now and at every boot   (revert: systemctl disable --now docker.service)")
      ok "Docker started"
    else
      bad "Docker does not start (why: journalctl -u docker.service -n 50)"; ROOT_FAILED=1
    fi
  fi
  getent group docker >/dev/null || return 0          # rootless Docker: no group to join
  if [ "$DOCKER_GROUP" != 1 ] && ! in_group docker; then
    [ "$RUNTIME" = docker ] || return 0               # KVM runs the agents; Docker is an extra
    step "docker group"
    printf '  Agents run in Docker on this machine, and %s may not use it yet. Adding\n' "$TARGET_USER"
    printf '  %s to the docker group fixes that. Whoever is in that group can become root\n' "$TARGET_USER"
    printf '  on this machine without a password.\n'
    local reply=""
    if [ "$ASSUME_YES" != 1 ] && [ -t 0 ] && [ -t 1 ]; then
      read -r -p "  Add $TARGET_USER to the docker group? [y/N] " reply || reply=""
    fi
    case "$reply" in
      [yY]*) ;;
      *) warn "not added: agents cannot run here until you run this again with --docker-group"; return 0 ;;
    esac
  else
    step "docker group"
  fi
  join_group docker "$SYS/run/docker.sock"
}

root_linger() {
  step "linger"
  if [ "$(loginctl show-user "$TARGET_USER" -p Linger --value 2>/dev/null)" = yes ]; then
    ok "linger already enabled for $TARGET_USER"
  elif loginctl enable-linger "$TARGET_USER"; then
    CHANGES+=("linger enabled for $TARGET_USER   (revert: loginctl disable-linger $TARGET_USER)")
    ok "linger enabled for $TARGET_USER (user service survives logout and reboot)"
  else
    bad "loginctl enable-linger $TARGET_USER failed"; ROOT_FAILED=1
  fi
}

root_phase() {
  [ "$(id -u)" -eq 0 ] || die "--root-phase must run as root (use sudo)"
  id "$TARGET_USER" >/dev/null 2>&1 || die "no such user: $TARGET_USER (pass --user)"

  # Every step runs whatever became of the one before it. Groups come before
  # linger: a manager that linger starts now then has them.
  root_packages
  root_kvm
  root_docker
  root_linger

  step "what this phase changed"
  if [ ${#CHANGES[@]} -eq 0 ]; then
    printf '  nothing\n'
  else
    printf '  - %s\n' "${CHANGES[@]}"
  fi
  if [ ${#OLD_MANAGER[@]} -gt 0 ]; then
    printf '\n%sone thing left:%s\n' "$YELLOW" "$OFF"
    manager_restart_note "${OLD_MANAGER[*]}"
  fi
  if [ "$ROOT_FAILED" = 1 ]; then
    printf '\n%sroot phase finished with failures (MISS lines above).%s Fix them, then run it again:\n\n    %s\n\n' \
      "$RED" "$OFF" "$(root_command)"
    exit 1
  fi
  [ "$NESTED" = 0 ] || return 0            # the install that started this goes on by itself
  printf '\n%sroot phase done.%s Now run, as %s:\n\n    bash %s/scripts/install.sh%s\n\n' \
    "$BOLD" "$OFF" "$TARGET_USER" "$REPO_DIR" "$(kept_flags)"
}

# The one sudo command, with the flags this run was given.
root_command() {
  local flags="" install="" reason dir="<path-to-cntrl-checkout>"
  if [ -n "$REPO_DIR" ]; then dir="$(printf %q "$REPO_DIR")"; fi
  if [ "$DOCKER_GROUP" = 1 ]; then flags=" --docker-group"; fi
  if [ "$INSTALL_DOCKER" = 1 ]; then install=" --install-docker"; fi
  for reason in ${MISSING_ROOT[@]+"${MISSING_ROOT[@]}"}; do
    [ "$reason" != docker ] || install=" --install-docker"
    [ "$reason" != docker-group ] || flags=" --docker-group"
    [ "$reason" != docker-daemon ] || printf 'sudo systemctl enable --now docker.service && '
  done
  printf 'sudo bash %s/scripts/install.sh --root-phase --user %s%s%s' \
    "$dir" "$TARGET_USER" "$install$flags" "$(kept_flags)"
}

# -------------------------------------------------------- state migration ----
# Runs BEFORE anything else touches local state. CNTRL's durable data is all
# outside git — memory/, projects/, skills/, agents/ and the SQLite DB — so on a
# migration it exists in exactly one place and a silent skip here loses it.
# Hence: unreachable source is a hard failure, never a warning.
#
# The source may be either layout: an old install keeps its state inside the
# checkout (<path>/data/jarvis.db), a new one in its state dir. Either way it
# lands in THIS box's $STATE_DIR. tools/ is not copied: tools are code and come
# with the checkout.
pull_state() {
  local spec="$1" host path root
  host="${spec%%:*}"
  path="${spec#*:}"
  [ "$host" != "$spec" ] || die "--from wants host:path (e.g. user@host:cntrl)"
  [ -n "$path" ] || path="cntrl"

  step "migrate durable state from $host:$path into $STATE_DIR"

  ssh -o ConnectTimeout=10 -o BatchMode=yes "$host" true 2>/dev/null \
    || die "cannot reach $host over ssh.
       Refusing to continue: this phase is the only copy of CNTRL's durable
       state (memory/, projects/, skills/, agents/, data/jarvis.db) and
       skipping it silently would start a fresh install over the top of a
       migration. Fix the source host, then re-run with the same --from."

  ssh "$host" "test -d '$path'" \
    || die "$host:$path does not exist or is not a directory"

  # Which layout? A DB directly under <path> means <path> is the state root
  # (an old checkout, or a state dir named outright). Otherwise ask the source
  # install where its state dir resolves.
  if ssh "$host" "test -f '$path/data/jarvis.db'"; then
    root="$path"
  else
    root="$(ssh "$host" "cd '$path' && ./.venv/bin/python -m backend.cli paths state_dir" 2>/dev/null || true)"
    if [ -z "$root" ]; then
      root='.local/share/cntrl'
      ssh "$host" "test -f '$root/data/jarvis.db'" || root='.local/share/jarvis'
    fi
    ssh "$host" "test -f '$root/data/jarvis.db'" \
      || die "no data/jarvis.db under $host:$path or its state dir ($root)"
  fi
  ok "source state root: $host:$root"

  # Refuse to clobber. On a genuine migration the target is empty; if it is not,
  # the operator gets to decide rather than discovering it afterwards.
  if [ "$FORCE" -ne 1 ]; then
    local d
    for d in memory projects skills agents; do
      if [ -n "$(ls -A "$STATE_DIR/$d" 2>/dev/null | grep -v '^\.gitkeep$' || true)" ]; then
        die "$STATE_DIR/$d is not empty — refusing to overwrite existing state.
       Re-run with --force if you really mean to replace it."
      fi
    done
    if [ -f "$STATE_DIR/data/jarvis.db" ]; then
      die "$STATE_DIR/data/jarvis.db already exists — refusing to overwrite.
       Re-run with --force if you really mean to replace it."
    fi
  fi

  # Snapshot the source DB through SQLite's backup API rather than copying the
  # file. A live database in WAL mode cannot be safely cp'd — you get a torn
  # read or a missing -wal and the copy opens corrupt. .backup is consistent
  # even against a running CNTRL. Plain python3: a state dir has no venv.
  step "  snapshotting the source database"
  # The snapshot holds every conversation and the users' bcrypt hashes: it is
  # created 0600 (umask 077) and removed on ANY exit from here on, success or
  # not — a failed migration must not leave a world-readable copy behind.
  local cleanup
  cleanup="rm -f '$root/data/jarvis.migrate.db'"
  # expanded now: the EXIT trap may fire after this function's locals are gone
  trap "ssh $(printf %q "$host") $(printf %q "$cleanup") >/dev/null 2>&1 || true" EXIT
  ssh "$host" "cd '$root' && umask 077 && python3 - <<'PY'
import sqlite3, os
src = 'data/jarvis.db'
dst = 'data/jarvis.migrate.db'
if os.path.exists(dst):
    os.remove(dst)
con = sqlite3.connect(src)
out = sqlite3.connect(dst)
os.chmod(dst, 0o600)
with out:
    con.backup(out)
out.close(); con.close()
print('snapshot ok', os.path.getsize(dst), 'bytes')
PY" || die "could not snapshot the source database"

  step "  copying files"
  mkdir -p "$STATE_DIR/data"
  # One rsync per directory: rsync only accepts a single remote host per
  # invocation, and the multi-source form silently does the wrong thing.
  #
  # data/vm is deliberately excluded: it is many GB of qcow2 AND it is built for
  # the source host's architecture, so copying it to a different box produces an
  # image that boots to nothing. install.sh rebuilds it natively instead.
  local d
  for d in memory projects skills agents; do
    if ssh "$host" "test -d '$root/$d'"; then
      rsync -a --info=stats1 \
        --exclude '__pycache__' --exclude '*.pyc' --exclude '.venv' \
        --exclude 'node_modules' --exclude 'dist' --exclude '.ephemeral-notes' \
        "$host:$root/$d/" "$STATE_DIR/$d/"
      ok "  $d"
    else
      warn "  $d not present on the source — skipped"
    fi
  done
  # Secret-bearing files land 0600 from the first byte (--chmod), not with
  # the source's mode until a chmod catches up.
  local private=(--chmod=D0700,F0600)
  rsync -a "${private[@]}" "$host:$root/data/jarvis.migrate.db" "$STATE_DIR/data/jarvis.db"
  # The JWT secret comes too, or every existing login token is invalidated.
  rsync -a "${private[@]}" "$host:$root/data/jwt_secret" "$STATE_DIR/data/jwt_secret" 2>/dev/null \
    || warn "no data/jwt_secret on the source (existing sessions will need a re-login)"
  mkdir -p "$CFG_DIR"
  chmod 700 "$CFG_DIR"
  # the source's config dir: ~/.config/cntrl, or ~/.config/jarvis before the rename
  local scfg=.config/cntrl
  ssh "$host" "test -f '$scfg/env'" || scfg=.config/jarvis
  rsync -a "${private[@]}" "$host:$scfg/env" "$CFG_DIR/env" 2>/dev/null \
    || warn "no ~/$scfg/env on the source — you will need to set the API key"
  rsync -a "${private[@]}" "$host:$scfg/secrets.json" "$CFG_DIR/secrets.json" 2>/dev/null \
    || true
  # The source's env may pin ITS state dir; this box's is $STATE_DIR. A source
  # from before the rename has JARVIS_ names: they become CNTRL_ ones here.
  rename_env_names "$CFG_DIR/env" || true
  if grep -q '^CNTRL_STATE_DIR=' "$CFG_DIR/env" 2>/dev/null; then
    sed -i "s#^CNTRL_STATE_DIR=.*#CNTRL_STATE_DIR=$STATE_DIR#" "$CFG_DIR/env"
  fi
  ssh "$host" "rm -f '$root/data/jarvis.migrate.db'" || true
  trap - EXIT

  step "  verifying the copy"
  "$PYTHON" - "$STATE_DIR/data/jarvis.db" <<'PY'
import sqlite3, sys
db = sys.argv[1]
con = sqlite3.connect(db)
r = con.execute("PRAGMA integrity_check").fetchone()[0]
if r != "ok":
    raise SystemExit(f"integrity_check failed: {r}")
n = con.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
print(f"  integrity ok, {n} conversations")
PY
  ok "state migrated"
}

# ------------------------------------------------------- the CNTRL rename ---
# An install from before the rename runs as jarvis[-<name>].service, with its
# config in ~/.config/jarvis[-<name>] and its state in ~/.local/share/jarvis. The
# app still runs from those as they are (backend/config.py); this moves them to
# the CNTRL names, once, with the old service stopped:
#   - the old units are stopped, disabled and removed (their .d drop-ins move to
#     the new names); install_units installs the new ones
#   - the config dir and the state dir move only when the new one holds nothing
#     of the server's; nothing is ever overwritten, and anything that could not
#     move is named. The old state dir becomes a symlink to the new one.
#   - JARVIS_ lines in the env file become CNTRL_ ones (the old file is kept as
#     env.bak); the mDNS name stays jav3.local, so paired computers still find it
# A second run finds nothing to do and says so.

OLD_UNITS=(service pages.service backup.service backup.timer image-rebuild.service
           image-rebuild.timer)
# What the terminal client keeps in ~/.config/cntrl (it shares the dir with the
# server's env and secrets): never "something else", never the server's.
CLIENT_FILES=" credentials.json tui.json history.jsonl themes update-check.json restart.json server.json "

old_unit_file() {   # old_unit_file service -> .../jarvis.service
  case "$1" in service) echo "$SYSTEMD_USER_DIR/$OLD_UNIT.service" ;;
               *) echo "$SYSTEMD_USER_DIR/$OLD_UNIT-$1" ;; esac
}

foreign_files() {   # entries of dir $1 that are not the terminal client's
  local f
  for f in "$1"/* "$1"/.[!.]*; do
    [ -e "$f" ] || continue
    case "$CLIENT_FILES" in *" ${f##*/} "*) continue ;; esac
    echo "${f##*/}"
  done
}

has_server_config() {   # the server's own files, not the client's (an empty env is none)
  [ -s "$1/env" ] || [ -e "$1/secrets.json" ] || [ -e "$1/providers.json" ] \
    || [ -e "$1/backup.json" ]
}

has_state() {   # the loose probe backend/config.py's has_any_state makes
  local d
  [ -e "$1/data/jarvis.db" ] && return 0
  for d in memory projects agents; do
    [ -n "$(ls -A "$1/$d" 2>/dev/null | grep -v '^\.gitkeep$' || true)" ] && return 0
  done
  return 1
}

# Which moves are owed. The config dir only when this instance uses its default
# one, the state dir only when the state dir is the default one.
cfg_move_owed() {
  [ "$CFG_DIR" = "$HOME/.config/$UNIT" ] && has_server_config "$OLD_CFG_DIR" \
    && ! has_server_config "$CFG_DIR"
}
state_move_owed() {
  [ "$STATE_DIR" = "$DEFAULT_STATE_DIR" ] && [ ! -L "$OLD_STATE_DIR" ] \
    && has_state "$OLD_STATE_DIR" && ! has_state "$STATE_DIR"
}

# This instance's Gitea unit (backend/gitea_setup.py names it after the port),
# its port read from the env file wherever it is right now.
gitea_port() {
  local e="$CFG_DIR/env" p
  [ -f "$e" ] || e="$ENV_SRC"
  p="$(env_value GITEA_PORT "$e")"
  echo "${p:-3000}"
}

rename_pending() {
  local u
  for u in "${OLD_UNITS[@]}"; do [ -f "$(old_unit_file "$u")" ] && return 0; done
  [ -f "$SYSTEMD_USER_DIR/jav3-gitea-$(gitea_port).service" ] && return 0
  cfg_move_owed && return 0
  state_move_owed && return 0
  grep -qE '^(export[[:space:]]+)?JARVIS_' "$CFG_DIR/env" 2>/dev/null
}

# Move dir $1 to $2: whole when $2 does not exist, else entry by entry, skipping
# every name $2 already has (an empty env counts as absent). Says what stayed.
move_dir() {
  local src="$1" dst="$2" f left=()
  if [ ! -e "$dst" ]; then
    mkdir -p "$(dirname "$dst")"
    mv "$src" "$dst"
    ok "moved $src to $dst"
    return 0
  fi
  [ -s "$dst/env" ] || [ ! -f "$src/env" ] || rm -f "$dst/env"
  for f in "$src"/* "$src"/.[!.]*; do
    [ -e "$f" ] || continue
    if [ -e "$dst/${f##*/}" ]; then left+=("${f##*/}"); else mv "$f" "$dst/"; fi
  done
  if [ ${#left[@]} -eq 0 ]; then
    rmdir "$src" 2>/dev/null || true
    ok "moved $src into $dst"
  else
    warn "moved $src into $dst except ${left[*]} (already there; left in $src)"
  fi
}

# JARVIS_<NAME> lines in env file $1 become CNTRL_<NAME>, keeping $1.bak. A line
# whose CNTRL_ twin is already there is dropped (the app let the twin win).
rename_env_names() {
  local env="$1"
  grep -qE '^(export[[:space:]]+)?JARVIS_' "$env" 2>/dev/null || return 1
  cp -p "$env" "$env.bak"
  awk 'NR == FNR {
         if (match($0, /^(export[ \t]+)?CNTRL_[A-Za-z0-9_]+=/)) {
           k = substr($0, 1, RLENGTH - 1); sub(/^(export[ \t]+)?CNTRL_/, "", k); have[k] = 1
         }
         next
       }
       match($0, /^(export[ \t]+)?JARVIS_[A-Za-z0-9_]+=/) {
         k = substr($0, 1, RLENGTH - 1); sub(/^(export[ \t]+)?JARVIS_/, "", k)
         if (k in have) next
         sub(/JARVIS_/, "CNTRL_")
       }
       { print }' "$env" "$env" > "$env.new"
  chmod 600 "$env.new"
  mv "$env.new" "$env"
  return 0
}

rename_upgrade() {
  if ! rename_pending; then
    ok "no install from before the rename to move"
    return 0
  fi
  step "moving the install from before the rename to the CNTRL names"
  # 1. everything of the old install stops first: nothing may run while its
  #    dirs move
  local u f new rebuild=0 gitea_old gitea_new=""
  for u in "${OLD_UNITS[@]}"; do
    f="$(old_unit_file "$u")"
    [ -f "$f" ] || continue
    new="$SYSTEMD_USER_DIR/$UNIT${f#"$SYSTEMD_USER_DIR/$OLD_UNIT"}"
    systemctl --user disable --now "${f##*/}" >/dev/null 2>&1 || true
    rm -f "$f"
    [ ! -d "$f.d" ] || [ -e "$new.d" ] || mv "$f.d" "$new.d"
    case "$u" in image-rebuild.*) rebuild=1 ;; esac
    ok "stopped and removed ${f##*/} (now ${new##*/})"
  done
  gitea_old="$SYSTEMD_USER_DIR/jav3-gitea-$(gitea_port).service"
  if [ -f "$gitea_old" ]; then
    gitea_new="$SYSTEMD_USER_DIR/cntrl-gitea-$(gitea_port).service"
    systemctl --user disable --now "${gitea_old##*/}" >/dev/null 2>&1 || true
  fi

  # 2. the dirs. The state dir leaves a symlink behind: absolute paths inside it
  #    (Gitea's app.ini, a box disk's backing image, a worktree's gitdir) keep
  #    resolving, and nothing in the state itself is rewritten.
  local moved_state=0
  if cfg_move_owed; then
    move_dir "$OLD_CFG_DIR" "$CFG_DIR"
  elif [ -d "$OLD_CFG_DIR" ] && has_server_config "$OLD_CFG_DIR" && [ "$CFG_DIR" = "$HOME/.config/$UNIT" ]; then
    warn "$OLD_CFG_DIR and $CFG_DIR both hold a server config: $CFG_DIR is used, $OLD_CFG_DIR left as is"
  fi
  if state_move_owed; then
    move_dir "$OLD_STATE_DIR" "$STATE_DIR"
    if [ ! -e "$OLD_STATE_DIR" ]; then
      ln -s "$STATE_DIR" "$OLD_STATE_DIR"
      ok "$OLD_STATE_DIR now points at $STATE_DIR (old absolute paths keep working)"
    fi
    moved_state=1
  elif [ "$STATE_DIR" = "$DEFAULT_STATE_DIR" ] && [ ! -L "$OLD_STATE_DIR" ] && has_state "$OLD_STATE_DIR"; then
    warn "$OLD_STATE_DIR and $STATE_DIR both hold state: $STATE_DIR is used, $OLD_STATE_DIR left as is"
  fi

  # 3. the units under their new names: Gitea's (the same Gitea on the same data
  #    and app.ini; only its own paths follow the state dir) and a monthly image
  #    rebuild set up by hand (install_units leaves that one to the operator)
  if [ -n "$gitea_new" ]; then
    if [ ! -e "$gitea_new" ]; then
      if [ "$moved_state" = 1 ]; then
        sed -e 's/ for Jav3 / for CNTRL /' -e "s#$OLD_STATE_DIR/#$STATE_DIR/#g" "$gitea_old" > "$gitea_new"
      else
        sed -e 's/ for Jav3 / for CNTRL /' "$gitea_old" > "$gitea_new"
      fi
    fi
    rm -f "$gitea_old"
    ok "stopped and removed ${gitea_old##*/} (now ${gitea_new##*/})"
  fi
  if [ "$rebuild" = 1 ]; then
    sed -e "s#%h/cntrl#$REPO_DIR#g" scripts/cntrl-image-rebuild.service \
      > "$SYSTEMD_USER_DIR/$UNIT-image-rebuild.service"
    cp scripts/cntrl-image-rebuild.timer "$SYSTEMD_USER_DIR/$UNIT-image-rebuild.timer"
  fi
  systemctl --user daemon-reload >/dev/null 2>&1 || true
  if [ -n "$gitea_new" ]; then
    systemctl --user enable --now "${gitea_new##*/}" >/dev/null 2>&1 \
      && ok "${gitea_new##*/} enabled and started" \
      || warn "could not start ${gitea_new##*/}: systemctl --user start ${gitea_new##*/}"
  fi
  if [ "$rebuild" = 1 ]; then
    systemctl --user enable --now "$UNIT-image-rebuild.timer" >/dev/null 2>&1 \
      && ok "$UNIT-image-rebuild.timer installed and enabled" \
      || warn "could not enable $UNIT-image-rebuild.timer"
  fi

  # 4. the env file's names
  if [ -f "$CFG_DIR/env" ]; then
    rename_env_names "$CFG_DIR/env" && ok "JARVIS_ settings renamed to CNTRL_ in $CFG_DIR/env (was: env.bak)"
    # the old default mDNS name came from the old app title: keep answering to it
    if [ -z "$NAME_OPT" ] && ! grep -q '^CNTRL_INSTANCE_NAME=' "$CFG_DIR/env"; then
      echo "CNTRL_INSTANCE_NAME=jav3" >> "$CFG_DIR/env"
      ok "mDNS name stays jav3.local (CNTRL_INSTANCE_NAME in $CFG_DIR/env)"
    fi
  fi
}

# The checkout remembers a non-default instance, so the printed
# `.venv/bin/python -m backend.cli ...` commands (and a bare re-run of this
# script) land on it rather than on the default ~/.config/cntrl.
record_instance() {
  local was=""
  [ ! -f .cntrl-instance ] || was="$(sed -n 's/^CNTRL_CONFIG_DIR=//p' .cntrl-instance | tail -1)"
  [ -n "$was" ] || was="$DEFAULT_CFG_DIR"
  [ "$was" = "$CFG_DIR" ] || [ -f .jarvis-instance ] \
    || warn "this checkout now defaults to $UNIT ($CFG_DIR), was $was — bare backend.cli commands follow it"
  if [ "$CFG_DIR" != "$DEFAULT_CFG_DIR" ]; then
    printf 'CNTRL_INSTANCE=%s\nCNTRL_CONFIG_DIR=%s\n' "$NAME_OPT" "$CFG_DIR" > .cntrl-instance
    ok "this checkout is instance ${NAME_OPT:-custom} ($CFG_DIR), recorded in .cntrl-instance"
  else
    rm -f .cntrl-instance
  fi
  rm -f .jarvis-instance           # the same record, from before the rename
}

# The systemd --user units, from the templates in scripts/.
install_units() {
  mkdir -p "$SYSTEMD_USER_DIR"
  # The unit hardcodes %h/cntrl; if the checkout lives elsewhere, rewrite the
  # paths rather than silently installing a unit that points at nothing.
  # A non-default config dir reaches the app (and the backup) via the unit.
  local cfgenv=()
  [ "$CFG_DIR" = "$DEFAULT_CFG_DIR" ] || cfgenv=(-e '/^\[Service\]/a\'$'\n'"Environment=CNTRL_CONFIG_DIR=$CFG_DIR")
  sed -e "s#%h/cntrl#$REPO_DIR#g" -e "s#--port 8000#--port $PORT#" ${cfgenv[@]+"${cfgenv[@]}"} \
    scripts/cntrl.service > "$SYSTEMD_USER_DIR/$UNIT.service"
  sed -e "s#%h/cntrl#$REPO_DIR#g" ${cfgenv[@]+"${cfgenv[@]}"} scripts/cntrl-backup.service \
    > "$SYSTEMD_USER_DIR/$UNIT-backup.service"
  # The pages server (published static pages) is its own unit beside the app's.
  sed -e "s#%h/cntrl#$REPO_DIR#g" ${cfgenv[@]+"${cfgenv[@]}"} scripts/cntrl-pages.service \
    > "$SYSTEMD_USER_DIR/$UNIT-pages.service"
  cp scripts/cntrl-backup.timer "$SYSTEMD_USER_DIR/$UNIT-backup.timer" 2>/dev/null || true
  chmod +x scripts/backup.sh 2>/dev/null || true
  systemctl --user daemon-reload
  systemctl --user enable "$UNIT.service" >/dev/null
  systemctl --user enable --now "$UNIT-backup.timer" >/dev/null 2>&1 || true
  systemctl --user enable "$UNIT-pages.service" >/dev/null 2>&1 \
    || warn "could not enable $UNIT-pages.service; published pages stay off"
  ok "$UNIT.service and $UNIT-pages.service installed; they start at boot"
}

# --------------------------------------------------------------- user phase --
# CNTRL_<key>=<value> in this instance's env file, in place of an older line.
# Says nothing changed (1) when it is already there.
env_set() {
  local env="$CFG_DIR/env"
  if grep -qxF "CNTRL_$1=$2" "$env" 2>/dev/null; then return 1; fi
  ( umask 077
    { grep -vE "^(CNTRL|JARVIS)_$1=" "$env" 2>/dev/null || true; printf 'CNTRL_%s=%s\n' "$1" "$2"; } > "$env.new" )
  chmod 600 "$env.new"
  mv "$env.new" "$env"
}

# A port that is not the default, or not what the env file says (--from brings
# the other machine's), has to be where the app reads it.
record_port() {   # record_port <key> <port> <default>
  local now; now="$(env_value "$1" "$CFG_DIR/env")"
  [ "${now:-$3}" != "$2" ] || return 0
  if env_set "$1" "$2"; then ok "port $2 recorded in $CFG_DIR/env (CNTRL_$1)"; fi
}

# The library versions the tests ran with, as ready-made builds only: a library's
# new release cannot break an install, and nothing is compiled here.
PINNED=(--disable-pip-version-check --only-binary :all: -c tests/constraints.txt)

# The venv is rebuilt, not reused, when a run that failed left it half-made (python,
# no pip), when the pinned libraries have no builds for its Python (the system's
# moved on), or when it was made before --private-python.
venv_fits() {
  python_fits .venv/bin/python && .venv/bin/python -m pip --version >/dev/null 2>&1 || return 1
  [ "$PYTHON_FROM" != private ] || grep -F "$PRIVATE/python" .venv/pyvenv.cfg >/dev/null 2>&1
}

user_phase() {
  [ "$(id -u)" -ne 0 ] || die "run the main phase as the service user, not root"
  cd "$REPO_DIR"

  step "python venv"
  if [ -d .venv ] && ! venv_fits; then "$PYTHON" -m venv --clear .venv; fi
  [ -d .venv ] || "$PYTHON" -m venv .venv
  .venv/bin/pip install -q -r requirements.txt "${PINNED[@]}" \
    || die "the Python libraries could not be installed (why is above). Nothing else was changed: run this again."
  ok "dependencies installed, in the versions the tests ran with"

  if [ "$BUILD_FRONTEND" = 1 ]; then
    step "frontend build"
    local path="$PATH"
    if [ "$NODE_FROM" = private ]; then
      private_node || die "there is no Node to build the web app with (why is above). Run this again, install
       Node 18 or newer yourself, or leave the web app out with --no-build."
      path="$PRIVATE/node/bin:$PATH"           # for the two lines below, and nobody else
    fi
    # a lockfile means reproducible, integrity-checked installs: npm ci
    # installs exactly what it pins (and fails on drift) instead of
    # resolving fresh versions on every install
    if [ -f frontend/package-lock.json ]; then
      ( cd frontend && export PATH="$path" && npm ci --no-fund --no-audit --silent && npm run build )
    else
      ( cd frontend && export PATH="$path" && npm install --no-fund --no-audit --silent && npm run build )
    fi
    ok "frontend built to frontend/dist"
  fi

  step "config"
  rename_upgrade
  mkdir -p "$CFG_DIR"
  touch "$CFG_DIR/env"
  chmod 600 "$CFG_DIR/env"
  record_instance
  # A non-default state dir must reach the service too, not just this script.
  if [ "$STATE_DIR" != "$DEFAULT_STATE_DIR" ] && env_set STATE_DIR "$STATE_DIR"; then
    ok "state dir $STATE_DIR recorded in $CFG_DIR/env"
  fi
  # A named instance advertises its own mDNS name, not a second "cntrl.local".
  if [ -n "$NAME_OPT" ] && ! grep -q '^CNTRL_INSTANCE_NAME=' "$CFG_DIR/env"; then
    echo "CNTRL_INSTANCE_NAME=cntrl-$NAME_OPT" >> "$CFG_DIR/env"
    ok "mDNS name cntrl-$NAME_OPT.local recorded in $CFG_DIR/env"
  fi
  record_port LAN_PORT "$PORT" 8000
  if [ "$NEW_NAMED" = 1 ]; then named_ports; else record_port PAGES_PORT "$PAGES_PORT" 8090; fi
  if grep -q 'CNTRL_DEEPSEEK_API_KEY' "$CFG_DIR/env" 2>/dev/null; then
    ok "API key present in $CFG_DIR/env"
  fi

  step "systemd user units"
  install_units

  # Docker before first-run setup: setup offers the runtimes that are there.
  docker_step
  if [ "$BUILD_IMAGE" = 1 ] && [ "$RUNTIME" != docker ]; then
    step "guest golden image"
    local vmd; vmd="$(vm_dir)"
    if ls "$vmd"/base-v*.qcow2 >/dev/null 2>&1; then
      ok "already built ($vmd)"
    elif [ ! -r "$SYS/dev/kvm" ]; then
      warn "no usable /dev/kvm — skipping the image build"
      warn "run the root phase (and enable virtualization in BIOS if needed), then:"
      warn "  VM_DIR=$vmd bash vm/build_base.sh"
    else
      echo "  building (downloads a Debian cloud image and boots it once; ~10 min)"
      if VM_DIR="$vmd" bash vm/build_base.sh; then ok "golden image built"
      else warn "the VM image was not built (why is above): the rest goes on without it"; fi
    fi
  fi

  first_run_setup
  gitea_step
  dev_agent_step
  install_client
}

# --dev: the dev-agent project (CNTRL's own code), its instructions and the
# cntrl-try-everything skill; with Gitea, its repo; with boxes, a box of its
# own (docs/DEV-INSTALL.md). Idempotent, local only, after the steps it uses.
dev_agent_step() {
  [ "$DEV" = 1 ] || return 0
  step "dev-agent project (--dev)"
  .venv/bin/python -m backend.cli dev-agent-setup \
    || warn "dev-agent setup did not finish — fix the line above, then re-run: $REPO_DIR/.venv/bin/python -m backend.cli dev-agent-setup"
  echo "  next: add a model key (Settings > Models), open the dev-agent project and ask it to"
  echo "        run the cntrl-try-everything skill (docs/DEV-INSTALL.md)"
}

# A new named instance (--name <n>) beside the default one: the default keeps
# published pages on 8090 and Gitea on 3000. On the same ports the second pages
# server would fail to start, and its Gitea step would overwrite the first one's
# unit (named after the port). So it takes the first free ports from 8091 and
# 3001, recorded once in its env file; a re-run keeps them. A named instance that
# already existed keeps what it had.
named_ports() {
  [ "$NEW_NAMED" = 1 ] || return 0
  local pair key p
  for pair in PAGES_PORT:8091 GITEA_PORT:3001; do
    key="${pair%%:*}" p="${pair#*:}"
    grep -q "^CNTRL_$key=" "$CFG_DIR/env" && continue
    while port_taken "$p" || { [ "$key" = PAGES_PORT ] && [ "$p" = "$PORT" ]; }; do
      p=$((p + 1))
    done
    echo "CNTRL_$key=$p" >> "$CFG_DIR/env"
    ok "named instance: CNTRL_$key=$p recorded in $CFG_DIR/env"
  done
}

# Docker boxes (docs/docker-runtime.md): where agents run on a machine without
# KVM, and a lighter extra beside it. When Docker works for this user the box
# image is built and the runtime switched on. Docker itself is installed only by
# the root phase, and only when told to (--install-docker).
docker_step() {
  local setup="$REPO_DIR/.venv/bin/python -m backend.cli docker-setup"
  if [ "$DO_DOCKER" != 1 ]; then ok "Docker skipped (--no-docker)"; return 0; fi
  if ! have docker; then
    [ "$RUNTIME" != docker ] || warn "Docker is not installed: agents have nowhere to run yet"
    return 0
  fi
  if [ "$RUNTIME" = docker ]; then step "Docker (agents run in it on this machine)"
  else step "Docker boxes (an extra, lighter than VMs)"; fi
  if ! docker_works; then
    if [ "$RUNTIME" = docker ]; then warn "$TARGET_USER cannot use Docker yet: $DOCKER_ERR"
    else ok "skipped: $TARGET_USER cannot use Docker ($DOCKER_ERR). Later: $setup"; fi
    return 0
  fi
  if .venv/bin/python -m backend.cli docker-setup --yes; then DOCKER_READY=1
  else warn "Docker is not set up for agents — fix the line above, then re-run: $setup"; fi
}
DOCKER_READY=0

# Gitea: the host git server agents file pull requests to (docs/gitea.md).
# Opt-in (--gitea); one that is there already is kept up to date by every run,
# as is the dev install's, whose agent files its issues there. The pinned static
# binary is downloaded and its sha256 checked by backend/gitea_setup.py — NEVER
# a package manager (the pacman partial upgrade that broke node). Idempotent: a
# re-run keeps the config, the accounts and still-valid tokens. It picks a free
# port itself.
gitea_there() {
  case "$(env_value GITEA_ENABLED "$CFG_DIR/env")" in [tT]rue|1|yes|on) return 0 ;; esac
  return 1
}
gitea_step() {
  local want="$DO_GITEA"
  if [ "$want" = auto ]; then
    want=0
    if [ "$DEV" = 1 ] || [ "$GITEA_DRY" = 1 ] || gitea_there; then want=1; fi
  fi
  [ "$want" = 1 ] || return 0
  step "Gitea (a local git server for agent pull requests)"
  local args=()
  [ "$GITEA_DRY" = 1 ] && args+=(--dry-run)
  if [ "$ASSUME_YES" = 1 ] || [ ! -t 0 ] || [ ! -t 1 ]; then args+=(--yes); fi
  if ! have systemctl; then
    warn "no systemctl — skipping Gitea (needs a systemd --user service)"
    return 0
  fi
  .venv/bin/python -m backend.cli gitea-setup ${args[@]+"${args[@]}"} \
    || warn "Gitea is not running — fix the line above, then re-run: $REPO_DIR/.venv/bin/python -m backend.cli gitea-setup"
}

# The terminal client for this user, run from this checkout with the server's
# own venv: an upgrade of the checkout is an upgrade of the client. server.json
# tells `cntrl server ...` which install it is about.
CLIENT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/cntrl"      # as the client finds it
install_client() {
  step "the cntrl client"
  local bin="${CNTRL_BIN:-$HOME/.local/bin}" json="$CLIENT_DIR/server.json" specs name other
  specs="$(sed -n "s/^TUI_SPECS='\(.*\)'.*/\1/p" clients/cntrl/install.sh)"
  # word-split on purpose: it may hold several specs
  # shellcheck disable=SC2086
  if ! .venv/bin/pip install -q $specs "${PINNED[@]}"; then
    warn "could not install ${specs:-the libraries} for the terminal client — run this again to retry"
    return 0
  fi
  mkdir -p "$bin" "$CLIENT_DIR"
  for name in cntrl jav3; do
    [ "$name" = cntrl ] || [ -e "$bin/$name" ] || continue     # the old name only where it is in use
    if [ -e "$bin/$name" ] && ! grep -qE 'cntrl-cli|share/jav3|clients/cntrl/cntrl' "$bin/$name" 2>/dev/null; then
      warn "$bin/$name is another program: left alone. The client is $REPO_DIR/.venv/bin/python $REPO_DIR/clients/cntrl/cntrl"
      continue
    fi
    # moved into place, never written through: the name may be a link into a checkout
    printf '#!/bin/sh\nexec "%s" "%s" "$@"\n' "$REPO_DIR/.venv/bin/python" "$REPO_DIR/clients/cntrl/cntrl" > "$bin/$name.new"
    chmod 755 "$bin/$name.new"
    mv -f "$bin/$name.new" "$bin/$name"
  done
  # one file per user: a second instance (--name) does not take it from the first
  other="$(sed -n 's/.*"checkout": *"\([^"]*\)".*/\1/p' "$json" 2>/dev/null || true)"
  if [ -n "$NAME_OPT" ] && [ -n "$other" ] && [ "$other" != "$REPO_DIR" ] && [ -d "$other" ]; then
    ok "cntrl server ... stays with the install in $other"
  else
    printf '{"checkout": %s, "unit": %s, "config_dir": %s}\n' \
      "$(jstr "$REPO_DIR")" "$(jstr "$UNIT")" "$(jstr "$CFG_DIR")" > "$json"
  fi
  ok "cntrl installed in $bin (it runs from this checkout)"
}

# The line that puts ~/.local/bin on this user's PATH, or nothing when it is.
path_help() {
  local bin="${CNTRL_BIN:-$HOME/.local/bin}"
  case ":$PATH:" in *":$bin:"*) return 0 ;; esac
  case "${SHELL##*/}" in
    fish) echo "fish_add_path $bin" ;;
    zsh)  echo "echo 'export PATH=\"$bin:\$PATH\"' >> ~/.zshrc && exec zsh" ;;
    *)    echo "echo 'export PATH=\"$bin:\$PATH\"' >> ~/.bashrc && exec bash" ;;
  esac
}

# The first login + model provider. Interactive on a terminal; otherwise (or
# with --yes) the same steps wait in the browser at /setup, which the GUI
# opens on by itself until a login exists.
first_run_setup() {
  step "first-run setup"
  local st rc=0
  st="$(.venv/bin/python -m backend.cli setup --status 2>/dev/null)" || rc=$?
  if [ "$rc" -eq 1 ]; then
    ok "a login already exists"
    return 0
  elif [ "$rc" -ne 0 ]; then
    warn "could not read the setup state — run: $REPO_DIR/.venv/bin/python -m backend.cli setup"
    return 0
  fi
  if [ "$ASSUME_YES" = 1 ] || [ ! -t 0 ] || [ ! -t 1 ]; then
    ok "no login yet: the link at the end of this creates it, in a browser"
    return 0
  fi
  if .venv/bin/python -m backend.cli setup; then JUST_SET_UP=1
  else warn "setup did not finish: the link at the end of this does the same in a browser"; fi
}
JUST_SET_UP=0

# Whoever has just typed a new login here is not asked for it again: the client
# on this machine is signed in, and the address at the end signs a browser in,
# once (backend/locallink.py). Never on a later run or without a terminal: a
# sign-in link does not belong in a log, and a client that is signed in stays so.
one_time() {   # one_time <url|line> <link options...>
  local field="$1"
  shift
  .venv/bin/python -m backend.cli link "$@" --json 2>/dev/null \
    | sed -n 's/.*"'"$field"'": *"\([^"]*\)".*/\1/p' || true
}
sign_in_client() {
  [ "$JUST_SET_UP" = 1 ] && [ ! -e "$CLIENT_DIR/credentials.json" ] || return 0
  local line; line="$(one_time line --address "127.0.0.1:$PORT")"
  if [ -n "$line" ] && printf '%s\n' "$line" | .venv/bin/python clients/cntrl/cntrl login >/dev/null 2>&1; then
    ok "cntrl is signed in on this machine"
  fi
}

# Where to open the web app: with the one-time setup token while there is no
# login. The .local name needs mDNS on the machine you browse from, a LAN IP
# does not, so an IP comes first.
web_address() {
  local st; st="$(.venv/bin/python -m backend.cli setup --status 2>/dev/null || true)"
  st="$(printf '%s\n' "$st" | awk '/^http/ { if (!any) any = $0
                                             if (!ip && $0 ~ /^https?:\/\/[0-9]/) ip = $0 }
                                   END { print (ip ? ip : any) }')"
  echo "${st:-http://localhost:$PORT/}"
}

# ------------------------------------------------------------------ verify ---
# systemd says yes to a start as soon as the process exists, and a unit that
# dies on a taken port a second later is started again and again. So a unit is
# only called fine once it answers, and is still the same start after that.
restarts_of() { systemctl --user show "$1" -p NRestarts --value 2>/dev/null || true; }
stayed_up() {
  local before; before="$(restarts_of "$1")"
  sleep 2
  systemctl --user is-active --quiet "$1" 2>/dev/null && [ "$(restarts_of "$1")" = "$before" ]
}
pages_answer() {   # with the header only the pages server sends
  curl -s -m 3 -D - -o /dev/null "http://127.0.0.1:$PAGES_PORT/p/install-probe/" 2>/dev/null \
    | grep -i '^content-security-policy:.*sandbox' >/dev/null
}
why_down() { journalctl --user -u "$1" -n "${2:-5}" --no-pager -o cat 2>/dev/null | sed 's/^/        | /' || true; }

verify() {
  step "start"
  systemctl --user restart "$UNIT" || { warn "could not start $UNIT.service"; why_down "$UNIT"; return 1; }
  # restart (not start) so a re-run picks up new code, like the app above
  systemctl --user reset-failed "$UNIT-pages.service" >/dev/null 2>&1 || true
  systemctl --user restart "$UNIT-pages.service" >/dev/null 2>&1 || true
  local i up=0 first now
  first="$(restarts_of "$UNIT")"
  for i in $(seq 1 60); do
    if curl -sf -m 3 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then up=1; break; fi
    now="$(restarts_of "$UNIT")"
    [ "${now:-0}" -lt $((${first:-0} + 3)) ] || break       # it dies as often as it starts
    sleep 1
  done
  if [ "$up" = 1 ] && stayed_up "$UNIT"; then
    ok "$UNIT.service answers on port $PORT"
  else
    warn "$UNIT.service does not stay up — all of its log: journalctl --user -u $UNIT -n 50"
    why_down "$UNIT" 10
    return 1
  fi
  PAGES_PORT="$(env_value PAGES_PORT "$CFG_DIR/env")"; PAGES_PORT="${PAGES_PORT:-8090}"
  for i in $(seq 1 15); do
    if pages_answer; then ok "$UNIT-pages.service answers on port $PAGES_PORT (published pages)"; return 0; fi
    sleep 1
  done
  warn "published pages are off: $UNIT-pages.service does not answer on port $PAGES_PORT"
  why_down "$UNIT-pages"
}

# Can agents run? One line saying why not, or nothing when they can. The service
# runs under the user's systemd manager, which may have started before the user
# joined a group: what this shell can open says nothing about it, so ask there.
service_can() {
  have systemd-run || return 0
  systemd-run --user --wait --quiet --collect true >/dev/null 2>&1 || return 0     # nobody to ask
  systemd-run --user --wait --quiet --collect "$@" >/dev/null 2>&1
}
agents_todo() {
  if [ "$RUNTIME" = none ]; then
    echo "turn on virtualization in the BIOS or install Docker (see above), then run this again"
  elif [ "$RUNTIME" = docker ]; then
    if ! docker_works && in_group docker && manager_has_group docker; then
      echo "log out and in again (this login is older than the docker group), then run this again"
    elif ! docker_works; then echo "the root step is still owed: $(root_command)"
    elif [ "$DOCKER_READY" != 1 ]; then echo "Docker is not set up for agents, see above; then run this again"
    elif ! service_can docker info --format '{{.ServerVersion}}'; then return 3
    fi
  elif [ ! -e "$SYS/dev/kvm" ] && [ "$DOCKER_READY" = 1 ]; then
    # the CPU says it could, the module does not load: Docker carries the agents
    service_can docker info --format '{{.ServerVersion}}' || return 3
  elif [ ! -r "$SYS/dev/kvm" ] || [ ! -w "$SYS/dev/kvm" ] || [ ! -e "$SYS/dev/vhost-vsock" ]; then
    echo "the root part is still owed: $(root_command)"
  elif ! service_can test -r /dev/kvm -a -w /dev/kvm; then return 3
  elif ! ls "$(vm_dir)"/base-v*.qcow2 >/dev/null 2>&1; then
    echo "the VM image is not built: VM_DIR=$(vm_dir) bash $REPO_DIR/vm/build_base.sh"
  fi
}

# What an owner would otherwise find out later: programs of this install's own,
# and backups that are not being made.
good_to_know() {
  local notes=()
  if [ "$PYTHON_FROM" = private ]; then
    notes+=("CNTRL runs on its own copy of Python, in $PRIVATE/python. The system's is not used.")
  fi
  if [ "$NODE_FROM" = private ]; then
    notes+=("The web app was built with a private copy of Node, in $PRIVATE/node (on nobody's PATH; needed for upgrades only).")
  fi
  case "$BACKUPS" in
    off)    notes+=("Backups are off. Settings > Backup turns them on.") ;;
    broken) notes+=("Backups are set up but NOT running: rclone is not installed. Settings > Backup says how to get it.") ;;
  esac
  [ ${#notes[@]} -gt 0 ] || return 0
  step "good to know"
  printf '  - %s\n' "${notes[@]}"
}

# The last thing on the screen: at most five lines.
finish() {   # finish <1 when the server is up>
  local todo rc=0 help once="" address; address="$(web_address)"
  todo="$(agents_todo)" || rc=$?
  # 3: this shell can use the runtime, the service cannot (its groups are older)
  [ "$rc" != 3 ] || todo="the service needs one root step (no restart): $(root_command)"
  help="$(path_help)"
  if [ "$1" = 1 ]; then
    [ "$JUST_SET_UP" = 0 ] || once="$(one_time url --browser --address "$address")"
    printf '\n%sCNTRL %s is running:%s  %s\n' "$BOLD" "$VERSION" "$OFF" \
      "${once:-$address}${once:+  (signs you in, once; later: $address)}"
  else
    printf '\n%sCNTRL %s is installed but its server is not up%s (why is above)\n' "$RED" "$VERSION" "$OFF"
  fi
  [ -z "$help" ] || printf '  first, for this shell:  %s\n' "$help"
  printf '  in a terminal:          cntrl\n'
  printf '  check this install:     cntrl server doctor\n'
  [ -z "$todo" ] || printf '  %sagents cannot run yet:%s  %s\n' "$YELLOW" "$OFF" "$todo"
}

# ------------------------------------------------------------------- json ---
jstr() {
  local v="$1"
  v="${v//\\/\\\\}"; v="${v//\"/\\\"}"
  v="${v//$'\n'/\\n}"; v="${v//$'\t'/\\t}"; v="${v//$'\r'/}"; v="${v//$'\033'/}"
  printf '"%s"' "$v"
}
jarr() {   # jarr a b c -> ["a","b","c"]
  local first=1 x
  printf '['
  for x in "$@"; do
    [ $first = 1 ] || printf ','
    first=0; jstr "$x"
  done
  printf ']'
}
jbool() { if "$@" >/dev/null 2>&1; then printf true; else printf false; fi; }
emit_json() {
  local ready=false i fixes
  if [ ${#MISSING_ROOT[@]} -eq 0 ] && [ ${#MISSING_USER[@]} -eq 0 ] && [ ${#BLOCKED[@]} -eq 0 ] \
     && [ ${#CONFLICT[@]} -eq 0 ]; then ready=true; fi
  {
    printf '{"ready":%s,"arch":%s,"distro":%s,"pkg":%s,"user":%s,' "$ready" \
      "$(jstr "$ARCH")" "$(jstr "$DISTRO")" "$(jstr "$PKG")" "$(jstr "$TARGET_USER")"
    printf '"version":%s,' "$(jstr "$VERSION")"
    printf '"repo_dir":%s,"unit":%s,"port":%s,"config_dir":%s,"state_dir":%s,"dev":%s,' \
      "$(jstr "$REPO_DIR")" "$(jstr "$UNIT")" "$PORT" "$(jstr "$CFG_DIR")" "$(jstr "$STATE_DIR")" \
      "$([ "$DEV" = 1 ] && echo true || echo false)"
    printf '"pages_port":%s,"runtime":%s,"kvm":%s,"vsock":%s,"docker":%s,' \
      "$PAGES_PORT" "$(jstr "$RUNTIME")" \
      "$(jbool test -r "$SYS/dev/kvm" -a -w "$SYS/dev/kvm")" "$(jbool test -e "$SYS/dev/vhost-vsock")" \
      "$(jbool docker_works)"
    printf '"blocked":%s,"missing_root":%s,"missing_user":%s,"conflict":%s,' \
      "$(jarr ${BLOCKED[@]+"${BLOCKED[@]}"})" "$(jarr ${MISSING_ROOT[@]+"${MISSING_ROOT[@]}"})" \
      "$(jarr ${MISSING_USER[@]+"${MISSING_USER[@]}"})" "$(jarr ${CONFLICT[@]+"${CONFLICT[@]}"})"
    printf '"python":%s,"node":%s,' "$(jstr "$PYTHON_FROM")" "$(jstr "$NODE_FROM")"
    # shellcheck disable=SC2046  # one package name per word
    printf '"missing_packages":%s,' "$(jarr $(missing_pkgs 2>/dev/null))"
    if [ ${#MISSING_ROOT[@]} -gt 0 ]; then
      printf '"root_command":%s,' "$(jstr "$(root_command)")"
    else
      printf '"root_command":null,'
    fi
    printf '"problems":['
    for i in "${!PROBLEMS[@]}"; do
      [ "$i" = 0 ] || printf ','
      fixes="${PROBLEM_FIX[$i]%$'\n'}"
      printf '{"message":%s,"fix":' "$(jstr "${PROBLEMS[$i]}")"
      if [ -n "$fixes" ]; then (IFS=$'\n'; jarr $fixes); else printf '[]'; fi
      printf '}'
    done
    printf '],"warnings":%s}\n' "$(jarr ${WARNINGS[@]+"${WARNINGS[@]}"})"
  } >&3
}

# -------------------------------------------------------------------- main ---

# Remote preflight: ship THIS script down the pipe and run its --check there.
# Nothing is installed and nothing is copied — it answers "could this machine
# host CNTRL, and what exactly is it missing" in one command, which is the
# question you want answered the moment you walk away from a BIOS screen.
if [ -n "$TARGET_HOST" ]; then
  [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ] \
    || die "--target needs to read this script from disk"
  printf '%s== remote preflight: %s%s\n' "$BOLD" "$TARGET_HOST" "$OFF"
  # the exit code is the verdict, so it must not end this script (set -e) before
  # the verdict is said
  rc=0
  remote="bash -s -- --check$([ "$JSON_OUT" = 1 ] && echo ' --json' || true)$(kept_flags)"
  if [ "$JSON_OUT" = 1 ]; then
    ssh -o ConnectTimeout=10 "$TARGET_HOST" "$remote" < "${BASH_SOURCE[0]}" >&3 || rc=$?
  else
    ssh -o ConnectTimeout=10 "$TARGET_HOST" "$remote" < "${BASH_SOURCE[0]}" || rc=$?
  fi
  case "$rc" in
    0)   printf '\n%s%s is ready to host CNTRL.%s\n' "$GREEN" "$TARGET_HOST" "$OFF" ;;
    255) printf '\n%scould not reach %s over ssh: nothing was checked.%s\n' "$RED" "$TARGET_HOST" "$OFF" ;;
    *)   printf '\n%s%s is not ready — see the fix lines above.%s\n' "$YELLOW" "$TARGET_HOST" "$OFF" ;;
  esac
  exit "$rc"
fi

if [ "$DO_ROOT" = 1 ]; then
  root_phase
  exit 0
fi

# Only the rename: no preflight, no build. The service is down from the moment
# the old units stop until the new ones start, a few seconds.
if [ "$RENAME_ONLY" = 1 ]; then
  [ "$(id -u)" -ne 0 ] || die "run --rename-only as the service user, not root"
  [ -n "$REPO_DIR" ] || die "--rename-only needs a checkout"
  cd "$REPO_DIR"
  rename_pending || { ok "no install from before the rename to move — nothing to do"; exit 0; }
  rename_upgrade
  record_instance
  step "systemd user units"
  install_units
  systemctl --user restart "$UNIT" || warn "could not start $UNIT.service"
  systemctl --user restart "$UNIT-pages.service" >/dev/null 2>&1 || true
  if stayed_up "$UNIT"; then ok "started $UNIT.service — check: systemctl --user status $UNIT"
  else warn "$UNIT.service does not stay up — journalctl --user -u $UNIT -n 50"; fi
  exit 0
fi

preflight

if [ ${#BLOCKED[@]} -gt 0 ]; then
  printf '\n%s%sBLOCKED — a person has to do this:%s\n' "$BOLD" "$RED" "$OFF"
  printf '  %s\n' "${BLOCKED[@]}"
fi

if [ ${#MISSING_ROOT[@]} -gt 0 ]; then
  # What the root phase will do here, in the order it does it, and the command.
  # (With no checkout, as over --target, the command names a placeholder.)
  NEED_PKGS="$(missing_pkgs | tr '\n' ' ')"; NEED_PKGS="${NEED_PKGS% }"
  has_reason() { case " ${MISSING_ROOT[*]} " in *" $1 "*) return 0 ;; esac; return 1; }
  printf '\n%sOne step needs root:%s\n' "$BOLD" "$OFF"
  [ -z "$NEED_PKGS" ] || printf '  - installs only the missing packages: %s\n' "$NEED_PKGS"
  if has_reason kvm-module || has_reason vhost-vsock; then
    printf '  - loads kvm + vhost_vsock (kept for the next boot only once they load)\n'
  fi
  if [ "$RUNTIME" != docker ] && ! in_group kvm; then printf '  - adds %s to the kvm group\n' "$TARGET_USER"; fi
  if has_reason docker; then
    printf '  - starts Docker, now and at every boot (--install-docker, which also installs it):\n'
    printf '    without KVM, agents have nowhere else to run\n'
  fi
  if has_reason docker-daemon; then printf '  - starts Docker, now and at every boot\n'; fi
  if has_reason docker-login; then printf '  - lets %s use Docker without a new login\n' "$TARGET_USER"; fi
  if has_reason docker-group; then
    printf '  - adds %s to the docker group (--docker-group). %sWhoever is in that group can\n' "$TARGET_USER" "$BOLD"
    printf '    become root on this machine without a password.%s Agents run in Docker here, so\n' "$OFF"
    printf '    they need it; leave the flag out if you do not want that.\n'
  fi
  if has_reason linger; then printf '  - keeps your services running after logout (systemd linger)\n'; fi
  printf '  It ends with a list of what it changed and how to undo each.\n\n'
  printf '    %s\n' "$(root_command)"
  if [ "$DO_CHECK" = 1 ]; then
    printf '\n  The same by hand:\n\n'
    for set in ${PKG_SETS[@]+"${PKG_SETS[@]}"}; do
      need="$(set_needs "${set##*|}")"
      # shellcheck disable=SC2086  # one word per package
      [ -z "$need" ] || printf '    %s%s\n' "$(pkg_command $need)" \
        "$([ "$PKG" != pacman ] || echo '    # only if it would not upgrade anything installed')"
    done
    if [ "$RUNTIME" != docker ]; then
      if cpu_flag vmx; then printf '    sudo modprobe kvm_intel && echo kvm_intel | sudo tee /etc/modules-load.d/kvm.conf\n'
      elif cpu_flag svm; then printf '    sudo modprobe kvm_amd   && echo kvm_amd   | sudo tee /etc/modules-load.d/kvm.conf\n'
      else printf '    # (enable virtualization in BIOS first — see BLOCKED above)\n'; fi
      printf '    sudo modprobe vhost_vsock && echo vhost_vsock | sudo tee /etc/modules-load.d/vhost_vsock.conf\n'
      printf '    sudo usermod -aG kvm %s\n' "$TARGET_USER"
    fi
    if has_reason docker; then printf '    sudo systemctl enable --now docker.service\n'; fi
    if has_reason docker-group; then printf '    sudo usermod -aG docker %s\n' "$TARGET_USER"; fi
    if has_reason linger; then printf '    sudo loginctl enable-linger %s\n' "$TARGET_USER"; fi
  fi
fi

if [ "$DO_CHECK" = 1 ]; then
  [ "$JSON_OUT" = 1 ] && emit_json
  if [ ${#MISSING_ROOT[@]} -eq 0 ] && [ ${#MISSING_USER[@]} -eq 0 ] && [ ${#BLOCKED[@]} -eq 0 ] \
     && [ ${#CONFLICT[@]} -eq 0 ]; then
    printf '\n%sready.%s\n' "$GREEN" "$OFF"; exit 0
  fi
  exit 1
fi

[ "$(id -u)" -ne 0 ] || die "run this as the user CNTRL should run as, not as root: it asks for sudo itself"
# Overwriting another install's unit or another app's config is never the
# right default, --yes or not.
[ ${#CONFLICT[@]} -eq 0 ] || die "this would overwrite another install (${CONFLICT[*]}) — see the fix lines above"
[ "$DISK_SHORT" = 0 ] || die "not enough disk space — see the fix line above. Nothing was downloaded."

# In a terminal the root part is one question, and then this goes on by itself:
# started again, because what it finds has changed.
interactive() { [ "$ASSUME_YES" != 1 ] && [ -t 0 ] && [ -t 1 ]; }
if [ ${#MISSING_ROOT[@]} -gt 0 ] && [ -z "${CNTRL_ROOT_DONE:-}" ] && interactive && have sudo; then
  printf '\n'
  read -r -p "Run it now? sudo asks for your password. [Y/n] " reply || reply=n
  case "$reply" in
    [nN]*) ;;
    *)
      bash -c "$(root_command) --nested" \
        || warn "the root step did not finish: what is still missing is listed next"
      export CNTRL_ROOT_DONE=1
      exec bash "$REPO_DIR/scripts/install.sh" ${KEPT[@]+"${KEPT[@]}"} ;;
  esac
fi

# A missing root phase is not fatal for the user phase — the venv and the
# frontend build fine without a runtime. But they need a python that can make a
# venv, and curl: on a fresh machine those are root packages too, so stop here
# (--yes or not) rather than fail deep inside pip.
if [ ${#MISSING_ROOT[@]} -gt 0 ]; then
  needs=()
  if [ "$PYTHON_FROM" = missing ]; then
    if interactive; then
      printf '\n%s has no Python that CNTRL can use. A private copy for CNTRL alone works too: a\n' "$(uname -n)"
      printf '32 MB download into %s, no root, nothing on the system changes.\n' "$PRIVATE"
      read -r -p "Use a private copy? [Y/n] " reply || reply=n
      # started again, because what the preflight finds has changed
      case "$reply" in [nN]*) ;; *) exec bash "$REPO_DIR/scripts/install.sh" ${KEPT[@]+"${KEPT[@]}"} --private-python ;; esac
    fi
    needs+=("a python that can make a venv")
  fi
  have curl || needs+=("curl")
  if [ ${#needs[@]} -gt 0 ]; then
    or=""
    [ "$PYTHON_FROM" != missing ] || or="
       Or, for Python, without root (a private copy, nothing on the system changes):
           $(private_python_command)"
    die "this cannot go on without ${needs[0]}${needs[1]:+ and ${needs[1]}}, which the root step installs.
       Run the sudo command above, then this again:
           bash $REPO_DIR/scripts/install.sh$(kept_flags)$or"
  fi
  if [ -z "${CNTRL_ROOT_DONE:-}" ] && [ "$ASSUME_YES" != 1 ]; then
    printf '\n'
    read -r -p "Go on without the root step? Agents may not be able to run until it is done. [y/N] " reply || reply=n
    case "$reply" in [yY]*) ;; *) echo "stopped. Next: $(root_command)"; exit 1 ;; esac
  fi
fi

if [ "$PYTHON_FROM" = private ]; then
  step "a private Python"
  private_python || die "there is no Python to run on (why is above). Nothing was installed: run this again."
  ok "Python $PY_VERSION in $PRIVATE/python"
fi

[ -n "$FROM_HOST" ] && pull_state "$FROM_HOST"

user_phase

# Start it even when agents cannot run yet: the web app, logins, settings and
# projects all work, and a server that is up says what is missing more usefully
# than one that is not.
up=1
verify || up=0
[ "$up" = 0 ] || sign_in_client
good_to_know
finish "$up"
[ "$up" = 1 ]
