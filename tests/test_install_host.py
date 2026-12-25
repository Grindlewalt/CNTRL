"""scripts/install.sh from start to end on a made-up machine: Arch, Docker, no KVM,
other programs on the usual ports, and mirrors that have moved on. Every command the script runs is a stand-in on
a PATH that holds nothing else, /dev and /proc are a directory (CNTRL_TEST_ROOT),
and each call is logged, so the root phase and the whole install run for real
here without root, without a network and without touching this computer."""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BIOS_OFF = "kernel: SVM disabled (by BIOS) in MSR_VM_CR\n"


def _bash() -> str | None:
    # the script needs bash >= 4; macOS /bin/bash is 3.2
    for b in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", shutil.which("bash")):
        if b and os.path.exists(b):
            out = subprocess.run([b, "-c", "echo ${BASH_VERSINFO[0]}"],
                                 capture_output=True, text=True).stdout.strip()
            if out.isdigit() and int(out) >= 4:
                return b
    return None


BASH = _bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash >= 4")

REAL = ("awk basename cat chmod cp cut dirname env expr grep gzip head ln ls mkdir mktemp mv "
        "rm rmdir sed seq sh sha256sum sort tail tar tee touch tr true false").split()

# Stand-ins, by name. $T is the machine's directory, $T/state what it is like.
STUBS = {
    "sleep": "exit 0",
    "uname": 'case "$1" in -m) echo x86_64 ;; *) echo Linux ;; esac',
    "id": r'''
case "$*" in
  -u) echo "${FAKE_UID:-1000}" ;;
  -un) [ "${FAKE_UID:-1000}" = 0 ] && echo root || echo tester ;;
  "-u tester") echo 1000 ;;
  -nG*) cat "$T/state/groups" ;;
  tester) echo "uid=1000(tester)" ;;
  *) exit 1 ;;
esac''',
    "getent": r'''
case "$2" in docker) echo "docker:x:968:" ;; kvm) echo "kvm:x:78:" ;; *) exit 2 ;; esac''',
    "usermod": 'log usermod "$@"; printf " %s" "$2" >> "$T/state/groups"',
    "modinfo": 'echo "/lib/modules/x/$3.ko"',
    "modprobe": 'log modprobe "$@"; exit "$(cat "$T/state/modprobe-rc")"',
    "loginctl": r'''
case "$1" in
  show-user) cat "$T/state/linger" ;;
  *) log loginctl "$@"; echo yes > "$T/state/linger" ;;
esac''',
    "dmesg": "exit 1",
    "journalctl": 'case " $* " in *" -k "*) cat "$T/state/klog" ;; *) echo "[Errno 98] address already in use" ;; esac',
    "stat": "echo 660",
    # a user joined docker only after the shell and the service manager started: what
    # opens the socket is root, a login that has the group, or an ACL entry
    "docker": r'''
allowed() { [ "${FAKE_UID:-1000}" = 0 ] || [ -s "$T/state/acl" ] || grep -qw docker "$T/state/login-groups"; }
case "$1 $2" in
  "info "*) if [ -f "$T/state/docker-down" ] && ! grep -q "enable --now docker.service" "$T/calls"; then echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" >&2; exit 1; fi
            allowed || { echo "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock" >&2; exit 1; }
            case "$*" in *DockerRootDir*) echo /var/lib/docker ;; *) echo 29.1.0 ;; esac ;;
  "image inspect") exit 1 ;;
esac''',
    "ss": r'''
all="$*"; port="${all##*:}"
line="$(grep "^$port " "$T/state/ports")" || exit 0
echo "LISTEN 0 4096 0.0.0.0:$port 0.0.0.0:* users:((\"x\",pid=${line#* },fd=3))"''',
    "df": r'''
free="$(cat "$T/state/free-mb")"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/nvme0n1p2 1 1 %s 50%% /\n' "$((free * 1024))"''',
    "systemctl": r'''
if [ "$1" = show ]; then cat "$T/state/manager-pid"; exit 0; fi
[ "$1" = --user ] || { log systemctl "$@"; exit 0; }
shift
unit() { for u; do :; done; echo "${u%.service}"; }
case "$1" in
  is-active) [ -f "$T/state/up-$(unit "$@")" ] ;;
  is-failed) exit 1 ;;
  show) case "$*" in *NRestarts*) cat "$T/state/restarts" ;; *) echo "4242" ;; esac ;;
  restart) log systemctl --user "$@"; touch "$T/state/up-$(unit "$@")" ;;
  *) log systemctl --user "$@" ;;
esac''',
    "systemd-run": 'exit 0',
    "curl": r'''
case "$*" in
  */api/health*) [ ! -f "$T/state/server-broken" ] ;;
  */p/install-probe/*) [ -f "$T/state/pages-broken" ] || printf 'HTTP/1.1 404\r\nContent-Security-Policy: sandbox\r\n' ;;
  *) for url; do :; done                      # a download: what $T/www has, else no network
     echo "$url" >> "$T/state/net"
     while [ "$1" != -o ]; do shift; done
     cp "$T/www/${url##*/}" "$2" 2>/dev/null || exit 22 ;;
esac''',
    "git": "exit 0", "rsync": "exit 0",
    "pacman": r'''
have() { grep -qx "$1" "$T/state/packages"; }
case "$1" in
  -T) shift; for p; do have "$p" || echo "$p"; done ;;
  -Q) have "$2" ;;
  -Sp) shift 3; for p; do echo "$p"; done; cat "$T/state/would-upgrade" ;;
  -S) log pacman "$@"; shift 2
      for p; do
        if grep -qx "$p" "$T/state/gone"; then
          for mirror in one two; do
            echo "error: failed retrieving file '$p-9.9-1-x86_64.pkg.tar.zst' from $mirror.example : The requested URL returned error: 404"
          done
          echo "error: failed to commit transaction (failed to retrieve some files)"; exit 1
        fi
      done
      for p; do echo "$p" >> "$T/state/packages"
                [ ! -d "$T/repo/$p" ] || cp "$T/repo/$p"/* "$T/bin/"; done ;;
esac''',
    "sudo": 'log sudo "$@"; FAKE_UID=0 exec "$@"',
}
# What a package brings, once `pacman -S` has installed it.
BRINGS = {
    # its version is in state/python: is it one of the tested ones?
    "python": {"python3": r'''
case "$1 $2" in
  "-m venv") for d; do :; done
     mkdir -p "$d/bin"; cp "$T/venv-python" "$d/bin/python"; cp "$T/venv-pip" "$d/bin/pip"
     echo "home = ${0%/*}" > "$d/pyvenv.cfg" ;;
  "-c "*version_info*) case "$(cat "$T/state/python")" in 3.1[1-4]) ;; *) exit 3 ;; esac ;;
  "-V ") echo "Python $(cat "$T/state/python")" ;;
esac'''},
    "nodejs": {"node": 'cat "$T/state/node"'},
    "npm": {"npm": r'''
[ "$1" != -v ] || { echo 11.0.0; exit 0; }
case "$(command -v node)" in "$T"/bin/*) who=system ;; */.private/node/bin/node) who=private ;; esac
log npm "$@" "with the $who node"; mkdir -p dist node_modules; echo ok > dist/index.html'''},
    "rclone": {"rclone": "exit 0"},
    "docker": {},                  # filled in below
    "docker-buildx": {"docker-buildx": "exit 0"},
    "acl": {"setfacl": 'log setfacl "$@"; [ ! -f "$T/state/no-acl" ] && echo "user:tester:rw-" > "$T/state/acl"',
            "getfacl": 'cat "$T/state/acl" 2>/dev/null'},
}
BRINGS["docker"]["docker"] = STUBS["docker"]
NODE_TGZ = "node-v24.24.0-linux-x64.tar.gz"
PYTHON_TGZ = "cpython-3.13.18%2B20261215-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
VENV_PYTHON = r'''
case "$1 $2" in
  "clients/cntrl/cntrl login") log client login "$(cat)"; mkdir -p "$HOME/.config/cntrl"
     echo '{}' > "$HOME/.config/cntrl/credentials.json"; exit 0 ;;
  "-m backend.cli") ;;
  *) exit 0 ;;
esac
shift 2
case "$*" in
  "setup --status") if [ -f "$T/state/login" ]; then echo done; q=""; rc=1; else echo needed; q="setup?token=abc"; rc=0; fi
     p="$(sed -n 's/^CNTRL_LAN_PORT=//p' "$CNTRL_CONFIG_DIR/env")"
     echo "http://cntrl.local:${p:-8000}/$q"; echo "http://192.168.1.5:${p:-8000}/$q"; log cli "$@"; exit $rc ;;
  setup) log cli "$@"; touch "$T/state/login" ;;
  "link --browser --address "*) log cli "$@"; echo "{\"kind\": \"browser\", \"url\": \"${4%/}/api/link#once\", \"expires_in\": 600}" ;;
  "link --address "*) log cli "$@"; echo "{\"kind\": \"terminal\", \"line\": \"address=$3 code=xyz\"}" ;;
  "paths vm_dir") echo "$HOME/.local/share/cntrl/data/vm" ;;
  docker-setup*) log cli "$@"; [ ! -f "$T/state/docker-setup-broken" ] || exit 1 ;;
  *) log cli "$@" ;;
esac'''


class Machine:
    """The target server: Docker is there, KVM is off in the BIOS, no python or node."""

    def __init__(self, tmp: Path, *, cpuinfo="flags\t\t: fpu sse2 svm_lock npt\n", docker=True):
        self.t, self.home = tmp, tmp / "home"
        self.bin, self.state = tmp / "bin", tmp / "state"
        self.checkout, self.log = self.home / "projects" / "cntrl", tmp / "calls"
        for d in (self.bin, self.state, self.home, self.checkout / "frontend",
                  self.checkout / "backend", self.checkout / "clients" / "cntrl",
                  self.checkout / "vm", tmp / "sys" / "dev", tmp / "sys" / "proc" / "900",
                  tmp / "sys" / "run", tmp / "sys" / "etc" / "modules-load.d"):
            d.mkdir(parents=True)
        for name in REAL:
            (self.bin / name).symlink_to(shutil.which(name))
        (self.bin / "bash").symlink_to(BASH)
        for name, body in STUBS.items():
            self.stub(self.bin / name, body)
        if not docker:
            (self.bin / "docker").unlink()
        for pkg, files in BRINGS.items():
            (tmp / "repo" / pkg).mkdir(parents=True)
            for name, body in files.items():
                self.stub(tmp / "repo" / pkg / name, body)
        self.stub(tmp / "venv-python", VENV_PYTHON)
        self.stub(tmp / "venv-pip", 'log pip "$@"')
        self.set(groups="tester wheel", **{
            "login-groups": "tester wheel", "linger": "no\n", "modprobe-rc": "0", "klog": "",
            "packages": "git\ncurl\nrsync\nabseil-cpp\n", "would-upgrade": "", "gone": "",
            "python": "3.14", "node": "v24.0.0\n",
            "free-mb": "28000", "manager-pid": "900\n", "restarts": "0\n",
            # what the real server has on the usual ports, each with its process id
            "ports": "".join(f"{p} 77\n" for p in (3000, 3001, 8081, 8090, 8788, 9001, 11434))})
        sys = tmp / "sys"
        (sys / "proc" / "cpuinfo").write_text(cpuinfo)
        (sys / "proc" / "modules").write_text("")
        (sys / "proc" / "900" / "status").write_text("Name:\tsystemd\nGroups:\t998 1000 \n")
        (sys / "run" / "docker.sock").touch()
        (sys / "etc" / "os-release").write_text('PRETTY_NAME="Arch Linux"\n')
        (tmp / "www").mkdir()
        (self.checkout / "tests").mkdir()
        for rel in ("scripts", "clients/cntrl/install.sh", "backend/version.py", "requirements.txt",
                    "tests/constraints.txt"):
            src = ROOT / rel
            (shutil.copytree if src.is_dir() else shutil.copy)(src, self.checkout / rel)
        (self.checkout / "clients" / "cntrl" / "cntrl").write_text("# the client\n")
        (self.checkout / "frontend" / "package-lock.json").write_text("{}")

    def stub(self, path: Path, body: str) -> None:
        path.write_text(f"#!/bin/sh\nT={self.t}\nlog() {{ echo \"$*\" >> {self.log}; }}\n{body}\n")
        path.chmod(0o755)

    def set(self, **files) -> "Machine":
        for name, text in files.items():
            (self.state / name).write_text(text)
        return self

    def have(self, *packages) -> "Machine":
        """These packages were installed before anybody ran the installer."""
        with open(self.state / "packages", "a") as f:
            f.writelines(p + "\n" for p in packages)
        for p in packages:
            for src in (self.t / "repo" / p).glob("*"):
                shutil.copy(src, self.bin / src.name)
        return self

    def publish(self, *names, good=True) -> "Machine":
        """nodejs.org and the Python builds: "node", "python". Their real files are
        pinned by checksum, so the checkout gets the stand-ins' checksums (unless not
        `good`: then what is served is not what was pinned)."""
        script = self.checkout / "scripts" / "install.sh"
        for name in names:
            top, tgz, var = {"node": (NODE_TGZ.removesuffix(".tar.gz"), NODE_TGZ, "NODE_SHA256"),
                             "python": ("python", PYTHON_TGZ, "PY_SHA256")}[name]
            files = ({"bin/node": "echo v24.24.0", "bin/npm": BRINGS["npm"]["npm"], "lib/x": "",
                      "LICENSE": "", "include/node.h": ""} if name == "node" else
                     {"bin/python3": BRINGS["python"]["python3"].replace(
                         '"$(cat "$T/state/python")"', "3.13")})
            with tarfile.open(self.t / "www" / tgz, "w:gz") as tar:
                for rel, body in files.items():
                    self.stub(self.t / "one", body)
                    info = tarfile.TarInfo(f"{top}/{rel}")
                    data = (self.t / "one").read_bytes()
                    info.size, info.mode = len(data), 0o755
                    tar.addfile(info, io.BytesIO(data))
            if good:
                digest = hashlib.sha256((self.t / "www" / tgz).read_bytes()).hexdigest()
                text = script.read_text()
                script.write_text(re.sub(rf"^( +{var})=\w+", rf"\g<1>={digest}", text, count=1, flags=re.M))
        return self

    def downloads(self) -> list[str]:
        net = self.state / "net"
        return net.read_text().splitlines() if net.exists() else []

    def private(self, name="") -> Path:
        return self.checkout / ".private" / name

    def root_done(self) -> "Machine":
        """As after a root phase and a reboot, on a machine that has a Node too."""
        self.have("python", "nodejs", "npm", "rclone", "acl")
        return self.set(groups="tester wheel docker", linger="yes\n",
                        **{"login-groups": "tester wheel docker", "manager-pid": "0\n"})

    def env(self, **more) -> dict:
        return {"HOME": str(self.home), "PATH": str(self.bin), "SHELL": "/bin/bash",
                "CNTRL_TEST_ROOT": str(self.t / "sys"), "TMPDIR": str(self.t), **more}

    def run(self, *args, root=False, **env):
        if root:
            env = {"FAKE_UID": "0", "SUDO_USER": "tester", **env}
        r = subprocess.run([str(self.bin / "bash"), "-u", str(self.checkout / "scripts/install.sh"), *args],
                           capture_output=True, text=True, env=self.env(**env), timeout=120,
                           stdin=subprocess.DEVNULL, cwd=self.home)
        assert "unbound variable" not in r.stderr and "command not found" not in r.stderr, r.stderr
        return r

    @property
    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    @property
    def cfg(self) -> Path:
        return self.home / ".config" / "cntrl"

    def env_file(self) -> dict:
        return dict(ln.split("=", 1) for ln in (self.cfg / "env").read_text().splitlines())

    def unit(self, name="cntrl.service") -> str:
        return (self.home / ".config/systemd/user" / name).read_text()


@pytest.fixture
def m(tmp_path):
    return Machine(tmp_path)


def check(m, *args) -> dict:
    return json.loads(m.run("--check", "--json", *args).stdout)


# --- what the check says ------------------------------------------------------------

def test_docker_without_kvm_is_not_blocked_and_owes_nothing_of_qemu(m):
    d = check(m)
    assert d["runtime"] == "docker" and d["kvm"] is False
    assert d["blocked"] == [] and d["conflict"] == []
    assert set(d["missing_root"]) == {"docker-group", "packages", "linger"}
    assert d["missing_packages"] == ["python", "acl"]
    text = json.dumps(d["problems"]).lower()
    for word in ("vsock", "qemu", "firmware", "golden", "bios"):
        assert word not in text, word
    # the docker group is never handed out quietly
    assert "become root" in text
    assert d["root_command"] == (f"sudo bash {m.checkout}/scripts/install.sh --root-phase "
                                 "--user tester --docker-group")
    assert not m.calls                                   # --check changed nothing


def test_the_steps_by_hand_are_the_ones_that_are_owed(tmp_path):
    m = Machine(tmp_path, cpuinfo="flags\t\t: fpu vmx\n").have("python", "acl")
    m.set(linger="yes\n")
    with open(m.state / "packages", "a") as f:
        f.write("qemu-base\n")                       # one that is installed is never named
    out = m.run("--check").stdout
    assert "sudo pacman -S qemu-img edk2-ovmf libisoburn" in out
    assert "qemu-base" not in out and "linger" not in out.split("One step needs root")[1]


def test_the_weaker_isolation_is_said_once(m):
    r = m.run("--check")
    out = r.stdout + r.stderr
    assert out.count("isolates agents less") == 1 and out.count("BIOS") == 1
    assert "BLOCKED" not in out


def test_an_older_kernel_shows_the_flag_and_its_log_tells(tmp_path):
    m = Machine(tmp_path, cpuinfo="flags\t\t: fpu svm npt\n")
    assert check(m)["runtime"] == "kvm"                  # nothing says it cannot load
    m.set(klog=BIOS_OFF)
    assert check(m)["runtime"] == "docker"


def test_without_docker_the_root_step_offers_to_install_it(tmp_path):
    # the doctor sends a person whose machine has neither back to this script
    m = Machine(tmp_path, docker=False)
    d = check(m)
    assert d["runtime"] == "docker" and d["docker"] is False and d["blocked"] == []
    assert {"docker", "docker-group", "packages"} <= set(d["missing_root"])
    assert d["missing_packages"][-2:] == ["docker", "docker-buildx"]
    assert "qemu-base" not in d["missing_packages"]
    assert d["root_command"].endswith("--user tester --install-docker --docker-group")
    # run without that word, the root phase does not install it
    r = m.run("--root-phase", "--user", "tester", root=True)
    assert "pacman -S --noconfirm python" in m.calls and "pacman -S --noconfirm acl" in m.calls
    assert "Docker is not installed" in r.stdout and not (m.bin / "docker").exists()
    m.set(**{"docker-down": ""})                 # Arch installs it without starting it
    r = m.run("--root-phase", "--user", "tester", "--install-docker", "--docker-group", root=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pacman -S --noconfirm docker docker-buildx" in m.calls
    assert "systemctl enable --now docker.service" in m.calls
    assert "usermod -aG docker tester" in m.calls
    assert "systemctl disable --now docker.service" in r.stdout          # how to undo it


def test_neither_kvm_nor_docker_is_blocked_and_names_both_ways_out(m):
    d = check(m, "--no-docker")
    assert d["runtime"] == "none"
    said = " ".join(d["blocked"])
    assert "BIOS" in said and "Install Docker" in said


def test_kvm_still_wants_its_packages(tmp_path):
    m = Machine(tmp_path, cpuinfo="flags\t\t: fpu vmx\n")
    d = check(m)
    assert d["runtime"] == "kvm" and "qemu-base" in d["missing_packages"]
    assert {"kvm-module", "vhost-vsock"} <= set(d["missing_root"])
    assert "docker-group" not in d["missing_root"]       # an extra there, never owed


def test_a_stopped_docker_is_named_with_its_start_command(m):
    m.set(**{"docker-down": ""})
    d = check(m)
    assert "docker-daemon" in d["missing_root"]
    assert d["root_command"].startswith("sudo systemctl enable --now docker.service && sudo bash ")


def test_the_flags_come_back_in_the_root_command(m):
    d = check(m, "--port", "8780", "--state-dir", "/srv/big disk")
    assert d["root_command"].endswith("--docker-group --port 8780 --state-dir /srv/big\\ disk")


# --- ports ----------------------------------------------------------------------------

def test_a_new_install_steps_around_taken_ports(m):
    m.set(ports="8000 77\n8001 77\n8090 77\n")
    d = check(m)
    assert (d["port"], d["pages_port"], d["conflict"]) == (8002, 8091, [])


def test_a_port_somebody_chose_is_never_swapped(m):
    m.set(ports="8000 77\n")
    d = check(m, "--port", "8000")
    assert d["port"] == 8000 and d["conflict"] == ["port"]
    assert "--port 8001" in json.dumps(d["problems"])


def test_an_installed_server_does_not_move_to_another_port(m):
    units = m.home / ".config/systemd/user"
    units.mkdir(parents=True)
    (units / "cntrl.service").write_text(f"WorkingDirectory={m.checkout}\n")
    m.set(ports="8000 77\n8090 77\n")
    assert check(m)["conflict"] == ["port"]
    # its own running service is not in its way (4242 is the pid systemd gives)
    m.set(ports="8000 4242\n8090 4242\n", **{"up-cntrl": "", "up-cntrl-pages": ""})
    d = check(m)
    assert (d["port"], d["pages_port"], d["conflict"]) == (8000, 8090, [])
    # a pages unit that starts and dies on a taken port counts as active for a
    # moment, but another process has the port
    m.set(ports="8000 4242\n8090 77\n")
    assert check(m)["pages_port"] == 8091


# --- the root phase ----------------------------------------------------------------------

def test_root_phase_on_a_docker_only_machine(m):
    r = m.run("--root-phase", "--user", "tester", "--docker-group", "--port", "8780", root=True)
    assert r.returncode == 0, r.stdout + r.stderr
    # each on its own, and nothing for the web app's build or for backups
    assert [c for c in m.calls if c.startswith("pacman")] == [
        "pacman -S --noconfirm python", "pacman -S --noconfirm acl"]
    assert "usermod -aG docker tester" in m.calls and "loginctl enable-linger tester" in m.calls
    # open for the login and the service manager that are running now
    assert f"setfacl -m u:tester:rw {m.t}/sys/run/docker.sock" in m.calls
    assert "systemctl restart user@" not in r.stdout
    assert not any(c.startswith(("modprobe", "usermod -aG kvm")) for c in m.calls)
    assert "gpasswd -d tester docker" in r.stdout        # how to undo it
    assert f"bash {m.checkout}/scripts/install.sh --port 8780\n" in r.stdout


def test_groups_and_linger_do_not_wait_for_packages(m):
    m.set(**{"would-upgrade": "abseil-cpp\n"})
    r = m.run("--root-phase", "--user", "tester", "--docker-group", root=True)
    out = r.stdout + r.stderr
    assert r.returncode == 1 and "abseil-cpp" in out and "pacman -Syu" in out
    assert not any(c.startswith("pacman -S ") for c in m.calls)
    assert "usermod -aG docker tester" in m.calls and "loginctl enable-linger tester" in m.calls
    assert "root phase done" not in out


def test_the_docker_group_needs_a_yes(m):
    r = m.run("--root-phase", "--user", "tester", root=True)
    assert "become root" in r.stdout and "--docker-group" in r.stdout
    assert not any(c.startswith("usermod") for c in m.calls)
    assert "loginctl enable-linger tester" in m.calls


def test_a_manager_that_cannot_be_reached_gets_the_exact_restart_and_its_price(m):
    m.set(**{"no-acl": ""})
    r = m.run("--root-phase", "--user", "tester", "--docker-group", root=True)
    assert "sudo systemctl restart user@1000.service" in r.stdout
    assert "stops every other background service" in r.stdout and "desktop session" in r.stdout


def test_the_whole_way_without_docker_in_one_go(tmp_path):
    m = Machine(tmp_path, docker=False).publish("node")
    m.set(**{"docker-down": ""})                 # installed is not yet started
    r = m.run("--root-phase", "--user", "tester", "--install-docker", "--docker-group", root=True)
    assert r.returncode == 0, r.stdout + r.stderr
    r = m.run("--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cli docker-setup --yes" in m.calls and "agents cannot run yet" not in r.stdout


def test_a_module_that_does_not_load_only_fails_a_machine_without_docker(tmp_path):
    for name, docker, rc in (("with", True, 0), ("without", False, 1)):
        d = tmp_path / name
        d.mkdir()
        m = Machine(d, cpuinfo="flags\t\t: fpu svm\n", docker=docker)
        m.set(**{"modprobe-rc": "1"})
        r = m.run("--root-phase", "--user", "tester", root=True)
        assert "modprobe kvm_amd" in m.calls
        assert r.returncode == rc, r.stdout
        assert not (d / "sys/etc/modules-load.d/kvm.conf").exists()


# --- the whole install ----------------------------------------------------------------------

def test_an_agent_without_the_root_part_is_told_the_next_command(m):
    r = m.run("--yes", "--port", "8780")
    assert r.returncode == 1
    assert "without a python that can make a venv, which" in r.stderr
    assert f"bash {m.checkout}/scripts/install.sh --port 8780 --yes" in r.stderr.replace("--yes --port 8780", "--port 8780 --yes")
    assert m.calls == [] and not m.cfg.exists()


def test_the_install_on_a_docker_only_machine(m):
    m.root_done()
    r = m.run("--yes")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    cli = [c for c in m.calls if c.startswith("cli ")]
    assert cli.index("cli docker-setup --yes") < cli.index("cli setup --status")
    assert not any("gitea" in c for c in cli)                       # opt-in
    assert not any("kvm" in c or "vsock" in c for c in m.calls)
    assert "golden image" not in out and "will fail" not in out and "BLOCKED" not in out
    assert out.count("BIOS") == 1
    # the pages server got a port of its own, where the app reads it
    assert m.env_file()["CNTRL_PAGES_PORT"] == "8091" and "CNTRL_LAN_PORT" not in m.env_file()
    assert oct((m.cfg / "env").stat().st_mode & 0o777) == "0o600"
    assert "published pages will use 8091" in out and "answers on port 8091" in out
    assert not (m.state / "net").exists()

    # the client, and what `cntrl server` reads
    launcher = m.home / ".local/bin/cntrl"
    assert os.access(launcher, os.X_OK)
    assert f'exec "{m.checkout}/.venv/bin/python" "{m.checkout}/clients/cntrl/cntrl"' in launcher.read_text()
    assert any(re.match(r"pip install -q textual", c) for c in m.calls)
    assert json.loads((m.cfg / "server.json").read_text()) == {
        "checkout": str(m.checkout), "unit": "cntrl", "config_dir": str(m.cfg)}

    # five lines at most: the address, cntrl, cntrl server doctor (and PATH here)
    last = r.stdout.rstrip().rsplit("\n\n", 1)[1].splitlines()
    assert len(last) <= 5
    assert "http://192.168.1.5:8000/setup?token=abc" in last[0]
    assert ".local/bin" in last[1] and last[2].split()[-1] == "cntrl"
    assert last[3].endswith("cntrl server doctor")


def test_a_second_run_changes_no_setting_and_finds_no_conflict(m):
    m.root_done()
    assert m.run("--yes").returncode == 0
    env = (m.cfg / "env").read_text()
    m.set(ports="8000 4242\n8090 77\n8091 4242\n", login="")
    r = m.run("--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (m.cfg / "env").read_text() == env
    assert "http://192.168.1.5:8000/\n" in r.stdout and "token" not in r.stdout
    assert not any("link" in c or "client login" in c for c in m.calls)  # only right after setup


def test_a_taken_web_port_is_recorded_for_the_unit_and_the_app(m):
    m.root_done().set(ports="8000 77\n")
    r = m.run("--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "port 8000 is taken by another program: the web UI will use 8001" in r.stdout
    assert m.env_file()["CNTRL_LAN_PORT"] == "8001"
    assert "--port 8001 " in m.unit() and "http://192.168.1.5:8001/" in r.stdout


def test_too_little_disk_stops_before_anything_is_downloaded(m):
    m.root_done().set(**{"free-mb": "3000"})
    r = m.run("--yes")
    assert r.returncode == 1
    assert "only 2.9 GB free, this needs about 5.4 GB" in r.stdout
    assert "not enough disk space" in r.stderr
    assert m.calls == [] and not (m.checkout / ".venv").exists()


def test_a_server_that_does_not_stay_up_is_never_called_running(m):
    m.root_done().set(**{"server-broken": ""})
    r = m.run("--yes")
    assert r.returncode == 1
    assert "its server is not up" in r.stdout and "is running" not in r.stdout
    assert "address already in use" in r.stdout          # its own last words


def test_a_pages_server_that_dies_is_said_and_does_not_fail_the_install(m):
    m.root_done().set(**{"pages-broken": ""})
    r = m.run("--yes")
    assert r.returncode == 0
    assert "published pages are off" in r.stdout and "answers on port 8091" not in r.stdout


def test_docker_boxes_that_could_not_be_built_leave_agents_without_a_home(m):
    m.root_done().set(**{"docker-setup-broken": ""})
    r = m.run("--yes")
    assert r.returncode == 0
    assert "agents cannot run yet" in r.stdout.rstrip().splitlines()[-1]


def test_gitea_is_opt_in_and_an_existing_one_is_kept(m):
    def gitea(*args):
        m.log.unlink(missing_ok=True)
        assert m.run("--yes", *args).returncode == 0
        return [c for c in m.calls if "gitea" in c]
    m.root_done()
    assert gitea() == []
    assert gitea("--gitea") == ["cli gitea-setup --yes"]
    assert gitea("--dev") == ["cli gitea-setup --yes"]          # its agent files issues there
    assert gitea("--dev", "--no-gitea") == []
    with open(m.cfg / "env", "a") as f:
        f.write("CNTRL_GITEA_ENABLED=true\n")
    assert gitea() == ["cli gitea-setup --yes"]
    assert gitea("--no-gitea") == []


def test_the_client_never_replaces_another_program_or_writes_through_a_link(m):
    m.root_done()
    bin = m.home / ".local/bin"
    bin.mkdir(parents=True)
    client = m.checkout / "clients/cntrl/cntrl"
    client.write_text("# installed as ~/.local/share/cntrl-cli/cntrl\n")
    (bin / "cntrl").symlink_to(client)
    (bin / "jav3").write_text("#!/bin/sh\nexec something-else\n")
    r = m.run("--yes")
    assert r.returncode == 0
    assert client.read_text().startswith("# installed as")
    assert not (bin / "cntrl").is_symlink() and "exec" in (bin / "cntrl").read_text()
    assert (bin / "jav3").read_text().endswith("something-else\n") and "another program" in r.stdout


def test_a_second_instance_leaves_server_json_to_the_first(m, tmp_path):
    m.root_done()
    m.cfg.mkdir(parents=True)
    first = tmp_path / "first"
    first.mkdir()
    text = json.dumps({"checkout": str(first), "unit": "cntrl", "config_dir": str(m.cfg)})
    (m.cfg / "server.json").write_text(text)
    r = m.run("--yes", "--name", "two", "--port", "8780")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (m.cfg / "server.json").read_text() == text
    assert f"[Service]\nEnvironment=CNTRL_CONFIG_DIR={m.home}/.config/cntrl-two\n" in m.unit("cntrl-two.service")


def test_one_command_in_a_terminal_from_nothing_to_running(m):
    """The person's whole part: one Y (and sudo's password), then setup's questions."""
    import pexpect
    m.publish("node")
    p = pexpect.spawn(str(m.bin / "bash"), [str(m.checkout / "scripts/install.sh"), "--port", "8780"],
                      env=m.env(), cwd=str(m.home), encoding="utf-8", timeout=60)
    p.expect("become root on this machine")
    p.expect(re.escape("[Y/n]"))
    p.sendline("")
    p.expect(pexpect.EOF)
    p.close()
    out = p.before.replace("\r", "")
    assert p.exitstatus == 0, out
    assert f"sudo bash {m.checkout}/scripts/install.sh --root-phase --user tester --docker-group --port 8780 --nested" in m.calls
    assert "Now run, as" not in out and "[y/N]" not in out          # it goes on by itself
    assert "cli docker-setup --yes" in m.calls and "cli setup" in m.calls
    assert m.calls.index("cli docker-setup --yes") < m.calls.index("cli setup")
    assert "isolates agents less" not in out
    # the login typed in setup is not asked for again, here or in a browser
    assert "client login address=127.0.0.1:8780 code=xyz" in m.calls
    assert ("http://192.168.1.5:8780/api/link#once  (signs you in, once; "
            "later: http://192.168.1.5:8780/)") in out
    assert m.env_file()["CNTRL_LAN_PORT"] == "8780"


# --- what the system lacks -------------------------------------------------------------------

def test_no_node_means_a_private_one_and_nothing_for_root(m):
    m.root_done().publish("node")
    for name in ("node", "npm"):
        (m.bin / name).unlink()
    d = check(m)
    assert d["node"] == "private" and d["missing_root"] == [] and d["missing_packages"] == []
    assert not m.downloads()                                 # --check only says so
    r = m.run("--yes")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert m.downloads() == [f"https://nodejs.org/dist/v24.24.0/{NODE_TGZ}"]
    npm = [c for c in m.calls if c.startswith("npm ")]
    assert npm[0].startswith("npm ci ") and npm[1].startswith("npm run build ")
    assert all(c.endswith("with the private node") for c in npm)
    # the unpacked copy stays, without the C headers; the download does not
    assert sorted(p.name for p in m.private().iterdir()) == ["node"]
    assert sorted(p.name for p in m.private("node").iterdir()) == [".sha256", "LICENSE", "bin", "lib"]
    # on nobody's PATH, and said
    assert ".private" not in m.unit() + (m.home / ".local/bin/cntrl").read_text()
    assert not (m.home / ".bashrc").exists() and f"a private copy of Node, in {m.private('node')}" in out
    assert not any(c.startswith(("pacman", "sudo")) for c in m.calls)
    # an upgrade finds it there
    assert m.run("--yes").returncode == 0 and len(m.downloads()) == 1


@pytest.mark.parametrize("version,who", [("v16.20.2", "private"), ("v19.9.0", "private"),
                                         ("", "private"), ("v18.19.0", "system"), ("v26.1.0", "system")])
def test_an_old_or_broken_node_is_left_alone_and_a_good_one_used(m, version, who):
    m.root_done().publish("node").set(node=version)          # "": it does not run at all
    assert check(m)["node"] == who
    assert m.run("--yes").returncode == 0
    assert next(c for c in m.calls if c.startswith("npm ci")).endswith(f"with the {who} node")
    assert len(m.downloads()) == (who == "private")


def test_a_wrong_checksum_unpacks_nothing_and_stops(m):
    m.root_done().publish("node", good=False).set(node="v16.20.2")
    r = m.run("--yes")
    assert r.returncode == 1
    assert "wrong checksum" in r.stderr and "no Node to build the web app" in r.stderr
    assert "--no-build" in r.stderr
    assert list(m.private().iterdir()) == []
    assert not any(c.startswith(("npm", "systemctl", "cli")) for c in m.calls)
    # a good copy that is there is not harmed by a bad new one
    m.publish("node")
    assert m.run("--yes").returncode == 0
    script = m.checkout / "scripts/install.sh"
    script.write_text(re.sub(r"( NODE_SHA256)=\w+", r"\1=" + "0" * 64, script.read_text()))
    assert m.run("--yes").returncode == 1 and (m.private("node/bin/node")).exists()


def test_the_private_copies_are_checked_for_room_first(m):
    m.root_done().publish("node").set(node="", **{"free-mb": "5600"})
    r = m.run("--yes")                                       # enough without them
    assert r.returncode == 1 and "a private Node" in r.stdout and not m.downloads()


def test_without_the_web_app_no_node_is_looked_for(m):
    m.root_done().set(node="")
    assert check(m, "--no-build")["node"] == "none"
    assert m.run("--yes", "--no-build").returncode == 0 and not m.downloads()


def test_backups_are_one_line_until_a_remote_is_set(m):
    m.root_done()
    (m.bin / "rclone").unlink()
    d = check(m)
    assert d["missing_root"] == [] and not any("rclone" in w for w in d["warnings"])
    assert m.run("--check").stdout.count("rclone") == 1
    r = m.run("--yes")
    assert r.returncode == 0 and "Backups are off" in r.stdout
    (m.cfg / "backup.json").write_text(json.dumps({"remote": "r:bk"}, indent=2))
    assert any("nothing is backed up" in w for w in check(m)["warnings"])
    assert "NOT running: rclone is not installed" in m.run("--yes").stdout
    m.have("rclone")
    assert "rclone" not in m.run("--yes").stdout
    assert not any("rclone" in c for c in m.calls)           # and never installed


def test_a_404_on_an_optional_package_stops_nothing(tmp_path):
    # with KVM, setfacl only saves a new login
    m = Machine(tmp_path, cpuinfo="flags\t\t: fpu vmx\n").set(gone="acl\n")
    d = check(m)
    assert "acl" in d["missing_packages"] and not any("acl" in p["message"] for p in d["problems"])
    r = m.run("--root-phase", "--user", "tester", root=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "acl-9.9-1-x86_64.pkg.tar.zst (404)" in r.stderr and "not installed: acl" in r.stdout
    assert "pacman -S --noconfirm python" in m.calls
    assert any(c.startswith("pacman -S --noconfirm qemu-base ") for c in m.calls)
    assert "root phase done" in r.stdout


def test_a_404_on_python_names_it_and_both_ways_out(m):
    m.set(gone="python\n").publish("node", "python")
    r = m.run("--root-phase", "--user", "tester", "--docker-group", "--port", "8780", root=True)
    assert r.returncode == 1
    private = f"bash {m.checkout}/scripts/install.sh --private-python --port 8780"
    assert r.stderr.count("python-9.9-1-x86_64.pkg.tar.zst (404)") == 1        # once, not per mirror
    assert "sudo pacman -Syu" in r.stderr and private in r.stdout
    # nothing else waited for it
    assert "pacman -S --noconfirm acl" in m.calls and "loginctl enable-linger tester" in m.calls
    assert "usermod -aG docker tester" in m.calls
    # an agent gets the same choice from the install itself
    r = m.run("--yes", "--port", "8780")
    assert r.returncode == 1 and private.replace("--port", "--yes --port") in r.stderr
    # and that way works: no upgrade, no root, and nothing left for the root step
    calls = len(m.calls)
    r = m.run("--yes", "--port", "8780", "--private-python")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert f"CNTRL runs on its own copy of Python, in {m.private('python')}" in out
    assert str(m.private("python/bin")) in (m.checkout / ".venv/pyvenv.cfg").read_text()
    assert not any(c.startswith(("pacman", "sudo")) for c in m.calls[calls:])
    # remembered without the flag
    d = check(m)
    assert d["python"] == "private" and d["missing_root"] == []


def test_the_private_python_is_one_question_in_a_terminal(m):
    import pexpect
    m.set(gone="python\n").publish("node", "python")
    p = pexpect.spawn(str(m.bin / "bash"), [str(m.checkout / "scripts/install.sh")],
                      env=m.env(), cwd=str(m.home), encoding="utf-8", timeout=60)
    p.expect(re.escape("Run it now?"))
    p.sendline("")
    p.expect(re.escape("Use a private copy? [Y/n]"))
    assert "404" in p.before
    p.sendline("")
    p.expect(pexpect.EOF)
    p.close()
    assert p.exitstatus == 0, p.before
    assert m.calls.count("cli setup") == 1 and "is running" in p.before


@pytest.mark.parametrize("version", ["3.10", "3.15"])
def test_a_python_the_libraries_have_no_builds_for_is_left_alone(m, version):
    m.root_done().publish("python").set(python=version)
    d = check(m)
    assert d["python"] == "private" and d["missing_root"] == [] and d["missing_packages"] == []
    r = m.run("--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert str(m.private("python/bin")) in (m.checkout / ".venv/pyvenv.cfg").read_text()


def test_the_libraries_are_the_tested_versions_and_never_compiled(m):
    m.root_done()
    assert m.run("--yes").returncode == 0
    pip = [c for c in m.calls if c.startswith("pip ")]
    assert len(pip) == 2                                     # the server's, the client's
    for c in pip:
        assert "-c tests/constraints.txt" in c and "--only-binary :all:" in c and "--upgrade" not in c


# --- another machine --------------------------------------------------------------------------

@pytest.mark.parametrize("rc,verdict", [(0, "is ready to host"), (1, "is not ready"),
                                        (255, "could not reach")])
def test_target_always_says_its_verdict(m, rc, verdict):
    m.stub(m.bin / "ssh", f'log ssh "$@"; exit {rc}')
    r = m.run("--target", "me@box", "--no-docker")
    assert r.returncode == rc and verdict in r.stdout
    assert any(c.endswith("me@box bash -s -- --check --no-docker") for c in m.calls)
