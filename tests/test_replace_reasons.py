from types import SimpleNamespace

import pytest

from headroom import replace
from headroom.servarr import ServiceError

G = 1024 ** 3
CUTOFF = "Existing file meets cutoff: HDTV-1080p []"


def release(title="Film.2020.1080p.WEB-DL.x265", size=4 * G, resolution=1080,
            reasons=(), guid="one"):
    return {
        "guid": guid, "indexerId": 3, "title": title, "size": size,
        "quality": {"quality": {"name": "WEBDL-%sp" % resolution, "resolution": resolution}},
        "rejected": bool(reasons), "rejections": list(reasons),
        "protocol": "torrent", "seeders": 10,
    }


@pytest.fixture
def env(monkeypatch):
    state = {
        "rows": [], "error": None,
        "movie": {"id": 1, "status": "released", "isAvailable": True},
        "entry": {"id": "movie-1", "title": "Film", "bytes": 8 * G, "quality": "1080p"},
    }

    class FakeRadarr:
        def __init__(self, *args, **kwargs):
            state.setdefault("timeouts", []).append(kwargs.get("timeout"))

        def releases(self, movie_id):
            if state["error"]:
                raise state["error"]
            return state["rows"]

        def movie(self, movie_id):
            return state["movie"]

    monkeypatch.setattr(replace, "Radarr", FakeRadarr)
    monkeypatch.setattr(replace, "_entry", lambda item_id: dict(state["entry"], id=item_id))
    monkeypatch.setattr(replace.library, "source_of", lambda cfg: "live")
    monkeypatch.setattr(replace, "_swap_basis", lambda item_id: {
        "bytes": 8 * G, "resolution": "1080p", "typical_bytes": 2 * G,
    })
    state["cfg"] = SimpleNamespace(radarr_url="http://radarr", radarr_api_key="test")
    return state


def test_older_format_allows_smaller_modern_codec_despite_cutoff(env):
    env["rows"] = [
        release("Film 2160p x265", 1 * G, 2160, [CUTOFF], "4k"),
        release(size=6 * G, reasons=[CUTOFF, "Existing file and the Quality profile does not allow upgrades"]),
        release("Film 1080p x264", 1 * G, reasons=[CUTOFF], guid="h264"),
    ]
    found = replace.search(env["cfg"], "movie-1", efficient=True)
    assert [r["guid"] for r in found["releases"]] == ["one"]
    assert env["timeouts"][0] >= 180
    # Oversized retains its expected-size limit.
    oversized = replace.search(env["cfg"], "movie-1", swap=True)
    assert [r["guid"] for r in oversized["releases"]] == ["h264"]


@pytest.mark.parametrize("reason", [
    "Not enough seeders: 0. Minimum seeders: 1",
    "English is wanted, but found French",
    "Hardcode subs found: Generic Hardcoded Subs",
    "Release is blocklisted",
    "CAM is not wanted in profile",
])
def test_other_rejections_still_block_replacements(env, reason):
    env["rows"] = [release(size=1 * G, reasons=[CUTOFF, reason])]
    assert not replace.search(env["cfg"], "movie-1", efficient=True)["releases"]
    assert not replace.search(env["cfg"], "movie-1", swap=True)["releases"]


def test_older_format_marks_smaller_fallback_when_no_modern_codec(env):
    env["rows"] = [release("Film 1080p x264", size=3 * G, reasons=[CUTOFF])]
    found = replace.search(env["cfg"], "movie-1", efficient=True)
    assert found["releases"][0]["fallback"] is True
    assert "No HEVC or AV1" in found["message"]


@pytest.mark.parametrize("rows,message", [
    ([release(size=9 * G, reasons=[CUTOFF])], "Only larger releases"),
    ([release(size=3 * G, resolution=720)], "No releases at the same resolution"),
    ([], "No releases from indexers"),
])
def test_specific_reasons(env, rows, message):
    env["rows"] = rows
    found = replace.search(env["cfg"], "movie-1", efficient=True)
    assert found["releases"] == []
    assert found["message"] == message


def test_missing_unreleased_and_timeout(env):
    assert replace.search(env["cfg"], "plex-1", efficient=True)["message"].startswith("Not in Radarr")
    env["movie"] = {"id": 1, "status": "announced", "isAvailable": False}
    assert "not released yet" in replace.search(env["cfg"], "movie-1", efficient=True)["message"]
    env["error"] = ServiceError("Radarr", "Radarr returned HTTP 404", status=404)
    assert replace.search(env["cfg"], "movie-1", efficient=True)["message"] == "Not in Radarr"
    env["error"] = ServiceError("Radarr", "Could not reach Radarr: timed out")
    with pytest.raises(replace.ReplaceError, match="Radarr search timed out"):
        replace.search(env["cfg"], "movie-1", efficient=True)


def test_720p_falls_back_to_smaller_1080p_when_profile_rejects_720p(env, monkeypatch):
    env["entry"] = {"id": "movie-1", "title": "The Good, the Bad and the Ugly", "bytes": 8 * G, "quality": "720p"}
    monkeypatch.setattr(replace, "_swap_basis", lambda item_id: {
        "bytes": 8 * G, "resolution": "720p", "typical_bytes": 3 * G,
    })
    env["rows"] = [
        release("Film.1966.720p.BluRay.x265", size=2 * G, resolution=720,
                reasons=["Bluray-720p is not wanted in profile"], guid="rej-720"),
        release("Film.1966.1080p.BluRay.HEVC", size=int(2.5 * G), resolution=1080,
                reasons=["Existing file and the Quality profile does not allow upgrades"], guid="ok-1080"),
        release("Film.1966.2160p.BluRay.x265", size=2 * G, resolution=2160,
                reasons=["Existing file and the Quality profile does not allow upgrades"], guid="too-high-4k"),
    ]
    found_eff = replace.search(env["cfg"], "movie-1", efficient=True)
    assert [r["guid"] for r in found_eff["releases"]] == ["ok-1080"]
    found_swap = replace.search(env["cfg"], "movie-1", swap=True)
    assert [r["guid"] for r in found_swap["releases"]] == ["ok-1080"]


def test_1080p_does_not_downgrade_or_jump_to_4k_when_1080p_rejected(env):
    env["rows"] = [
        release("Film.1080p.x265", size=2 * G, resolution=1080,
                reasons=["Bluray-1080p is not wanted in profile"], guid="rej-1080"),
        release("Film.720p.x265", size=1 * G, resolution=720, reasons=[CUTOFF], guid="down-720"),
        release("Film.2160p.x265", size=2 * G, resolution=2160, reasons=[CUTOFF], guid="up-4k"),
    ]
    assert replace.search(env["cfg"], "movie-1", efficient=True)["releases"] == []
    assert replace.search(env["cfg"], "movie-1", swap=True)["releases"] == []


def test_swap_notify_uses_clean_title_and_activity_url(monkeypatch):
    sent = []
    monkeypatch.setattr(replace.library, "source_of", lambda cfg: "live")
    monkeypatch.setattr(replace.push, "deliver", lambda cfg, store, payload: sent.append(payload))
    cfg = SimpleNamespace(base_url="/headroom")
    replace._notify(cfg, object(), "Film · skipped", "movie-1", title="Swap skipped")
    assert len(sent) == 1
    assert sent[0]["title"] == "Swap skipped"
    assert "Headroom swaps" not in sent[0]["title"]
    assert sent[0]["url"] == "/headroom/activity"
