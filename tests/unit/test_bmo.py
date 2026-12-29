import io
import json

from triagedash import bmo

from .conftest import make_record


def test_fetch_meta_batches_and_caches(tmp_path, monkeypatch):
    calls = []

    def fake_urlopen(url, timeout):
        calls.append(url)
        return io.StringIO(json.dumps({"bugs": [{"id": 1, "groups": []}]}))

    monkeypatch.setattr(bmo.urllib.request, "urlopen", fake_urlopen)
    assert bmo.fetch_meta({1, 2}, tmp_path) == {1: {"id": 1, "groups": []}}
    assert len(calls) == 1 and "id=1,2&" in calls[0]
    assert bmo.fetch_meta({1, 2}, tmp_path) == {1: {"id": 1, "groups": []}}
    assert len(calls) == 1


def test_fetch_users_batches_and_caches(tmp_path, monkeypatch):
    calls = []

    def fake_urlopen(url, timeout):
        calls.append(url)
        return io.StringIO(
            json.dumps({"users": [{"name": "a@example.com", "real_name": "A", "nick": "a"}]})
        )

    monkeypatch.setattr(bmo.urllib.request, "urlopen", fake_urlopen)
    assert bmo.fetch_users({"a@example.com", "b@example.com"}, tmp_path) == {
        "a@example.com": {"real_name": "A", "nick": "a"},
        "b@example.com": {"real_name": None, "nick": None},
    }
    assert len(calls) == 1 and "names=a%40example.com&names=b%40example.com" in calls[0]
    bmo.fetch_users({"a@example.com", "b@example.com"}, tmp_path)
    assert len(calls) == 1


def test_fetch_users_ignores_the_case_of_a_login(tmp_path, monkeypatch):
    def fake_urlopen(url, timeout):
        return io.StringIO(
            json.dumps({"users": [{"name": "D-Name@Example.com", "real_name": "D", "nick": "d"}]})
        )

    monkeypatch.setattr(bmo.urllib.request, "urlopen", fake_urlopen)
    assert bmo.fetch_users({"d-name@example.com"}, tmp_path) == {
        "d-name@example.com": {"real_name": "D", "nick": "d"}
    }


def test_fetch_users_looks_up_one_by_one_when_a_name_is_unknown(tmp_path, monkeypatch):
    import urllib.error

    def fake_urlopen(url, timeout):
        if "gone%40example.com" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return io.StringIO(
            json.dumps({"users": [{"name": "a@example.com", "real_name": "A", "nick": "a"}]})
        )

    monkeypatch.setattr(bmo.urllib.request, "urlopen", fake_urlopen)
    assert bmo.fetch_users({"a@example.com", "gone@example.com"}, tmp_path) == {
        "a@example.com": {"real_name": "A", "nick": "a"},
        "gone@example.com": {"real_name": None, "nick": None},
    }


def test_fetch_users_splits_into_chunks(tmp_path, monkeypatch):
    calls = []

    def fake_urlopen(url, timeout):
        calls.append(url)
        return io.StringIO(json.dumps({"users": []}))

    monkeypatch.setattr(bmo, "USER_CHUNK", 2)
    monkeypatch.setattr(bmo.urllib.request, "urlopen", fake_urlopen)
    bmo.fetch_users({f"{n}@example.com" for n in "abcde"}, tmp_path)
    assert len(calls) == 3


def test_fetch_state_keeps_two_booleans_and_hides_an_unseen_bug(monkeypatch):
    found = [
        {
            "id": 1,
            "is_open": True,
            "assigned_to": "nobody@mozilla.org",
            "severity": "S2",
            "product": "Core",
            "component": "Audio/Video: Playback",
            "whiteboard": "[gecko-triage:easy-fix] [other]",
        },
        {
            "id": 2,
            "is_open": True,
            "assigned_to": "dev@example.com",
            "severity": "--",
            "product": "Toolkit",
            "component": "Video/Audio Controls",
        },
    ]
    asked = []
    monkeypatch.setattr(bmo, "get_bugs", lambda ids, fields: asked.append(fields) or found)
    out = bmo.fetch_state({1, 2, 3})
    assert {"product", "component"} <= set(asked[0].split(","))
    assert out == {
        1: {
            "open": True,
            "assigned": False,
            "severity": "S2",
            "component": "Core :: Audio/Video: Playback",
            "fix_tags": ["[gecko-triage:easy-fix]"],
        },
        2: {
            "open": True,
            "assigned": True,
            "severity": "--",
            "component": "Toolkit :: Video/Audio Controls",
            "fix_tags": [],
        },
        3: {
            "open": False,
            "assigned": False,
            "severity": None,
            "component": None,
            "fix_tags": [],
        },
    }
    assert "example.com" not in str(out)


def change(when, **fields):
    return {
        "when": when,
        "who": "dev@example.com",
        "changes": [{"field_name": k, "removed": a, "added": b} for k, (a, b) in fields.items()],
    }


HISTORY = [
    change("2026-12-01T10:00:00Z", component=("General", "Web Audio")),
    change("2026-12-02T10:00:00Z", priority=("--", "P2")),
    change(
        "2026-12-03T10:00:00Z", product=("Firefox", "Core"), component=("Untriaged", "Graphics")
    ),
    change("2026-12-04T10:00:00Z", component=("Graphics", "Web Audio")),
    change("2026-12-05T10:00:00Z", component=("Web Audio", "Graphics")),
    change("2026-12-06T10:00:00Z", component=("Graphics", "Web Audio")),
]


def move_run(started_at, move_to="Core :: Web Audio", **over):
    return make_record(**{"started_at": started_at, "move_to": move_to, "posted": True, **over})


def test_move_origin_is_where_the_bug_was_before_the_runs_own_move():
    now = "Core :: Web Audio"
    # The first move to the target after the run started, not an earlier or a later one.
    run = move_run("2026-12-04T09:00:00+00:00")
    assert bmo.move_origin(HISTORY, now, run) == "Core :: Graphics"
    # A move can change the product too.
    run = move_run("2026-12-03T09:00:00+00:00", "Core :: Graphics")
    assert bmo.move_origin(HISTORY, now, run) == "Firefox :: Untriaged"


def test_move_origin_is_none_without_a_matching_move():
    now = "Core :: Web Audio"
    assert bmo.move_origin(HISTORY, now, move_run("2026-12-07T09:00:00+00:00")) is None
    assert bmo.move_origin([], now, move_run("2026-12-01T09:00:00+00:00")) is None


def test_fetch_origins_reads_only_new_posted_moves_of_visible_bugs(monkeypatch):
    asked = []

    def history(bug_id):
        asked.append(bug_id)
        return HISTORY

    monkeypatch.setattr(bmo, "get_history", history)
    at = "2026-12-04T09:00:00+00:00"
    runs = [
        move_run(at, run_id="new", bug_id=1),
        move_run(at, run_id="known", bug_id=2),
        move_run(at, run_id="unposted", bug_id=3, posted=False),
        move_run(at, run_id="hidden", bug_id=4),
        move_run(at, run_id="no-move", bug_id=5, move_to=None),
    ]
    state = {b: {"component": "Core :: Web Audio"} for b in (1, 2, 3, 5)} | {4: bmo.UNKNOWN_STATE}
    known = {"known": "Core :: GMP", "hidden": "Core :: GMP", "gone": "Core :: GMP"}
    out = bmo.fetch_origins(runs, state, known)
    # A hidden bug, and a run that is no longer in the data, lose what was stored.
    assert out == {"known": "Core :: GMP", "new": "Core :: Graphics"}
    assert asked == [1]
    assert "example.com" not in str(out)


def test_get_history_reads_one_bug(monkeypatch):
    def fake_urlopen(url, timeout):
        assert url.endswith("/rest/bug/7/history")
        return io.StringIO(json.dumps({"bugs": [{"id": 7, "history": HISTORY}]}))

    monkeypatch.setattr(bmo.urllib.request, "urlopen", fake_urlopen)
    assert bmo.get_history(7) == HISTORY
