"""gitea-setup on a machine where its port is taken, and when Gitea never comes up:
it settles the port before it downloads anything, and a new unit that does not
answer is switched off instead of being started again every few seconds."""
import socket

import pytest

from backend import gitea_setup
from backend.config import settings


@pytest.fixture
def gs(tmp_env, monkeypatch):
    monkeypatch.setattr(gitea_setup.Path, "home", lambda: tmp_env)
    monkeypatch.setattr(gitea_setup, "ENV_FILE", tmp_env / "env")
    monkeypatch.setattr(settings, "gitea_dir", tmp_env / "gitea")
    monkeypatch.setattr(settings, "gitea_port", 3000)
    monkeypatch.setattr(settings, "gitea_enabled", False)
    monkeypatch.setattr(gitea_setup, "_listening", lambda: False)
    monkeypatch.setattr(gitea_setup.time, "sleep", lambda s: None)
    return gitea_setup


def _taken(monkeypatch, *ports):
    monkeypatch.setattr(gitea_setup, "_port_free", lambda p: p not in ports)


def test_a_taken_port_is_swapped_for_the_next_free_one(gs, monkeypatch, capsys):
    monkeypatch.setattr(settings, "lan_port", 3002)       # CNTRL's own, not running yet
    _taken(monkeypatch, 3000, 3001)
    gs.choose_port()
    assert settings.gitea_port == 3003
    assert "port 3000 is taken by another program: Gitea will use 3003" in capsys.readouterr().out
    assert gs.unit_name() == "cntrl-gitea-3003.service"


def test_a_port_somebody_relies_on_is_refused_not_swapped(gs, monkeypatch):
    _taken(monkeypatch, 3000, 3005)
    with pytest.raises(SystemExit, match="3005 is taken by another program.*--port"):
        gs.choose_port(3005)                              # asked for
    monkeypatch.setattr(settings, "gitea_port", 3000)
    monkeypatch.setattr(settings, "gitea_enabled", True)
    with pytest.raises(SystemExit, match="3000 is taken"):
        gs.choose_port()                                  # people use this Gitea there
    monkeypatch.setattr(gitea_setup, "_listening", lambda: True)
    gs.choose_port()                                      # it is our own Gitea that has it
    assert settings.gitea_port == 3000


def test_a_port_in_use_is_seen():
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        s.listen()
        port = s.getsockname()[1]
        assert not gitea_setup._port_free(port)
    assert gitea_setup._port_free(port)


@pytest.mark.parametrize("enabled", [False, True])
def test_a_new_gitea_that_never_answers_is_switched_off(gs, monkeypatch, enabled):
    monkeypatch.setattr(settings, "gitea_enabled", enabled)
    calls = []
    monkeypatch.setattr(gitea_setup, "_systemctl", lambda *a: calls.append(a) or (1 if a[0] == "is-failed" else 0))
    monkeypatch.setattr(gitea_setup, "_healthy", lambda: False)
    with pytest.raises(SystemExit, match="did not come up"):
        gs.ensure_service(gs.Plan(dry=False), gs.paths())
    off = ("disable", "--now", "cntrl-gitea-3000.service")
    assert (calls[-1] == off) is (not enabled)            # one that worked before stays enabled
    assert (off in calls) is (not enabled)


def test_the_unit_stops_trying_by_itself(gs):
    text = gs.unit_text(gs.paths())
    head = text.split("[Service]")[0]
    # with a restart every 3 s, systemd's default (5 in 10 s) is never reached
    assert "StartLimitIntervalSec=300" in head and "StartLimitBurst=5" in head


def test_an_ini_from_a_first_try_follows_the_port(gs, monkeypatch):
    calls = []
    monkeypatch.setattr(gitea_setup, "_systemctl", lambda *a: calls.append(a) or 0)
    p = gs.paths()
    p["ini"].parent.mkdir(parents=True)
    p["ini"].write_text(gs.app_ini(p["root"], 3000, "http://10.0.0.5:3000", "me", "key", "tok"))
    p["unit"].parent.mkdir(parents=True)
    old = p["unit"].with_name("cntrl-gitea-3000.service")
    old.write_text("[Unit]\n")
    settings.gitea_port = 3002
    p = gs.paths()
    gs.ensure_ini(gs.Plan(dry=False), p, "http://10.0.0.5:3002")
    text = p["ini"].read_text()
    assert "HTTP_PORT = 3002\n" in text and "ROOT_URL = http://10.0.0.5:3002/\n" in text
    assert "3000" not in text and "SECRET_KEY = key" in text       # nothing else changed
    assert p["ini"].stat().st_mode & 0o777 == 0o600
    # never two of them on one database
    assert not old.exists() and ("disable", "--now", old.name) in calls
    before = p["ini"].read_text()
    gs.ensure_ini(gs.Plan(dry=False), p, "http://10.0.0.5:3002")
    assert p["ini"].read_text() == before
