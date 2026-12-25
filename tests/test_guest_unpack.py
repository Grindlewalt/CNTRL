"""The guest's workspace copy when a new one does not fit (guest/backend/server.py).

The guest used to delete the old copy and then extract the new one over it. A full
tmpfs raised OSError, which the connection handler swallowed: the host saw a closed
connection and went on with an empty project, and the old list of known files survived,
so every file that had failed to unpack was reported as deleted, which the host then did
(2026-12-24, the orchestration audit). Runs the real guest package in a subprocess."""
import json

from tests.test_boxes_guest import _pkg, _run

HEAD = """
import asyncio, base64, errno, io, json, socket, tarfile
socket.VMADDR_CID_HOST = getattr(socket, 'VMADDR_CID_HOST', 2)
from backend import config, server

def tar(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        for name, text in files.items():
            ti = tarfile.TarInfo(name); ti.size = len(text)
            t.addfile(ti, io.BytesIO(text.encode()))
    return base64.b64encode(buf.getvalue()).decode()

def names(b64):
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode='r:gz') as t:
        return {m.name: t.extractfile(m).read().decode() for m in t.getmembers()}

async def ask(spec):
    a, b = socket.socketpair(); a.setblocking(False); b.setblocking(False)
    loop = asyncio.get_running_loop()
    t = asyncio.create_task(server._handle(loop, b))
    await loop.sock_sendall(a, (json.dumps(spec) + '\\n').encode())
    buf = b''
    while True:
        c = await loop.sock_recv(a, 65536)
        if not c: break
        buf += c
    await t
    return [json.loads(x) for x in buf.splitlines()]

root = config.settings.projects_dir
real = tarfile.TarFile.extractall
state = {'full': 0}
def extractall(self, path, *a, **k):
    # a tmpfs that fills up after the first file, `full` times in a row
    if state['full']:
        state['full'] -= 1
        self.extract(self.getmembers()[0], path, filter='data')
        raise OSError(errno.ENOSPC, 'No space left on device')
    return real(self, path, *a, **k)
tarfile.TarFile.extractall = extractall

def prime(files, slug='alpha'):
    return ask({'mode': 'prime', 'active_slug': slug, 'workspace_tar_b64': tar(files)})
def pull(slug='alpha'):
    return ask({'mode': 'pull', 'active_slug': slug})
out = {}
"""


def _script(tmp_path, body):
    text = _run(_pkg(tmp_path), HEAD + "async def main():\n"
                + "\n".join("    " + ln for ln in body.strip().splitlines())
                + "\nasyncio.run(main())\nprint('OUT', json.dumps(out))\n")
    return json.loads(text.split("OUT ", 1)[1])


def test_a_re_prime_that_does_not_fit_is_an_error_and_deletes_nothing(tmp_path):
    out = _script(tmp_path, """
await prime({'a.txt': 'one', 'b.txt': 'two', 'c.txt': 'three'})
state['full'] = 9
out['primed'] = await prime({'a.txt': 'one', 'b.txt': 'two', 'c.txt': 'three'})
state['full'] = 0
out['pulled'] = [names(e['tar_b64']) for e in await pull()]
out['left'] = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
""")
    (ev,) = out["primed"]                       # it used to answer nothing at all
    assert ev["type"] == "primed" and ev["ok"] is False
    assert "No space left" in ev["error"]
    assert out["pulled"] == [{}], "files that did not unpack were reported as deleted"
    assert out["left"] == [], "a half-unpacked copy was left behind"


def test_a_new_copy_that_fits_only_without_the_old_one_still_goes_in(tmp_path):
    """The old copy is worth nothing once the host sends a new one: when both do not
    fit side by side it makes room, so a project over half the space keeps working."""
    out = _script(tmp_path, """
await prime({'a.txt': 'old', 'gone.txt': 'x'})
state['full'] = 1
out['primed'] = await prime({'a.txt': 'new'})
out['tree'] = {p.name: p.read_text() for p in (root / 'alpha').iterdir()}
out['pulled'] = [names(e['tar_b64']) for e in await pull()]
""")
    assert out["primed"][0].get("ok") is not False
    assert out["tree"] == {"a.txt": "new"} and out["pulled"] == [{}]


def test_the_old_copy_stays_until_the_new_one_is_whole(tmp_path):
    out = _script(tmp_path, """
await prime({'a.txt': 'old'})
seen = []
def spy(self, path, *a, **k):
    seen.append((root / 'alpha' / 'a.txt').read_text())
    return real(self, path, *a, **k)
tarfile.TarFile.extractall = spy
await prime({'a.txt': 'new'})
out['during'] = seen
out['after'] = (root / 'alpha' / 'a.txt').read_text()
""")
    assert out == {"during": ["old"], "after": "new"}


def test_a_turn_whose_workspace_does_not_fit_ends_with_the_reason(tmp_path):
    out = _script(tmp_path, """
state['full'] = 9
out['evs'] = await ask({'active_slug': 'alpha', 'workspace_tar_b64': tar({'a.txt': 'x', 'b.txt': 'y'}),
                        'system_prompt': 's', 'history': []})
""")
    assert [e["type"] for e in out["evs"]] == ["workspace"]
    assert out["evs"][0]["ok"] is False and "No space left" in out["evs"][0]["error"]


def test_a_finished_copy_can_be_dropped(tmp_path):
    out = _script(tmp_path, """
await prime({'a.txt': 'x'}, 'alpha@j1.i1')
await prime({'a.txt': 'x'}, 'alpha')
out['drop'] = await ask({'mode': 'drop', 'active_slug': 'alpha@j1.i1'})
out['bad'] = await ask({'mode': 'drop', 'active_slug': '../..'})
out['left'] = sorted(p.name for p in root.iterdir())
out['pulled'] = [names(e['tar_b64']) for e in await pull('alpha@j1.i1')]
""")
    assert out["drop"] == [{"type": "dropped", "ok": True}]
    assert out["bad"][0]["ok"] is False
    assert out["left"] == ["alpha"] and out["pulled"] == [{}]


def test_a_pull_while_a_new_copy_unpacks_never_returns_the_old_edits(tmp_path):
    """The old copy is still there while the new one is extracted. Its write buffer went
    home long ago; handing it over again would put old text over the project's newer."""
    out = _script(tmp_path, """
await prime({'a.txt': 'old'})
st = root / 'alpha' / '.staging'
st.mkdir(); (st / 'a.txt').write_text('an edit from an earlier turn')
out['before'] = [names(e['tar_b64']) for e in await pull()]
seen = []
def spy(self, path, *a, **k):
    seen.append(names(server._pack_staging('alpha')))
    return real(self, path, *a, **k)
tarfile.TarFile.extractall = spy
await prime({'a.txt': 'new'})
out['during'] = seen
""")
    assert out["before"] == [{"a.txt": "an edit from an earlier turn"}]
    assert out["during"] == [{}]
