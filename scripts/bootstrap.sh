#!/bin/sh
# Server bootstrap: fetch the code, then hand over to scripts/install.sh.
#
#   curl -fsSL <raw-url-of-this-file> | sh
#   curl -fsSL <raw-url-of-this-file> | sh -s -- --no-image --yes
#
# Any arguments are passed through to install.sh unchanged. Environment:
#   CNTRL_REPO   git URL to clone      (default: the GitHub origin below)
#   CNTRL_REF    branch or tag         (default: the repo's default branch; an
#                existing checkout stays on the branch it is on)
#   CNTRL_DIR    where to put it       (default: a checkout that is already
#                there, updated in place: the one you are in, ~/cntrl,
#                ~/projects/cntrl, or ~/jarvis from before the rename. Else a
#                new one at ~/cntrl)
# Each also answers to its old name (JARVIS_REPO, JARVIS_REF, JARVIS_DIR).
#
# --dev (docs/DEV-INSTALL.md) is for developers and testers: the `dev` branch
# instead of the default one (CNTRL_REF still wins), a checkout of its own at
# ~/cntrl-dev (CNTRL_DIR still wins) so a stable checkout is never switched, and
# an existing checkout there is moved onto that branch first.
# The flag goes on to install.sh, which adds the dev-agent project.
#
# Run it as the user the server will run as, not root: the checkout, the venv
# and the systemd --user unit all belong to that user. The few steps that need
# root stay in install.sh's --root-phase, which install.sh offers to run through
# sudo in a terminal and prints otherwise. If git itself is missing this script installs
# it (as root, or through sudo, which asks for a password on the terminal).
#
# Everything is inside main(), and the call is wrapped in `{ ...; }`: a
# download cut short anywhere — including part-way through that last line,
# where a bare `main` would still have run with its arguments dropped — is a
# syntax error that runs nothing (tests/sr5/bootstrap_truncation.sh).
set -eu

# Is $1 a checkout of this project, of any age? (.git is a file in a worktree)
is_checkout() { [ -e "$1/.git" ] && [ -f "$1/backend/main.py" ]; }

# The arguments as they have to be typed, without the ones that only look.
typed() {
  for a in "$@"; do
    case "$a" in
      --check|--json) ;;
      *[!A-Za-z0-9_./:@=~+-]*|"") printf " '%s'" "$(printf '%s' "$a" | sed "s/'/'\\\\''/g")" ;;
      *) printf ' %s' "$a" ;;
    esac
  done
}

main() {
  dev=0
  for a in "$@"; do [ "$a" != "--dev" ] || dev=1; done
  repo="${CNTRL_REPO:-${JARVIS_REPO:-https://github.com/Grindlewalt/cntrl.git}}"
  ref="${CNTRL_REF:-${JARVIS_REF:-}}"
  [ -n "$ref" ] || [ "$dev" = 0 ] || ref=dev
  dir="${CNTRL_DIR:-${JARVIS_DIR:-}}"
  if [ -z "$dir" ] && [ "$dev" = 1 ]; then
    dir="$HOME/cntrl-dev"
  elif [ -z "$dir" ]; then
    here="$(git rev-parse --show-toplevel 2>/dev/null || true)"
    for d in "$here" "$HOME/cntrl" "$HOME/projects/cntrl"; do
      if [ -n "$d" ] && is_checkout "$d"; then dir="$d"; break; fi
    done
    found="$dir"
    if [ -z "$dir" ]; then
      dir="$HOME/cntrl"
      [ -e "$dir" ] || [ ! -d "$HOME/jarvis/.git" ] || dir="$HOME/jarvis"
    fi
  fi

  say() { printf '== %s\n' "$*" >&2; }   # stderr: --check --json keeps stdout clean
  die() { printf 'error: %s\n' "$*" >&2; exit 1; }

  if [ "$(id -u)" -eq 0 ] && [ -z "${CNTRL_ALLOW_ROOT:-${JARVIS_ALLOW_ROOT:-}}" ]; then
    die "run this as the user the server should run as, not root.
       (install.sh prints the one sudo command it needs.)
       Set CNTRL_ALLOW_ROOT=1 to install for root anyway."
  fi

  command -v bash >/dev/null 2>&1 || die "install.sh needs bash; install it first"

  if ! command -v git >/dev/null 2>&1; then
    say "installing git"
    as_root=""
    if [ "$(id -u)" -ne 0 ]; then
      command -v sudo >/dev/null 2>&1 \
        || die "git is missing and there is no sudo — install git as root, then re-run"
      as_root="sudo"
    fi
    if   command -v apt-get >/dev/null 2>&1; then { $as_root apt-get update -q || true; } && $as_root apt-get install -y git
    elif command -v pacman  >/dev/null 2>&1; then $as_root pacman -S --needed --noconfirm git
    elif command -v dnf     >/dev/null 2>&1; then $as_root dnf install -y git
    else die "no apt-get, pacman or dnf here — install git yourself, then re-run"
    fi || die "git could not be installed (why is above); it is the one thing needed to fetch CNTRL.
       On Arch, a 404 above means that the mirrors have moved on from this machine's
       package database: a full system upgrade (sudo pacman -Syu) fixes that."
  fi

  if [ -e "$dir/.git" ]; then
    if [ -n "${found:-}" ]; then say "using the checkout already at $dir (CNTRL_DIR=<dir> picks another)"; fi
    on="$(git -C "$dir" symbolic-ref --short -q HEAD || true)"
    if [ -n "$ref" ] && [ "$on" != "$ref" ]; then
      say "switching $dir from ${on:-a fixed version} to $ref"
      git -C "$dir" fetch -q --tags origin "$ref" || die "could not fetch $ref from $(git -C "$dir" remote get-url origin 2>/dev/null || echo origin)"
      git -C "$dir" checkout -q "$ref" || die "could not switch $dir to $ref — it has local changes; sort them out, then re-run"
      on="$(git -C "$dir" symbolic-ref --short -q HEAD || true)"
    fi
    if [ -n "$on" ]; then
      say "updating $dir ($on)"
      git -C "$dir" pull --ff-only -q || die "could not fast-forward $dir — it has local changes or commits; sort them out, then re-run (or CNTRL_DIR=<dir> for a new checkout)"
    else
      say "$dir is at the fixed version $(git -C "$dir" describe --tags --always) — nothing to pull (CNTRL_REF=main follows the main branch)"
    fi
  elif [ -e "$dir" ] && [ -n "$(ls -A "$dir" 2>/dev/null)" ]; then
    die "$dir exists and is not a checkout — move it aside or set CNTRL_DIR"
  else
    say "cloning $repo into $dir"
    if [ -n "$ref" ]; then
      git clone -q --branch "$ref" "$repo" "$dir"
    else
      git clone -q "$repo" "$dir"
    fi
  fi

  say "handing over to $dir/scripts/install.sh"
  # stdin here is this script arriving through the pipe, so install.sh's
  # questions would read the pipe instead of the person. Give it the terminal;
  # with no terminal at all, answers come from --yes or not at all.
  answers=/dev/null
  if [ -r /dev/tty ] && (: </dev/tty) 2>/dev/null; then answers=/dev/tty; fi
  rc=0
  bash "$dir/scripts/install.sh" "$@" <"$answers" || rc=$?

  # the last line is always the next command
  look=0
  for a in "$@"; do
    case "$a" in --check) look=1 ;; --target|--help|-h) return "$rc" ;; esac
  done
  if [ "$rc" = 0 ] && [ "$look" = 0 ]; then
    say "next: cntrl"
  elif [ "$rc" = 0 ]; then
    say "next: bash $dir/scripts/install.sh$(typed "$@")"
  else
    say "next: do what is printed above, then: bash $dir/scripts/install.sh$(typed "$@")"
  fi
  return "$rc"
}

{ main "$@"; exit; }
