"""Completed-swap presentation and safe manual imports for blocked replacements."""

import copy
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from headroom import library, replace, safe_import
from headroom.preview import model
from test_live_fixes_2 import G, env, ready  # noqa: F401
import test_swap


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("state,message", [
    ("grabbed", "Grabbed. The smaller file is in the library."),
    ("grabbed", "Grabbed. The smaller file replaced the old one."),
    ("grabbed", "Swapped"),
    ("downloading", "Grabbed. The smaller file is in the library."),
])
def test_status_displays_completed_and_legacy_swaps_with_actual_savings(env, state, message):
    original = env.job(state=state, message=message, new_bytes=5 * G, saved_bytes=16 * G)
    failed = env.job("movie-2", state="failed", message="Download failed")
    result = replace.status(env.cfg, env.store)
    shown = result["jobs"]["movie-1"]
    assert shown["state"] == "grabbed"
    assert shown["done"] is True
    assert shown["saved_bytes"] == 15 * G
    assert shown["message"] == "Swapped · saved 15.0 GB"
    assert result["completed"] == 1
    assert result["jobs"]["movie-2"]["state"] == failed["state"]
    assert result["jobs"]["movie-2"]["message"] == failed["message"]
    assert env.store.replace_jobs()["movie-1"] == original
    # A completed swap must not grab or import another release.
    assert replace.advance_swap(env.cfg, env.store, "movie-1")
    assert not env.grabs and not env.imports and not env.deleted


def test_new_completion_records_saved_space(env):
    env.job("movie-1")
    env.sizes["movie-1"] = 4 * G
    assert replace.advance_swap(env.cfg, env.store, "movie-1")
    job = env.store.replace_jobs()["movie-1"]
    assert job["state"] == "grabbed"
    assert job["new_bytes"] == 4 * G
    assert job["saved_bytes"] == 16 * G
    assert job["message"] == "Swapped · saved 16.0 GB"


@pytest.mark.parametrize("fields", [
    {"state": "downloading", "message": "Waiting for the smaller download"},
    {"state": "failed", "message": "Download failed"},
    {"state": "no_release", "message": "No smaller release"},
    {"state": "queued", "message": "Queued"},
    {"state": "downloading", "message": "Swapped", "import_pending": {"folder": "/downloads/a"}},
    {"state": "grabbed", "message": "The sample keeps the current file"},
])
def test_uncompleted_swaps_remain_candidates(env, fields):
    env.job(**fields)
    jobs = env.store.replace_jobs()
    assert not replace.swap_done(jobs["movie-1"])
    assert replace.completed_job(jobs["movie-1"]) == jobs["movie-1"]
    assert not replace.stale_completed({"id": "movie-1", "bytes": 20 * G}, jobs)


def test_completed_swap_hidden_for_stale_and_new_sizes_but_larger_replacement_returns(env):
    env.job(state="grabbed", message="Swapped", new_bytes=4 * G)
    jobs = env.store.replace_jobs()
    for size in (20 * G, 10 * G, 4 * G, 0):
        assert replace.stale_completed({"id": "movie-1", "bytes": size}, jobs)
    assert not replace.stale_completed({"id": "movie-1", "bytes": 21 * G}, jobs)
    assert not replace.stale_completed({"id": "movie-2", "bytes": 20 * G}, jobs)


def candidate_ids(html):
    ids = []
    for tag in re.findall(r"<li\b[^>]*>", html):
        if "data-swap-candidate" in tag:
            match = re.search(r'\bdata-id="([^"]+)"', tag)
            if match:
                ids.append(match.group(1))
    return ids


def test_completed_swaps_drop_out_of_older_format_and_oversized_pages(tmp_path, monkeypatch):
    client, cfg, store = test_swap._live_client(tmp_path, 9)
    model.set_live(False)
    base = copy.deepcopy(model.page_data("ready"))
    older_template = copy.deepcopy(base["look"]["h264"]["items"][0])
    over_template = copy.deepcopy(base["oversized"][0])
    entries = []
    older = []
    oversized = []
    for ident, kind in (("movie-11", "movie"), ("season-21-1", "season"),
                        ("movie-12", "movie"), ("movie-13", "movie")):
        common = {"id": ident, "kind": kind, "title": "Candidate " + ident, "bytes": 20 * G}
        older.append({**older_template, **common, "saving_bytes": 8 * G})
        oversized.append({**over_template, **common, "savings_bytes": 10 * G})
        if kind == "movie":
            entry = copy.deepcopy(next(e for e in base["entries"] if e["kind"] == "movie"))
            entries.append({**entry, **common, "kept": False})
    base["entries"] = entries
    base["tree"] = {}
    base["chart"] = {}
    base["oversized"] = oversized
    base["look"]["h264"].update(items=older, count=4, bytes=80 * G, saving_bytes=32 * G)
    base["look"]["uhd"].update(items=[], count=0, bytes=0, saving_bytes=0)

    def activate(*args, **kwargs):
        model.set_live(True)
        return "live"

    monkeypatch.setattr(library, "activate", activate)
    monkeypatch.setattr(library, "maybe_ui_refresh", lambda *a, **k: None)
    monkeypatch.setattr(model, "page_data", lambda *a, **k: copy.deepcopy(base))

    def pages():
        result = {}
        for name, path in (("older", "/headroom/reclaim/older"), ("oversized", "/headroom/oversized")):
            response = client.get(path)
            assert response.status_code == 200
            result[name] = response.get_data(as_text=True)
        return result

    def save(ident, **fields):
        store.save_replace_job(ident, {"state": "grabbed", "message": "Swapped",
                                      "current_bytes": 20 * G, "new_bytes": 4 * G,
                                      "background": True, "notified": True, **fields})

    try:
        before = pages()
        for page in before.values():
            assert candidate_ids(page) == ["movie-11", "season-21-1", "movie-12", "movie-13"]

        save("movie-11")
        save("season-21-1", message="Grabbed. The smaller file is in the library.")
        save("movie-12", state="failed", new_bytes=0, message="Download failed")
        after = pages()
        for page in after.values():
            assert candidate_ids(page) == ["movie-13"]
            attempted_panel = page.split('data-swap-panel="attempted"')[1].split('data-swap-panel="ignored"')[0]
            assert "movie-12" in attempted_panel
            assert "Download failed" in attempted_panel
        assert re.search(r"<span data-older-savings>\s*8\.0\s*GB\s*</span>", after["older"])

        with client.application.test_request_context("/headroom/"):
            from headroom import preview
            context = preview._context("overview")
        assert context["summary"]["oversized_count"] == 1
        assert context["summary"]["oversized_bytes"] == 10 * G
        assert context["look"]["h264"]["count"] == 1
        assert context["look"]["h264"]["bytes"] == 20 * G
        assert [r["id"] for r in context["oversized_attempted"]] == ["movie-12"]
        assert [r["id"] for r in context["look"]["h264"]["attempted"]] == ["movie-12"]

        # A later, larger copy is eligible again.
        save("movie-11", current_bytes=10 * G, new_bytes=4 * G)
        again = pages()
        for page in again.values():
            assert candidate_ids(page) == ["movie-11", "movie-13"]
    finally:
        model.clear_runtime()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required to run the page script")
def test_open_page_updates_completed_swap_label_and_removes_candidates():
    source = (ROOT / "headroom/static/preview/preview.js").read_text(encoding="utf-8")
    functions = []
    for name in ("fmtSize", "swapDone", "swappedLabel", "completedCandidate", "renderSwapMark",
                 "syncCompletedSwap", "compactSwapSize", "syncSwapCounts"):
        match = re.search(r"^  function " + name + r"\([^\n]*\) \{\n.*?^  \}", source, re.M | re.S)
        assert match, name
        functions.append(match.group(0))

    busy = re.search(r"^  var swapBusy = .*$", source, re.M)
    assert busy
    functions.insert(0, busy.group(0))
    script = r"""
const assert = require('assert');
const GiB = 1024 ** 3;
function node(attrs = {}) {
  return {
    attrs: Object.assign({}, attrs), hidden: false, children: [], textContent: '', tagName: 'LI',
    classList: {toggle() {}, contains() {return false;}},
    getAttribute(k) {return k in this.attrs ? String(this.attrs[k]) : null;},
    hasAttribute(k) {return k in this.attrs;},
    setAttribute(k, v) {this.attrs[k] = String(v);},
    appendChild(c) {this.children.push(c); this.textContent += c.textContent || '';},
    querySelector() {return null;}
  };
}
const document = {createTextNode(t) {return {textContent: t};}};
const el = (tag, cls, text) => {const n = node(); n.textContent = text || ''; return n;};
let selectors = {};
const $$ = (s, root) => root ? (root.parts && root.parts[s] || []) : (selectors[s] || []);
const $ = (s, root) => $$(s, root)[0] || null;
const setText = () => {};
const Event = class {};
""" + "\n".join(functions) + r"""
const done = {state:'grabbed', message:'Grabbed. The smaller file is in the library.',
              current_bytes:20*GiB, new_bytes:4*GiB, background:true};
const failed = {state:'failed', message:'Download failed', current_bytes:20*GiB};
const active = {state:'downloading', message:'Waiting', current_bytes:20*GiB};
const mark = node();
renderSwapMark(mark, 'movie-1', done);
assert.strictEqual(mark.textContent, 'Swapped · saved 16.0 GB');
assert.strictEqual(mark.getAttribute('data-swap-state'), 'grabbed');

const older = node({'data-id':'movie-1','data-bytes':4*GiB,'data-swap-candidate':'','data-savings':8*GiB});
const oversized = node({'data-id':'movie-1','data-bytes':20*GiB,'data-swap-candidate':'','data-savings':10*GiB});
const remaining = node({'data-id':'movie-2','data-bytes':20*GiB,'data-swap-candidate':'','data-savings':3*GiB});
const busy = node({'data-id':'movie-3','data-bytes':20*GiB,'data-swap-candidate':'','data-savings':2*GiB});
const larger = node({'data-id':'movie-1','data-bytes':25*GiB,'data-swap-candidate':'','data-savings':1*GiB});
let changes = 0;
const checkbox = {checked:true, disabled:false, dispatchEvent(){changes++;}};
older.parts = {'input[data-swap]':[checkbox]};
const libraryRow = node({'data-id':'movie-1','data-bytes':20*GiB});
const size = node();
size.closest = () => libraryRow;
libraryRow.parts = {'[data-size]':[size]};

syncCompletedSwap(older, done);
syncCompletedSwap(oversized, Object.assign({}, done, {state:'downloading'}));
syncCompletedSwap(remaining, failed);
syncCompletedSwap(busy, active);
syncCompletedSwap(larger, done);
syncCompletedSwap(libraryRow, done);
assert.strictEqual(older.hidden, true);
assert.strictEqual(oversized.hidden, true);
assert.strictEqual(remaining.hidden, false);
assert.strictEqual(busy.hidden, false);
assert.strictEqual(larger.hidden, false);
assert.strictEqual(checkbox.checked, false);
assert.strictEqual(checkbox.disabled, true);
assert.strictEqual(changes, 1);
assert.strictEqual(libraryRow.hidden, false);
assert.strictEqual(Number(libraryRow.getAttribute('data-bytes')), 4*GiB);

const olderSavings = node();
const summary = node({'data-swap-summary-kind':'older',
  'data-swap-summary':JSON.stringify([['movie-1',20*GiB,8*GiB],['movie-2',20*GiB,3*GiB]])});
const count = node(), value = node();
summary.parts = {'.row-sub':[count], '.row-value':[value]};
selectors = {
  '.big-item[data-swap-candidate]':[oversized, remaining],
  '[data-older-savings]':[olderSavings],
  '[data-swap-completed]':[older, oversized],
  '[data-swap-candidate]':[older, remaining],
  '[data-swap-summary]':[summary]
};
syncSwapCounts({'movie-1':done, 'movie-2':failed});
assert.strictEqual(olderSavings.textContent.replace(/\u00a0/g,' '), '3.0 GB');
assert.strictEqual(count.textContent, '1 titles · estimate');
assert.strictEqual(value.textContent, '3 GB');
"""
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def blocked(env, tmp_path, monkeypatch):
    lib = tmp_path / "library"
    downloads = tmp_path / "downloads"
    lib.mkdir()
    downloads.mkdir()
    old = lib / "First Film.avi"
    new = lib / "First Film.mkv"
    source = downloads / "First.Film.mkv"
    old.write_bytes(b"original movie contents")
    source.write_bytes(b"smaller movie")
    old_file = {"id": 5, "size": old.stat().st_size, "path": str(old)}
    candidate = {"path": str(source), "size": source.stat().st_size,
                 "quality": {"quality": {"name": "WEBDL-1080p"}},
                 "rejections": [{"reason": "Not an upgrade for existing movie file"}]}
    b = SimpleNamespace(env=env, old=old, new=new, source=source, old_file=old_file,
                        candidate=candidate, lookups=[], submissions=[], command="started",
                        finish=None)
    env.job(current_bytes=old.stat().st_size, release_bytes=source.stat().st_size)
    env.movies[1] = {"path": str(lib), "movieFile": old_file, "sizeOnDisk": old.stat().st_size}
    env.queues["movie-1"] = [
        dict(ready(folder=str(downloads), state="importBlocked"), downloadId="wanted-download")
    ]
    # Radarr initially reports the existing library file rather than the download.
    env.manual[str(downloads)] = [{"path": str(old), "size": old.stat().st_size, "rejections": []}]

    def get(self, path, query=None):
        if path == "/api/v3/manualimport":
            b.lookups.append(query)
            if query.get("downloadId") == "wanted-download":
                return [{"path": str(old), "size": old.stat().st_size}, b.candidate]
            return []
        if path == "/api/v3/moviefile":
            files = [env.movies[1]["movieFile"]]
            if old.exists() and env.movies[1]["movieFile"]["id"] != 5:
                files.append(old_file)
            return files
        if path == "/api/v3/command/42":
            return {"status": b.command}
        if path.startswith("/api/v3/history/"):
            return []
        raise AssertionError("Unexpected request: " + path)

    def submit(self, files):
        assert old.exists()
        b.submissions.append(copy.deepcopy(files))
        return {"id": 42}

    def delete(self, ident):
        assert new.exists() and new.stat().st_size > 0
        env.deleted.append(ident)
        assert ident == 5
        old.unlink()

    def finish(data=b"smaller movie"):
        new.write_bytes(data)
        env.movies[1] = {"path": str(lib), "sizeOnDisk": len(data),
                         "movieFile": {"id": 6, "size": len(data), "path": str(new)}}

    manager = replace.Radarr
    monkeypatch.setattr(manager, "get", get, raising=False)
    monkeypatch.setattr(manager, "manual_import_files", submit)
    monkeypatch.setattr(manager, "delete_movie_file", delete)
    b.finish = finish
    return b


def test_blocked_movie_is_found_by_download_id_and_old_file_waits_for_confirmation(blocked):
    b, env = blocked, blocked.env
    env.queues["movie-2"] = [dict(ready(movie=2, folder=str(b.source.parent)), downloadId="other-movie")]

    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    assert b.lookups
    assert all(q == {"downloadId": "wanted-download", "movieId": 1,
                     "folder": str(b.source.parent), "filterExistingFiles": "false"} for q in b.lookups)
    assert len(b.submissions) == 1
    assert b.submissions[0][0]["path"] == str(b.source)
    assert b.submissions[0][0]["movieId"] == 1
    assert b.submissions[0][0]["downloadId"] == "wanted-download"
    assert b.old.read_bytes() == b"original movie contents"
    assert not env.deleted

    # Polling waits for the same import instead of submitting it again.
    env.queues["movie-1"] = []
    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    assert len(b.submissions) == 1
    assert b.old.exists() and not env.deleted

    b.finish()
    assert replace.advance_swap(env.cfg, env.store, "movie-1")
    assert env.deleted == [5]
    assert not b.old.exists()
    assert b.new.read_bytes() == b"smaller movie"
    job = env.store.replace_jobs()["movie-1"]
    assert job["state"] == "grabbed"
    assert not job.get("import_pending")
    assert job["saved_bytes"] == len(b"original movie contents") - len(b"smaller movie")
    assert job["message"].startswith("Swapped · saved ")


@pytest.mark.parametrize("outcome", ["failed", "aborted", "completed", "empty"])
def test_unconfirmed_manual_import_keeps_original_file(blocked, outcome):
    b, env = blocked, blocked.env
    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    if outcome == "empty":
        b.finish(b"")
        # Report a nonzero library size while the actual file on disk is empty.
        env.movies[1]["movieFile"]["size"] = len(b"smaller movie")
        b.command = "completed"
    else:
        b.command = outcome

    assert not replace.advance_swap(env.cfg, env.store, "movie-1")
    if b.command == "completed":
        job = env.store.replace_jobs()["movie-1"]
        job["import_pending"]["command_finished"] = time.time() - 61
        env.store.save_replace_job("movie-1", job)
        assert not replace.advance_swap(env.cfg, env.store, "movie-1")

    job = env.store.replace_jobs()["movie-1"]
    assert job["state"] == "downloading"
    assert job["safe_import_failures"] == 1
    assert not replace.swap_done(job)
    assert b.old.read_bytes() == b"original movie contents"
    assert not env.deleted


def test_manual_import_mixed_with_other_rejection_keeps_original(blocked):
    b, env = blocked, blocked.env
    b.candidate["rejections"].append({"reason": "Invalid video file"})
    assert replace.advance_swap(env.cfg, env.store, "movie-1")
    job = env.store.replace_jobs()["movie-1"]
    assert job["state"] == "failed"
    assert not b.submissions and not env.deleted
    assert b.old.read_bytes() == b"original movie contents"


def test_download_id_lookup_ignores_other_downloads_and_uses_folder_fallback(blocked):
    b, env = blocked, blocked.env
    folder = str(b.source.parent)
    env.queues["movie-1"] = [
        dict(ready(folder="/downloads/another"), downloadId="unrelated"),
        dict(ready(folder=folder), downloadId="missing-download"),
    ]
    manager = replace.Radarr()
    queries = []

    def get(self, path, query=None):
        assert path == "/api/v3/manualimport"
        queries.append(query)
        if "downloadId" in query:
            return [{"path": str(b.old)}]
        return [b.candidate]

    # Patch through the instance's class so every manager sees the same response.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(replace.Radarr, "get", get)
        _, found = safe_import.movie_candidates(manager, 1, folder, str(b.old.parent))
    assert found == [b.candidate]
    assert queries == [
        {"downloadId": "missing-download", "movieId": 1, "folder": folder, "filterExistingFiles": "false"},
        {"folder": folder, "filterExistingFiles": "false"},
    ]
