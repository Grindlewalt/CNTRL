"""The server's network switch (CNTRL_VM_EGRESS) is off after an install. Everything
that speaks about the network has to say so: a profile that says "ask me about new
sites" while no agent has a network sent a real agent, and then its operator, to an
approval list that stays empty."""
import pytest

from backend import capabilities, logs_api, memory, profiles, providers
from backend.config import settings
from backend.vm import boxes, egress_proxy

ASK = {"name": "Default", **profiles.setup_fields("ask", "shared", True, True)}


def test_the_profile_line_names_the_switch(monkeypatch):
    monkeypatch.setattr(settings, "vm_egress", False)
    assert "network off for every agent until CNTRL_VM_EGRESS=1" in profiles.describe(ASK)
    off = {"name": "Default", **profiles.setup_fields("off", "shared", True, True)}
    assert "network no network ·" in profiles.describe(off)
    monkeypatch.setattr(settings, "vm_egress", True)
    assert "network ask me about new sites ·" in profiles.describe(ASK)


def test_the_planner_hears_that_there_is_no_network(monkeypatch):
    monkeypatch.setattr(settings, "vm_egress", False)
    got = capabilities._internet(ASK)
    assert got["ok"] is False and "CNTRL_VM_EGRESS" in got["note"]
    monkeypatch.setattr(settings, "vm_egress", True)
    assert capabilities._internet(ASK)["ok"] is True


def test_agents_are_told_which_network_they_have(monkeypatch):
    monkeypatch.setattr(settings, "vm_egress", True)
    assert memory.behavior() == memory.STATIC_BEHAVIOR and "Network tab" in memory.behavior()
    monkeypatch.setattr(settings, "vm_egress", False)
    off = memory.behavior()
    assert "CNTRL_VM_EGRESS=1" in off and "Network tab" not in off and "queued\n  for" not in off
    # the rest of the block is the same
    assert off.replace(memory._NET_OFF, memory._NET_ON) == memory.STATIC_BEHAVIOR


async def test_no_shared_listener_where_there_is_no_shared_box(monkeypatch):
    monkeypatch.setattr(settings, "vm_egress", True)
    monkeypatch.setattr(boxes, "docker_only", lambda: True)
    p = egress_proxy.EgressProxy("127.0.0.1", 0)
    await p.start()
    assert p._server is None
    monkeypatch.setattr(boxes, "docker_only", lambda: False)
    await p.start()
    assert p._server is not None
    await p.stop()


@pytest.mark.parametrize("model", ["ollama/gpt-oss:20b", "lmstudio/anything"])
def test_a_model_you_run_yourself_costs_nothing(model):
    assert providers.price_for(model) == (True, {"in": 0.0, "out": 0.0, "cache": 0.0})
    assert logs_api._cost_usd(0, 1_000_000, 1_000_000, model) == 0.0


def test_an_unknown_model_of_a_paid_provider_keeps_the_fallback_price():
    assert providers.price_for("openai/not-in-the-catalogue") == (False, None)
    assert logs_api._cost_usd(0, 1_000_000, 0, "openai/not-in-the-catalogue") > 0
