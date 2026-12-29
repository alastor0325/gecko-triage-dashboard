"""Reads public bug data from Bugzilla, anonymously, with a disk cache."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import fixtags, store

FIELDS = "id,creator,assigned_to,product,component,summary,groups,creation_time"
BASE = "https://bugzilla.mozilla.org/rest/bug"
USERS = "https://bugzilla.mozilla.org/rest/user"


def fetch_meta(bug_ids: set[int], cache_dir: Path) -> dict[int, dict]:
    """The public fields of each bug, in one request for the bugs not cached yet.

    A restricted or missing bug is absent from the result; the cache keeps it as `{}`."""
    missing = sorted(b for b in bug_ids if not (cache_dir / f"{b}.json").exists())
    if missing:
        found = {b["id"]: b for b in get_bugs(set(missing), FIELDS)}
        for b in missing:
            store.save(cache_dir / f"{b}.json", found.get(b, {}))
    metas = {b: store.load(cache_dir / f"{b}.json", {}) for b in bug_ids}
    return {b: m for b, m in metas.items() if m}


BUG_CHUNK = 100  # bug ids per request, to keep the URL short


def get_bugs(bug_ids: set[int], fields: str) -> list[dict]:
    """The bugs an anonymous reader can see, with `fields`. A restricted or missing bug is
    left out: Bugzilla answers the same for both."""
    ids = sorted(bug_ids)
    out = []
    for i in range(0, len(ids), BUG_CHUNK):
        chunk = ",".join(map(str, ids[i : i + BUG_CHUNK]))
        url = f"{BASE}?id={chunk}&include_fields={fields}&permissive=1"
        with urllib.request.urlopen(url, timeout=60) as resp:
            out += json.load(resp).get("bugs") or []
    return out


def fetch_visible(bug_ids: set[int]) -> set[int]:
    """The bugs an anonymous reader can see. Not cached: a bug can become restricted at
    any time, and the answer decides what the public page shows."""
    return {b["id"] for b in get_bugs(bug_ids, "id")}


NOBODY = "nobody@mozilla.org"
# A bug with no known state: the Calendar leaves it out.
UNKNOWN_STATE = {
    "open": False,
    "assigned": False,
    "severity": None,
    "component": None,
    "fix_tags": [],
}


def fetch_state(bug_ids: set[int]) -> dict[int, dict]:
    """Whether each bug is open now, whether someone is assigned to it, its severity and
    component now, and which gecko-triage fix tags its whiteboard has. Only a boolean is kept
    for the assignee, never the account. A bug an anonymous reader cannot see counts as
    closed, so the page never lists it."""
    found = {
        b["id"]: {
            "open": b["is_open"],
            "assigned": b["assigned_to"] != NOBODY,
            "severity": b["severity"],
            "component": f"{b['product']} :: {b['component']}",
            "fix_tags": fixtags.posted(b.get("whiteboard")),
        }
        for b in get_bugs(bug_ids, "id,is_open,assigned_to,severity,product,component,whiteboard")
    }
    return {b: found.get(b, UNKNOWN_STATE) for b in bug_ids}


def get_history(bug_id: int) -> list[dict]:
    """Every change of a public bug, oldest first."""
    with urllib.request.urlopen(f"{BASE}/{bug_id}/history", timeout=60) as resp:
        return json.load(resp)["bugs"][0]["history"]


def move_origin(history: list[dict], component: str, run: dict) -> str | None:
    """The `Product :: Component` a bug was in before `run` moved it: the first move to the
    run's target after the run started. An entry names only the fields it changed, so this
    walks back from `component`, where the bug is now."""
    start = datetime.fromisoformat(run["started_at"])
    origin = None
    after = component
    for entry in reversed(history):
        if datetime.fromisoformat(entry["when"]) < start:
            break
        removed = {c["field_name"]: c["removed"] for c in entry["changes"]}
        product, name = after.split(" :: ", 1)
        before = f"{removed.get('product', product)} :: {removed.get('component', name)}"
        if before != after == run["move_to"]:
            origin = before
        after = before
    return origin


HISTORY_WORKERS = 4  # Bugzilla gives the history of one bug per request


def fetch_origins(
    runs: list[dict], state: dict[int, dict], known: dict[str, str]
) -> dict[str, str]:
    """Where each posted move started, by run id. A past move does not change, so only the
    runs not in `known` are read. A bug an anonymous reader cannot see is left out."""
    moves = [r for r in runs if r["move_to"] and r["posted"] and state[r["bug_id"]]["component"]]
    new = [r for r in moves if r["run_id"] not in known]

    def origin(r: dict) -> str | None:
        return move_origin(get_history(r["bug_id"]), state[r["bug_id"]]["component"], r)

    with ThreadPoolExecutor(HISTORY_WORKERS) as pool:
        origins = known | dict(zip((r["run_id"] for r in new), pool.map(origin, new), strict=True))
    return {r["run_id"]: origins[r["run_id"]] for r in moves if origins[r["run_id"]]}


USER_CHUNK = 100  # names per request, to keep the URL short


def _users(names: list[str]) -> dict[str, dict]:
    """The Bugzilla accounts of ``names``, keyed by the lowercase login."""
    query = "&".join(f"names={urllib.parse.quote(e)}" for e in names)
    with urllib.request.urlopen(
        f"{USERS}?{query}&include_fields=name,real_name,nick", timeout=60
    ) as resp:
        return {u["name"].lower(): u for u in json.load(resp).get("users") or []}


def fetch_users(emails: set[str], cache_dir: Path) -> dict[str, dict]:
    """The public Bugzilla real name and nick of each account, fetching only the accounts
    not cached yet. An unknown account maps to empty fields. Bugzilla logins ignore case,
    so the cache keys them in lowercase."""
    path = cache_dir / "users-v2.json"
    cache = store.load(path, {})
    missing = sorted({e.lower() for e in emails} - cache.keys())
    for i in range(0, len(missing), USER_CHUNK):
        chunk = missing[i : i + USER_CHUNK]
        try:
            found = _users(chunk)
        except urllib.error.HTTPError as e:
            # Bugzilla refuses the whole lookup when one name is not an account.
            if e.code != 404:
                raise
            found = {}
            for name in chunk:
                try:
                    found |= _users([name])
                except urllib.error.HTTPError as one:
                    if one.code != 404:
                        raise
        for e in chunk:
            cache[e] = {
                "real_name": found.get(e, {}).get("real_name"),
                "nick": found.get(e, {}).get("nick"),
            }
    if missing:
        store.save(path, cache)
    return {e: cache[e.lower()] for e in emails}
