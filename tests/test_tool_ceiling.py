"""The hard ceiling: one request never carries more than MAX_VISIBLE function
names; the least recently used section is put away (toolsections.py)."""
from backend.agent.tools import toolsections
from backend.agent.tools.toolsections import MAX_VISIBLE, META, View


def _spec(name, section=None, **kw):
    s = {"type": "function", "function": {"name": name, "description": "d",
         "parameters": {"type": "object", "properties": {}}}}
    if section:
        s["section"] = section
    s.update(kw)
    return s


def _build(monkeypatch, sizes, meta=None, core=10, history=None, marked=()):
    """core tools plus sections (name -> tool count), no merging."""
    secs = {n: dict((meta or {}).get(n, {}), about=n) for n in sizes}
    secs["base"] = {"about": "base"}
    monkeypatch.setattr(toolsections, "SECTIONS", secs)
    specs = [_spec(f"core_{i}", "base", core=True) for i in range(core)]
    for sec, n in sizes.items():
        for i in range(n):
            specs.append(_spec(f"{sec}_t{i}", sec, **({"load": True} if sec in marked else {})))
    return View(specs, history)


def _names(v):
    return [toolsections.spec_name(s) for s in v.wire()]


def test_never_more_than_ceiling(monkeypatch):
    v = _build(monkeypatch, {c: 2 for c in "abcdef"})
    assert v.active and len(v.wire()) == 11
    for c in "abcdef":
        v.meta_call({"section": c})
        assert len(v.wire()) <= MAX_VISIBLE
    assert len(v.wire()) == MAX_VISIBLE


def test_lru_evicted_and_noted_once(monkeypatch):
    v = _build(monkeypatch, {c: 2 for c in "abcd"})
    v.meta_call({"section": "a"})
    v.meta_call({"section": "b"})
    out = v.meta_call({"section": "c"})
    assert out.count("section 'a' was put away") == 1
    assert "a" not in v.loaded and {"b", "c"} <= v.loaded
    assert "put away" not in v.meta_call({"section": "c"})


def test_call_to_put_away_tool_reloads_and_evicts(monkeypatch):
    v = _build(monkeypatch, {c: 2 for c in "abc"})
    v.meta_call({"section": "a"})
    v.meta_call({"section": "b"})
    v.meta_call({"section": "c"})                   # a is out
    real, _, note, err = v.resolve("a_t0", {})
    assert (real, err) == ("a_t0", None)
    assert "section 'a' is now loaded" in note
    assert "section 'b' was put away" in note
    assert "a" in v.loaded and len(v.wire()) <= MAX_VISIBLE


def test_call_refreshes_recency(monkeypatch):
    v = _build(monkeypatch, {c: 2 for c in "abc"})
    v.meta_call({"section": "a"})
    v.meta_call({"section": "b"})
    v.resolve("a_t1", {})                           # a is now newer than b
    v.meta_call({"section": "c"})
    assert "b" not in v.loaded and {"a", "c"} <= v.loaded


def test_autoload_and_with_never_evicted(monkeypatch):
    v = _build(monkeypatch, {"p": 1, "q": 1, "x": 2, "y": 2, "z": 2},
               meta={"p": {"autoload": True, "with": ["q"]}})
    assert {"p", "q"} <= v.loaded
    for c in "xyz":
        v.meta_call({"section": c})
    assert {"p", "q"} <= v.loaded
    assert len(v.wire()) <= MAX_VISIBLE


def test_oversize_section_stays(monkeypatch):
    v = _build(monkeypatch, {"a": 2, "big": 7})
    v.meta_call({"section": "a"})
    v.meta_call({"section": "big"})
    assert "big" in v.loaded and "a" not in v.loaded
    assert len(v.wire()) == 18                       # overflow is kept, never hidden


def test_turn_start_priority(monkeypatch):
    sizes = {"auto": 1, "used": 1, "named": 1, "trig": 3}
    v = _build(monkeypatch, sizes, marked=("used",),
               history=[{"role": "user", "content": "call named_t0 about the thing"}],
               meta={"auto": {"autoload": True}, "trig": {"triggers": "thing"}})
    assert v.loaded == {"auto", "used", "named"}     # trig (3 tools) would make 17
    assert len(v.wire()) <= MAX_VISIBLE
    v = _build(monkeypatch, {"auto": 1, "trig": 3, "fill": 2},
               meta={"auto": {"autoload": True}, "trig": {"triggers": "thing"}},
               history=[{"role": "user", "content": "the thing"}])
    assert v.loaded == {"auto", "trig"}


def test_flat_and_inactive_unchanged(monkeypatch):
    monkeypatch.setattr(toolsections, "SECTIONS", {"s": {}})
    specs = [_spec(f"t{i}", "s") for i in range(14)]
    v = View(specs)
    assert v.flat and not v.active and _names(v) == [f"t{i}" for i in range(14)]
    v = _build(monkeypatch, {"a": 2}, core=3)       # 5 units: not active
    assert not v.active and len(v.wire()) == 5


def test_core_leads_and_a_load_appends(monkeypatch):
    """A load changes nothing before it: the core and `tools` first and always
    the same, then the sections in the order they were loaded."""
    v = _build(monkeypatch, {c: 1 for c in "abcdz"})
    start = v.wire()
    assert _names(v) == [f"core_{i}" for i in range(10)] + [META]
    for c in "dbca":
        before = v.wire()
        v.meta_call({"section": c})
        assert v.wire()[:len(before)] == before and _names(v)[-1] == f"{c}_t0"
    v.resolve("d_t0", {})                            # a use moves nothing
    assert _names(v)[len(start):] == ["d_t0", "b_t0", "c_t0", "a_t0"]


def test_a_put_away_section_is_the_cheapest_of_the_old_ones(monkeypatch):
    """Dropping a tool makes the provider re-read everything after it, so of the
    sections not used recently the one furthest back goes."""
    v = _build(monkeypatch, {c: 1 for c in "abcde"})
    for c in "abcd":
        v.meta_call({"section": c})
    out = v.meta_call({"section": "e"})              # a and b are the older half
    assert "section 'b' was put away" in out
    assert _names(v)[11:] == ["a_t0", "c_t0", "d_t0", "e_t0"]
    v = _build(monkeypatch, {c: 1 for c in "abcde"})
    for c in "abcd":
        v.meta_call({"section": c})
    v.resolve("b_t0", {})                            # now a and c are
    v.meta_call({"section": "e"})
    assert _names(v)[11:] == ["a_t0", "b_t0", "d_t0", "e_t0"]


def test_a_held_section_stays_once_used(monkeypatch):
    """`hold` (the agents section): children may still be running, so the tools
    to wait for them stay, unless nothing else can make room."""
    meta = {"h": {"hold": True}}
    v = _build(monkeypatch, {c: 1 for c in "habcde"}, meta=meta)
    v.meta_call({"section": "a"})
    v.resolve("h_t0", {})
    for c in "bcde":
        v.meta_call({"section": c})
    assert "h" in v.loaded and len(v.wire()) <= MAX_VISIBLE
    v = _build(monkeypatch, {c: 1 for c in "habcde"}, meta=meta)
    v.meta_call({"section": "a,h,b,c,d"})            # only looked at: nothing to hold
    assert "h" not in v.loaded and "a" in v.loaded
    v = _build(monkeypatch, {"h": 2, "big": 4}, meta=meta)
    v.resolve("h_t0", {})
    v.meta_call({"section": "big"})                  # the ceiling still wins
    assert "h" not in v.loaded and len(v.wire()) == MAX_VISIBLE


# --- the next turn starts where this one ended ------------------------------------------

def _next(v, calls, first=(), **kw):
    carried = toolsections.carried(v.specs, calls, first, **kw)
    return View(toolsections.mark_load(v.specs, carried))


def test_the_next_turn_shows_the_same_list_in_the_same_order(monkeypatch):
    calls = [("core_1", {}), ("d_t0", {}), (META, {"section": "b"}), ("a_t0", {}),
             ("c_t0", {}), ("d_t0", {}), ("e_t0", {}), ("a_t0", {}), ("nope", {})]
    v = _build(monkeypatch, {c: 1 for c in "abcde"})
    for name, args in calls:
        v.meta_call(args) if name == META else v.resolve(name, args)
    nxt = _next(v, calls)
    assert nxt.wire() == v.wire()
    # and it puts away the same section next, so it knows what was used last
    v.meta_call({"section": "b"})
    nxt.meta_call({"section": "b"})
    assert nxt.wire() == v.wire()


def test_a_section_loaded_up_front_keeps_its_place(monkeypatch):
    """git on a Gitea project: first on every turn, used or not."""
    v = _build(monkeypatch, {"a": 1, "g": 1, "z": 3})
    assert _names(_next(v, [], first=("g",)))[11:] == ["g_t0"]
    assert _names(_next(v, [("a_t0", {})], first=("g",)))[11:] == ["g_t0", "a_t0"]


def test_preload_goes_by_recency_when_not_everything_fits(monkeypatch):
    v = _build(monkeypatch, {c: 2 for c in "abc"})
    marked = toolsections.mark_load(v.specs, {"a": 2, "b": 0, "c": 1})   # section -> recency
    v = View(marked)
    assert v.loaded == {"a", "c"} and _names(v)[11:] == ["a_t0", "a_t1", "c_t0", "c_t1"]


def test_a_section_not_used_for_long_is_not_carried(monkeypatch):
    v = _build(monkeypatch, {"a": 1, "b": 1, "z": 3})
    calls = [("a_t0", {})] + [("b_t0", {})] * 5
    assert list(toolsections.carried(v.specs, calls)) == ["a", "b"]
    assert list(toolsections.carried(v.specs, calls, recent=5)) == ["b"]
