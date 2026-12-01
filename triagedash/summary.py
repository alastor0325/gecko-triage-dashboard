"""Turns one gecko-triage run's `summary.json` into a dashboard record.

A record holds no email address, because the site is public: a needinfo requestee becomes
a role and their public Bugzilla name and nick, and every string loses its emails in
`parse_summary`. A comment keeps its `@nick` and `:nick` mentions, as Bugzilla shows them.
The page builds the `Name (:nick)` label.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from . import fixtags

_RUN_ID = re.compile(r"local-(\d{8}-\d{6})-[0-9a-f]+$")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def run_started_at(run_id: str) -> str | None:
    """`local-20261014-174025-eb0234` -> `2026-10-14T17:40:25+00:00`. hackbot-runtime
    names a local run by its start time in UTC."""
    m = _RUN_ID.search(run_id)
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=UTC).isoformat()


def scrub(value):
    """Removes emails from every string, at any depth."""
    if isinstance(value, str):
        return EMAIL.sub("[email]", value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


# hackbot-runtime's COMMENT_FOOTER_SEPARATOR (hackbot_runtime.actions.bugzilla); keep in
# step. The trailer after it holds the feedback sentence, which the agent rewrites, and on
# older runs the agent's `gecko-triage · rules …` line, so it is found by these markers.
_TRAILER_SEPARATOR = "\n\n---\n\n"
_TRAILER_MARKERS = ("feedback on this comment", "triage · rules ")


def strip_footer(comment: str | None) -> str | None:
    """Drops the trailer that ends every bot comment."""
    head, sep, tail = (comment or "").rpartition(_TRAILER_SEPARATOR)
    return head if sep and any(m in tail for m in _TRAILER_MARKERS) else comment


def summary_bug_id(summary: dict) -> int | None:
    return (summary.get("findings") or {}).get("bug_id")


def orphan_bugs(logged: list[int], summaries: list[dict]) -> set[int]:
    """Bugs in a round that have a run log but no summary with findings."""
    return set(logged) - {summary_bug_id(s) for s in summaries}


_BRACKETS = re.compile(r"\s*[\[(][^\])]*[\])]")


def clean_real_name(real_name: str | None) -> str | None:
    """`Pat Doe [:pdoe] (PTO)` -> `Pat Doe`: Bugzilla real names often carry the nick and
    notes in brackets. A name that is only the nick is dropped."""
    name = _BRACKETS.sub("", real_name or "").strip()
    return name if name and not name.startswith(":") else None


def update_actions(summary: dict, bug_id: int) -> tuple[dict, list[dict]]:
    """The run's changes to its own bug, merged, and its updates of other bugs."""
    own: dict = {}
    other: list[dict] = []
    for action in summary.get("actions") or []:
        params = action.get("params") or {}
        if action.get("type") != "bugzilla.update_bug":
            continue
        if params.get("bug_id") == bug_id:
            own.update(params.get("changes") or {})
        else:
            other.append(params)
    return own, other


# What a run held for a security group keeps: no finding, only that it ran.
HELD = {
    "comment": None, "asked": [], "issue_type": None, "issue_type_note": None, "fix_tags": None,
    "severity": None, "priority": None, "needinfo": [], "needinfo_cleared": 0,
    "keywords_add": [], "blocks_add": [], "regressed_by_add": [], "see_also_add": [],
    "move_to": None, "resolution": None,
    "dupe_of": None, "other_bugs": [], "title": None, "filed": None,
}  # fmt: skip


def is_security_run(summary: dict) -> bool:
    """Whether the run puts its bug in a security group: its findings name the group, or
    one of its updates adds one."""
    if (summary.get("findings") or {}).get("security_group"):
        return True
    return any(
        (((a.get("params") or {}).get("changes") or {}).get("groups") or {}).get("add")
        for a in summary.get("actions") or []
        if a.get("type") == "bugzilla.update_bug"
    )


def admitted_meta(summary: dict, meta: dict | None) -> dict | None:
    """The bug data a run is ingested with, or None to skip it. A security run needs none,
    so it is kept after its bug is hidden; any other run needs a public bug."""
    if is_security_run(summary):
        return {}
    return meta if meta is not None and is_public(meta) else None


def needinfo_flags(changes: dict) -> list[dict]:
    """The needinfo requests the run sets; a cleared one (status X) is not a request."""
    return [
        f
        for f in changes.get("flags") or []
        if f.get("name") == "needinfo" and f.get("status", "?") == "?"
    ]


def cleared_flags(changes: dict) -> int:
    """How many existing flags the run clears: an entry with the flag's id and status X.
    gecko-triage clears only a needinfo set on the bot, answered by the run's comment."""
    return sum(1 for f in changes.get("flags") or [] if f.get("id") and f.get("status") == "X")


def requestees(summary: dict, bug_id: int) -> set[str]:
    """Every needinfo requestee the run sets on its own bug, so their public names can be
    looked up in one pass."""
    own, _ = update_actions(summary, bug_id)
    return {f["requestee"] for f in needinfo_flags(own) if f.get("requestee")}


def needinfo_entry(requestee: str | None, meta: dict, users: dict[str, dict]) -> dict:
    """Who a needinfo asks: their role on the bug, public real name and bare nick."""
    user = users.get(requestee) or {}
    return {
        "role": needinfo_role(requestee, meta),
        "name": clean_real_name(user.get("real_name")),
        "nick": user.get("nick"),
    }


def needinfo_role(requestee: str | None, meta: dict) -> str:
    if not requestee:
        return "unknown"
    # Bugzilla logins ignore case.
    who = requestee.lower()
    if who == (meta.get("creator") or "").lower():
        return "reporter"
    if who == (meta.get("assigned_to") or "").lower():
        return "assignee"
    return "other"


def _added(changes: dict, field: str) -> list:
    value = changes.get(field)
    return list(value.get("add", [])) if isinstance(value, dict) else []


_SHOW_BUG = re.compile(r"bugzilla\.mozilla\.org/show_bug\.cgi\?id=(\d+)$")


def see_also(values: list) -> list:
    """See-also entries: a Bugzilla bug as its id, any other link as it is."""
    out = []
    for v in values:
        m = _SHOW_BUG.search(str(v))
        out.append(int(v) if str(v).isdigit() else int(m.group(1)) if m else str(v))
    return out


def _move_target(changes: dict, meta: dict) -> str | None:
    if not (changes.get("product") or changes.get("component")):
        return None
    product = changes.get("product") or meta.get("product")
    return f"{product} :: {changes.get('component') or meta.get('component')}"


def parse_summary(
    summary: dict,
    *,
    bug_id: int,
    run_id: str,
    meta: dict,
    users: dict[str, dict],
    source: str,
    team: str | None,
    started_at: str | None = None,
) -> dict:
    """`meta` is the bug's public Bugzilla data: creator, assigned_to, product, component,
    summary, groups, creation_time. `users` maps a requestee email to its public Bugzilla
    name and nick. `bug_id` comes from the caller, since a crashed run has no findings.
    `source` is `daily` for an official daily run and `test` for a test round. `team` is
    the team the run was made for, from the run's input. `started_at` is the run's start
    when its id does not encode it (Hackbot run ids are uuids)."""
    findings = summary.get("findings") or {}
    own, other = update_actions(summary, bug_id)
    other_bugs = [
        {"bug_id": p.get("bug_id"), "blocks_add": _added(p.get("changes") or {}, "blocks")}
        for p in other
    ]
    comments = [
        (a.get("params") or {}).get("text")
        for a in summary.get("actions") or []
        if a.get("type") == "bugzilla.add_comment"
    ]
    comment = comments[-1] if comments else None
    record = {
        "security_hold": False,
        "posted": False,
        "rejected": False,
        "pending_actions": None,
        "outcome": None,
        "posted_at": None,
        "comment_count": None,
        "source": source,
        "run_id": run_id,
        "started_at": started_at or run_started_at(run_id),
        "bug_id": bug_id,
        "title": meta.get("summary"),
        "filed": meta.get("creation_time"),
        "team": team,
        "error": summary.get("status") != "ok" or bool(summary.get("error")),
        "decision": findings.get("decision"),
        "comment": strip_footer(comment),
        "severity": own.get("severity"),
        "priority": own.get("priority"),
        "asked": list(findings.get("asked") or []),
        "agent_version": findings.get("agent_version"),
        "issue_type": findings.get("issue_type"),
        "issue_type_note": scrub(findings.get("issue_type_note")),
        # None when the agent did not check fix tags yet, [] when it found none.
        "fix_tags": fixtags.known(findings["fix_tags"]) if "fix_tags" in findings else None,
        "needinfo": [needinfo_entry(f.get("requestee"), meta, users) for f in needinfo_flags(own)],
        "needinfo_cleared": cleared_flags(own),
        "blocks_add": _added(own, "blocks"),
        "see_also_add": see_also(_added(own, "see_also")),
        "keywords_add": _added(own, "keywords"),
        "regressed_by_add": _added(own, "regressed_by"),
        "move_to": _move_target(own, meta),
        "resolution": own.get("resolution"),
        "dupe_of": own.get("dupe_of"),
        "other_bugs": other_bugs,
    }
    if is_security_run(summary):
        # A security bug: the page lists its number, but keeps no title and nothing the
        # run found.
        record.update(HELD, security_hold=True)
    return scrub(record)


def is_public(meta: dict) -> bool:
    return not meta.get("groups")
