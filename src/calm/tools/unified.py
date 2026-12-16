"""Unified MCP tools for SAP Cloud ALM - Context-optimized resource management.

This module provides consolidated tools that reduce the MCP tool overhead from ~20,000
tokens to ~7,500 tokens, saving 12,500 tokens per agent conversation (15% more context).

Phase 1: Read-only operations (list, get)
Phase 2: Write operations (create, update, delete) - future
Phase 3: Complete migration from legacy tools - future

All existing individual tools remain functional for backwards compatibility.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, Optional

from fastmcp import Context, FastMCP

from src.calm import client, doc_content, http_retry, odata_service
from src.calm.config import TenantNotConfiguredError
from src.calm.dependencies import (TenantChoiceNeeded, ensure_writes_enabled, get_calm_headers,
                                   refuse_if_read_only)
from src.calm.tools.user_resolver import resolve_assignee


def _normalize_tag(t: Any) -> str:
    """Normalize a tag to a comparable 'group:tag' key.

    Accepts a "Group: Tag" string (colon spacing is ignored) or a
    {"group": ..., "tag": ...} dict, so "Scope: Baseline", "Scope:Baseline"
    and {"group": "Scope", "tag": "Baseline"} all compare equal.
    """
    if isinstance(t, dict):
        return f"{str(t.get('group', '')).strip()}:{str(t.get('tag', '')).strip()}".lower()
    s = str(t)
    if ":" in s:
        group, _, tag = s.partition(":")
        return f"{group.strip()}:{tag.strip()}".lower()
    return s.strip().lower()


# Capabilities SAP's Cloud ALM public API does not expose a scope for. The
# underlying endpoints return 403 no matter which scopes the service account is
# granted, because SAP publishes no authorization for them. This is a platform
# limitation, NOT a defect in this MCP server — so we surface a clear, friendly
# explanation instead of letting a raw 403 look like the tool is broken.
_UNAVAILABLE_REASON = {
    "tags": "Listing all of a project's tag definitions and creating a new tag definition "
            "are not exposed by the SAP Cloud ALM public API. Note: assigning existing tags "
            "to a task DOES work (via resource='task_tags') — only reading the full tag list "
            "and creating new tag definitions are unavailable.",
    "project_users": "Listing a project's members/users is not exposed by the SAP Cloud ALM public API.",
    "customization": "Reading project customization settings is not exposed by the SAP Cloud ALM public API.",
}


def _is_not_authorized(exc: Exception) -> bool:
    """True when a client RuntimeError reflects a missing-authorization status
    (403/401) or an unprovisioned endpoint (404) — i.e. the capability isn't
    reachable for this account, as opposed to a transient server/network fault
    we should surface normally."""
    msg = str(exc)
    return any(code in msg for code in ("HTTP 403", "HTTP 401", "HTTP 404"))


# data keys tasks list understands; anything else is refused, never ignored: an
# ignored filter silently returns the whole project (thousands of rows).
_TASK_LIST_OPTIONS = ("tag", "timebox", "team", "search", "top", "fields", "summarize_by", "filter",
                      "assignee", "status", "priority", "overdue", "due_before", "due_after",
                      "due_from", "due_to", "as_of", "skip", "include_obsolete", "done",
                      "changed_since", "relations", "completed_on")
_TASK_LIST_ALIASES = {"query": "search", "title": "search", "limit": "top", "sprint": "timebox",
                      "where": "filter", "filters": "filter", "responsible": "assignee",
                      "assigned_to": "assignee", "assignee_name": "assignee", "owner": "assignee",
                      "person": "assignee", "processor": "assignee", "is_overdue": "overdue",
                      "offset": "skip", "show_obsolete": "include_obsolete", "finished": "done",
                      "completed": "done", "is_done": "done", "modified_since": "changed_since",
                      "updated_since": "changed_since", "changed_after": "changed_since",
                      "with_relations": "relations", "include_relations": "relations",
                      "dependencies": "relations", "predecessors": "relations",
                      "completion_date": "completed_on", "actual_completion": "completed_on",
                      "actual_completion_date": "completed_on"}
# Shortcuts for the most asked-for fields of data.filter.
_TASK_FILTER_SHORTCUTS = {"assignee": "AssigneeName", "status": "Status", "priority": "Priority"}
_DUE_KEYS = ("due_before", "due_after", "due_from", "due_to")
TASK_SEARCH_DEFAULT_TOP = 25
TASK_RELATIONS_PAGE = 100  # relations=true: rows per page by default (one read per task)


def _task_list_options(d: dict, project_id: str | None, task_type: str | None):
    """Validate tasks-list ``data`` -> (options, project_id, task_type)."""
    opts: dict = {}
    unknown = []
    for key, value in d.items():
        if value is None:
            continue
        if key in ("project_id", "task_type"):  # top-level arguments, passed in data
            current = project_id if key == "project_id" else task_type
            if current and str(current) != str(value):
                raise ValueError(f"data.{key} ({value!r}) differs from the {key} argument ({current!r})")
            if key == "project_id":
                project_id = value
            else:
                task_type = value
            continue
        flat = str(key).strip().lower().replace(" ", "_")
        name = _TASK_LIST_ALIASES.get(flat, flat)
        if name not in _TASK_LIST_OPTIONS:
            unknown.append(key)
        elif name in opts and opts[name] != value:
            raise ValueError(f"data has both '{name}' and its alias '{key}' with different values")
        else:
            opts[name] = value
    if unknown:
        raise ValueError(
            f"tasks list does not support data key(s) {unknown}. Supported: tag, timebox, "
            "team, assignee, status, priority, overdue, due_before, due_after, due_from, due_to, "
            "as_of, filter ({field: value} on any task field), search (text matched against "
            "title / ID / display ID / external ID, best matches first — use it for lookups and "
            "duplicate checks), top (max rows to return), fields (row fields to return), "
            "summarize_by, changed_since (YYYY-MM-DD: changed or created on or after that day), "
            "relations (true: each row gets its Predecessors / Successors), completed_on (true: each "
            "row gets CALM's Actual Completion Date, from yesterday's analytics snapshot). Pass the task type as "
            "the task_type argument."
        )
    where = opts.pop("filter", None) or {}
    if not isinstance(where, dict):
        raise ValueError("filter must be an object: {field: value or [values]}, e.g. "
                         "{\"Status\": [\"Open\", \"Blocked\"], \"Priority\": \"High\"}")
    where = {client.task_filter_field(k): v for k, v in where.items()}
    for short, field in _TASK_FILTER_SHORTCUTS.items():
        if short in opts:
            value = opts.pop(short)
            if field in where and where[field] != value:
                raise ValueError(f"data has both '{short}' and filter.{field} with different values")
            where[field] = value
    if where:
        opts["where"] = where
    for key in ("overdue", "include_obsolete", "done", "relations", "completed_on"):
        if key in opts:
            flag = opts[key]
            flag = {"true": True, "yes": True, "false": False, "no": False}.get(str(flag).strip().lower(), flag)
            if not isinstance(flag, bool):
                raise ValueError(f"{key} must be true or false (got {opts[key]!r})")
            opts[key] = flag
    if "as_of" in opts and "overdue" not in opts:
        raise ValueError("as_of is the day overdue is judged on — pass it with overdue")
    for key in (*_DUE_KEYS, "as_of", "changed_since"):
        if key in opts:
            opts[key] = client.api_date(opts[key], key)
    if "top" in opts:
        top = opts["top"]
        if isinstance(top, float) and top.is_integer():
            top = int(top)
        if isinstance(top, str) and top.strip().isdigit():
            top = int(top)
        if isinstance(top, bool) or not isinstance(top, int) or top < 1:
            raise ValueError(f"top must be a whole number of at least 1 (got {opts['top']!r})")
        opts["top"] = top
    if "search" in opts:
        search = opts["search"]
        if isinstance(search, bool) or not isinstance(search, (str, int, float)) or not str(search).strip():
            raise ValueError("search must be non-empty text (a title, or part of one, or an ID)")
        opts["search"] = " ".join(str(search).split())
    return opts, project_id, task_type


_ID_FIELDS = ("ID", "Display ID", "External ID", "External ID (FRICEF)", "Code", "Role ID", "Email")
_NAME_FIELDS = ("Name", "Title", "Full Name", "Role Name")


def _pick_one(resource: str, rows: Any, ident: Any) -> Any:
    """``get`` for resources whose API only lists: the one row whose ID / display
    ID / external ID — or, failing that, exact name or title — is ``ident``
    (case and spacing ignored). A structured "unavailable" answer passes through."""
    if isinstance(rows, dict):
        return rows
    want = " ".join(str(ident or "").split()).lower()
    if not want:
        raise ValueError("resource_id is required for get: the item's ID, display ID or name")
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    for fields in (_ID_FIELDS, _NAME_FIELDS):
        hits = [r for r in rows
                if any(" ".join(str(r.get(f) or "").split()).lower() == want for f in fields)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise client.Ambiguous(
                f"{len(hits)} {resource} match '{ident}': "
                + ", ".join(f"{h.get('ID')} ({h.get('Name') or h.get('Title')})" for h in hits[:10])
                + " — pass the ID.",
                hits[:10],
            )
    names = sorted({str(r.get(f)).strip() for r in rows for f in _NAME_FIELDS if r.get(f)})[:10]
    raise client.NotFound(
        f"No {resource} with ID, display ID or name '{ident}'"
        + (f". Some that exist: {names}" if names else " (the list is empty)")
        + "."
    )


# --------------------------------------------------------------------------- #
# Input normalisation: agents send IDs and payloads in several reasonable
# shapes; accept them instead of failing (all lookups reuse reads already made).
# --------------------------------------------------------------------------- #

def parse_data(data: Any) -> dict:
    """``data`` as a dict: a JSON object, or that object sent as JSON text."""
    if data is None or data == "":
        return {}
    if isinstance(data, dict):
        return data
    if isinstance(data, str):
        try:
            parsed = json.loads(data)
        except ValueError:
            raise ValueError(
                'data must be a JSON object, e.g. {"title": "..."} — the text sent is not valid JSON'
            ) from None
        if parsed is None:
            return {}
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f'data must be a JSON object, e.g. {{"title": "..."}} (got {type(data).__name__})')


def resolve_project_id(project_id: Any, h: Any) -> Any:
    """A project ID as given, or the ID of the project the agent named.

    CALM project IDs are UUIDs, so anything else is looked up in the project
    list: exact ID, then exact name, then a name that uniquely contains the text
    (case and spacing ignored). If the list can't be read, the value passes
    through unchanged and SAP answers as before.
    """
    if not project_id or not isinstance(project_id, str):
        return project_id
    pid = project_id.strip()
    if client._UUID_RE.match(pid):
        return pid
    try:
        projects = [p for p in client.get_projects(h.token, h.base_url) if isinstance(p, dict)]
    except Exception:  # noqa: BLE001 — can't check: let SAP answer as before
        return pid
    norm = lambda v: " ".join(str(v or "").split()).lower()  # noqa: E731
    want = norm(pid)
    for field in ("ID", "Name"):
        hits = [p for p in projects if norm(p.get(field)) == want]
        if len(hits) == 1:
            return hits[0]["ID"]
    hits = [p for p in projects if want and want in norm(p.get("Name"))]
    if len(hits) == 1:
        return hits[0]["ID"]
    if len(hits) > 1:
        raise client.Ambiguous(
            f"project '{project_id}' matches {len(hits)} projects: "
            + "; ".join(f"{p.get('Name')} ({p.get('ID')})" for p in hits[:10])
            + " — pass the project's ID or full name.",
            hits[:10],
        )
    names = sorted(str(p.get("Name")) for p in projects if p.get("Name"))[:20]
    raise client.NotFound(f"No project with ID or name '{project_id}'. Projects: {names}")


# Kept separate so the unit-test suite can make project IDs pass through.
_resolve_project_id = resolve_project_id


# What CALM shows as an item's ID in the UI: "3-60729" (task), "8-1-1380" (test case).
_DISPLAY_ID = re.compile(r"^\d+(?:-\d+)+$")


def _task_uuid(ident: Any, project_id: Any, h: Any, required: bool = True) -> Any:
    """The task / requirement UUID for a display ID such as "3-60729" (looked up
    in the project); any other value is passed through unchanged. Without a
    project a display ID can't be looked up: ``required`` IDs then get a clear
    error, others pass through as before."""
    text = str(ident or "").strip()
    if not _DISPLAY_ID.match(text) or (not project_id and not required):
        return ident
    return client.get_task(h.token, text, h.base_url, project_id=project_id)["ID"]


def _test_case_uuid(ident: Any, h: Any) -> Any:
    """The test case UUID for a display ID such as "8-1-1380"; any other value
    is passed through unchanged."""
    text = str(ident or "").strip()
    if not _DISPLAY_ID.match(text):
        return ident
    return client.get_test_case(h.token, text, h.base_url)["ID"]


# Write calls whose resource_id (or data.task_id) is a task / requirement.
_TASK_ID_CALLS = {
    ("tasks", "update"), ("tasks", "delete"), ("requirements", "update"),
    ("requirements", "delete"), ("task_comments", "create"), ("task_relations", "create"),
    ("task_tags", "create"), ("task_tags", "update"),
}
# Write calls whose resource_id (or data.test_case_id) is a test case.
_TEST_CASE_ID_CALLS = {("test_cases", "update"), ("test_cases", "delete"), ("test_case_links", "create")}


# --------------------------------------------------------------------------- #
# Task / requirement writes: agents name the same field several ways. Map each
# to the one name the code uses, resolve sprint / team / scope names to the IDs
# the API needs, and report — never silently drop — anything not written.
# --------------------------------------------------------------------------- #

_TASK_WRITE_FIELDS = frozenset((
    "title", "task_type", "status", "start_date", "due_date", "assignee_id", "description",
    "priority_id", "external_id", "parent_id", "obsolete", "sub_status", "extra_fields",
    "project_id", "timebox", "team", "scope", "approval_state",
))
_TASK_FIELD_ALIASES = {
    "name": "title", "type": "task_type", "tasktype": "task_type",
    "duedate": "due_date", "due": "due_date", "plannedcompletion": "due_date",
    "plannedcompletiondate": "due_date", "startdate": "start_date",
    "externalid": "external_id", "parentid": "parent_id", "parent": "parent_id",
    "priority": "priority_id", "priorityid": "priority_id",
    "assignee": "assignee_id", "assigneeid": "assignee_id", "assigneeemail": "assignee_id",
    "assignedto": "assignee_id", "responsible": "assignee_id", "owner": "assignee_id",
    "substatus": "sub_status", "projectid": "project_id",
    "sprint": "timebox", "timeboxid": "timebox", "timeboxname": "timebox",
    "responsibleteam": "team", "responsibleteamid": "team", "teamid": "team",
    "scopeid": "scope",
    "approvalstate": "approval_state", "approvalstatus": "approval_state", "approval": "approval_state",
}
# Other documented Tasks API fields, written as sent (camelCase) when given at
# the top level of data instead of inside extra_fields.
_TASK_API_FIELDS = frozenset(
    ("storyPoints", "effort", "workstream", "involvedParties", "classificationId")
    + tuple(f"customField{i}" for i in range(1, 21))
)
_NOT_WRITTEN_HINT = {
    "tag": "set tags with resource='task_tags', operation='update', data={'tags': [...]}",
    "comment": "add comments with resource='task_comments', operation='create'",
}
_NO_ASSIGNEE = frozenset(("", "unassigned", "none", "null", "nobody", "n/a", "tbd"))


def _field_key(key: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(key)).lower()


def _task_write_data(d: dict) -> tuple[dict, dict]:
    """Task / requirement write ``data`` with every field under the name the code
    uses -> (data, not_written). ``not_written`` maps each key that can't be written
    to the reason; a key given twice with different values is refused."""
    out: dict[str, Any] = {}
    extra = dict(d.get("extra_fields") or {})
    not_written: dict[str, str] = {}
    for key, value in d.items():
        if key == "extra_fields":
            continue
        name = key if key in _TASK_WRITE_FIELDS else _TASK_FIELD_ALIASES.get(_field_key(key))
        if name is None and client._camel(key) in _TASK_API_FIELDS:
            extra.setdefault(client._camel(key), value)
            continue
        if name is None:
            word = _field_key(key)
            hint = _NOT_WRITTEN_HINT.get(word) or _NOT_WRITTEN_HINT.get(word.rstrip("s"))
            not_written[key] = hint or (
                "not a task field this tool writes — supported: title, description, status, "
                "priority, due_date, start_date, assignee, external_id, parent_id, timebox "
                "(sprint), team, scope, approval_state, task_type, sub_status, obsolete; any other CALM task "
                "field goes in extra_fields under its API name")
            continue
        if name in out and out[name] != value and value is not None:
            raise ValueError(f"data gives {name} twice with different values ({out[name]!r} and {value!r})")
        if value is not None or name not in out:
            out[name] = value
    if extra:
        out["extra_fields"] = extra
    return out, not_written


def _task_project(task_id: Any, h: Any) -> Any:
    """The project a task (by UUID) belongs to, or None if it can't be read."""
    return _task_raw(task_id, h).get("projectId") or None


def _project_item_id(kind: str, value: Any, rows: list) -> Any:
    """The ID of the project's sprint / team / scope named (or identified) by
    ``value`` — exact ID or name, case and spacing ignored. Never guessed."""
    if client._UUID_RE.match(str(value).strip()):
        return str(value).strip()
    want = " ".join(str(value).split()).lower()
    hits = [r for r in rows if isinstance(r, dict) and " ".join(str(r.get("Name") or "").split()).lower() == want]
    if len(hits) == 1:
        return hits[0]["ID"]
    names = sorted({str(r.get("Name")) for r in rows if isinstance(r, dict) and r.get("Name")})
    if hits:
        raise ValueError(f"{len(hits)} {kind}s in this project are named '{value}' — pass its ID: "
                         + ", ".join(str(r["ID"]) for r in hits[:10]))
    raise ValueError(f"No {kind} named '{value}' in this project. {kind.capitalize()}s: {names[:40]}")


def _resolve_task_refs(d: dict, project_id: Any, h: Any, not_written: dict) -> dict:
    """Sprint / team / scope given by name or ID -> the IDs in extra_fields. One
    that isn't in the project goes to ``not_written`` with the real names — it
    never blocks the rest of the write."""
    wanted = {k: d[k] for k in ("timebox", "team", "scope") if d.get(k) not in (None, "")}
    if not wanted:
        return {k: v for k, v in d.items() if k not in ("timebox", "team", "scope")}
    if not project_id:
        for key in wanted:
            not_written[key] = "the item's project couldn't be read, so this name couldn't be looked up"
        return {k: v for k, v in d.items() if k not in ("timebox", "team", "scope")}
    lookups = {
        "timebox": ("sprint (timebox)", "timeboxId", lambda: client.get_timeboxes(project_id, h.token, h.base_url)),
        "team": ("team", "responsibleTeamId", lambda: client.get_project_teams(project_id, h.token, h.base_url)),
        "scope": ("scope", "scopeId", lambda: [s for s in client.get_scopes(h.token, h.base_url)
                                               if s.get("Project ID") == project_id]),
    }
    extra = dict(d.get("extra_fields") or {})
    for key, value in wanted.items():
        kind, api_field, read = lookups[key]
        try:
            rows = [] if client._UUID_RE.match(str(value).strip()) else read()
            extra[api_field] = _project_item_id(kind, value, rows)
        except (ValueError, RuntimeError) as exc:
            not_written[key] = f"not set: {exc}"
    out = {k: v for k, v in d.items() if k not in ("timebox", "team", "scope")}
    if extra:
        out["extra_fields"] = extra
    return out


# Field -> the check CALM's value must pass (status needs the item's type).
_VALUE_CHECKS = {
    "priority_id": client.resolve_priority,
    "approval_state": client.resolve_approval_state,
    "start_date": lambda v: client.api_date(v, "start_date"),
    "due_date": lambda v: client.api_date(v, "due_date"),
}


def _checked_values(d: dict, type_code: Any, not_written: dict) -> dict:
    """The task fields whose value CALM can take; any other value goes to
    ``not_written`` with the valid ones, so it never blocks the write."""
    out = dict(d)
    for key, check in _VALUE_CHECKS.items():
        if out.get(key) in (None, ""):
            continue
        try:
            checked = check(out[key])
        except ValueError as exc:
            not_written[key] = f"not set: {exc}"
            out.pop(key)
            continue
        if key.endswith("_date"):
            out[key] = checked  # sent as the plain date the API takes
    if out.get("status") not in (None, "") and type_code:
        try:
            client.resolve_status_code(out["status"], type_code)
        except ValueError as exc:
            not_written["status"] = f"not set: {exc}"
            out.pop("status")
    return out


def _assignee(value: Any, project_id: Any, h: Any) -> Any:
    """The Responsible to send: an email / name resolved to the project member's
    user ID (CALM refuses an email); unchanged when no single member matches."""
    if not project_id:
        return value
    return resolve_assignee(user_identifier=str(value), project_id=project_id,
                            token=h.token, base_url=h.base_url)


def _task_extra(d: dict, updating: bool = False) -> dict | None:
    """extra_fields for a task write: sub_status as subStatus, approval_state as
    approvalState, and on an update a sub-task's parent (create takes it as its
    own argument)."""
    extra = dict(d.get("extra_fields") or {})
    if d.get("sub_status") is not None:
        extra["subStatus"] = d["sub_status"]
    if d.get("approval_state") is not None:
        extra["approvalState"] = d["approval_state"]
    if updating and d.get("parent_id"):
        extra["parentId"] = d["parent_id"]
    return extra or None


def _task_raw(task_id: Any, h: Any) -> dict:
    """The task as the API stores it (by UUID), or {} if it can't be read."""
    if not task_id or not client._UUID_RE.match(str(task_id)):
        return {}
    try:
        raw = client._get(f"{client._base_url(h.base_url)}/api/calm-tasks/v1/tasks/{task_id}", h.token)
    except Exception:  # noqa: BLE001 — callers fall back to what they were given
        return {}
    return raw if isinstance(raw, dict) else {}


# SAP's answer when the Responsible isn't a member of the project it can assign.
_ASSIGNEE_REFUSED = re.compile(r"processor|assignee", re.I)


def _save_task(write, kwargs: dict, not_written: dict, asked: Any) -> Any:
    """Write a task. If SAP refuses only the Responsible (someone who isn't a
    member of the project, or no CALM user at all), save the item without one
    and say so — a person that can't be assigned never blocks the write."""
    try:
        return write(**kwargs)
    except http_retry.WriteUnconfirmed:
        raise
    except RuntimeError as exc:
        text = str(exc)
        if not (kwargs.get("assignee_id") and "HTTP 400" in text and _ASSIGNEE_REFUSED.search(text)):
            raise
    note = (f"'{asked}' can't be made Responsible here — CALM only accepts members of this "
            "project (SAP: invalid processor ID), and its API can't add members. Saved without "
            "a Responsible; name the person in the attribution comment / description instead.")
    try:
        result = write(**{**kwargs, "assignee_id": None})
    except ValueError as exc:
        if "No fields to update" in str(exc):
            raise ValueError(note.split(" Saved without")[0] + " Nothing else was asked, so nothing was changed.") from None
        raise
    not_written["assignee"] = note
    return result


def _keep_dates(result: Any, kwargs: dict, h: Any, user_email: Any, not_written: dict) -> Any:
    """Make the dates sent stick. SAP re-derives a user story's due date when one
    write also changes its sprint (live: sprint + due date together -> no due
    date), so a date SAP didn't keep is sent again on its own, once (setting a
    date is idempotent). Still not kept -> reported, never shown as saved."""
    if not isinstance(result, dict) or not result.get("ID"):
        return result
    again_args = {}
    for arg, field in (("due_date", "DueDate"), ("start_date", "StartDate")):
        sent = kwargs.get(arg)
        if sent in (None, "") or field not in result:
            continue
        try:
            sent = client.api_date(sent, arg)
        except ValueError:
            continue
        if result.get(field) != sent:
            again_args[arg] = sent
    if not again_args:
        return result
    try:
        again = client.update_task(h.token, result["ID"], base_url=h.base_url, user_email=user_email,
                                   **again_args)
    except Exception as exc:  # noqa: BLE001 — the item is saved; report, don't fail
        for arg in again_args:
            not_written[arg] = f"saved, but SAP did not keep this date and sending it again failed ({exc})"
        return result
    fields = {"due_date": "DueDate", "start_date": "StartDate"}
    for arg, sent in again_args.items():
        if not isinstance(again, dict) or again.get(fields[arg]) != sent:
            not_written[arg] = ("SAP did not keep this date (it re-derives dates from the sprint); "
                                "set it again on its own")
    return {**result, **again} if isinstance(again, dict) else result


def _link_under(result: Any, parent_id: Any, h: Any, user_email: Any, not_written: dict) -> Any:
    """Link an item under its parent the way CALM does for anything but a
    sub-task: a relation on the parent (a requirement's user stories and tasks).
    The item is already saved, so a failure here is reported, never raised."""
    child = result.get("ID") if isinstance(result, dict) else None
    how = ("link it with calm_resource(resource='task_relations', operation='create', "
           f"resource_id='{parent_id}', data={{'relation_task_id': '<the item ID>'}})")
    if not child:
        not_written["parent_id"] = f"saved, but its ID wasn't returned so it wasn't linked — {how}"
        return result
    try:
        existing = client._get(f"{client._base_url(h.base_url)}/api/calm-tasks/v1/tasks/{parent_id}/relations",
                               h.token)
        if not any(isinstance(r, dict) and r.get("relationTaskId") == child for r in existing or []):
            client.create_task_relation(h.token, parent_id, child, "0", base_url=h.base_url, user_email=user_email)
    except Exception as exc:  # noqa: BLE001 — the item exists; report, don't fail
        not_written["parent_id"] = f"saved, but linking it under {parent_id} failed ({exc}) — {how}"
        return result
    return {**result, "Linked Under": parent_id}


def _with_not_written(result: Any, not_written: dict) -> Any:
    """Add what was left out of a write to its result, so nothing goes missing silently."""
    if not not_written or not isinstance(result, dict):
        return result
    return {**result, "Not Written": not_written}


_COMMENT_TEXT_KEYS = ("text", "content", "comment", "body", "message", "note")


def _person_name(email: str) -> str:
    """jane.doe@x.com -> Jane Doe; anything else as given."""
    who = str(email).strip()
    parts = re.split(r"[._\-]+", who.split("@")[0])
    if "@" in who and len(parts) >= 2 and all(p.isalpha() for p in parts):
        who = " ".join(p.capitalize() for p in parts)
    return who


# Keys an update can carry that are not task fields (popped before the write).
_UNCHANGED_KEYS = ("if_unchanged_since", "expected_last_changed", "last_changed_as_read")
_APPROVER_KEYS = ("approved_by", "approver")
BATCH_MAX = 100
_NOT_FIELDS = {"token", "task_id", "base_url", "user_email", "project_id"}


def _change_note(verb: str, kwargs: dict, who: str, approver: Any) -> str:
    """The comment that records who made a change through the agent (and who approved it)."""
    fields = [k for k, v in kwargs.items() if v is not None and k not in _NOT_FIELDS and k != "extra_fields"]
    fields += list((kwargs.get("extra_fields") or {}).keys())
    # Live 2026-12-14: a priority change read "priority_id"; people know the field, not the key.
    fields = list(dict.fromkeys(f.removesuffix("_id") for f in fields))
    line = f"{verb} via AI agent by {_person_name(who)}"
    if approver not in (None, ""):
        line += f", approved by {approver}"
    return line + (f" — fields: {', '.join(fields)}" if fields else "")


def _post_note(h: Any, task_id: Any, text: str, acting_email: str | None) -> str | None:
    """Record on the task who did something through the agent: on a service-key connection
    CALM's history shows "API". Returns the note, "not added: <why>", or None when no note
    is due (the person's own sign-in is recorded by CALM itself, no known person, or
    CALM_CHANGE_NOTES is off)."""
    if (h.signed_in_user or not acting_email or not task_id
            or os.getenv("CALM_CHANGE_NOTES", "true").strip().lower() in ("false", "0", "no", "off")):
        return None
    try:
        client.create_task_comment(token=h.token, task_id=task_id, text=text,
                                   base_url=h.base_url, user_email=acting_email)
    except Exception as exc:  # noqa: BLE001 — the action itself is done
        return f"not added: {str(exc)[:200]}"
    return text


def _no_task_note(acting_email: str | None) -> str | None:
    """A delete given only the link's / comment's own ID: no task to note it on."""
    return ("not added: pass data.task_id (the task it was on) to record who removed it on the task"
            if acting_email else None)


def _with_note(result: Any, note: str | None) -> Any:
    if note is None:
        return result
    return {**result, "Change Note": note} if isinstance(result, dict) else {"Result": result, "Change Note": note}


def _check_unchanged(task_id: str, expected: Any, h: Any) -> None:
    """Refuse a write when the task changed after the caller read it. Can't read it: refuse too."""
    try:
        raw = client._get(f"{client._base_url(h.base_url)}/api/calm-tasks/v1/tasks/{task_id}", h.token)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Not written: could not check whether the task changed since it was read ({exc}).") from exc
    current = (raw or {}).get("lastChangedTimestamp") if isinstance(raw, dict) else None
    want = None if expected in (None, "", "none", "None") else str(expected).strip()
    if (current or None) != want:
        raise ValueError(
            f"Not written: the task was changed at {current or 'creation'} after it was read "
            f"(Last Changed then: {want or 'never'}). Read it again, check the change, and retry with "
            "the new Last Changed as if_unchanged_since.")


def _added_by(text: str | None, signed_in_user: str | None, acting_email: str | None,
              verb: str = "Added") -> str | None:
    """A comment names the person using the agent when CALM can't: on a service-key
    connection CALM shows the author as "API". With the person's own sign-in
    (OAuth) CALM shows them as the author already, so nothing is added."""
    if text is None or signed_in_user or not acting_email:
        return text
    who = str(acting_email).strip()
    parts = re.split(r"[._\-]+", who.split("@")[0])
    if "@" in who and len(parts) >= 2 and all(p.isalpha() for p in parts):
        who = " ".join(p.capitalize() for p in parts)  # jane.doe@x.com -> Jane Doe
    line = f"{verb} by {who} via AI agent"
    said = str(text).lower()
    if who.lower() in said or str(acting_email).strip().lower() in said:
        return text  # already names the person (e.g. the agent's own attribution comment)
    return f"{text}<p>{line}</p>" if re.search(r"<[a-zA-Z][^>]*>", str(text)) else f"{text}\n\n{line}"
# Documents: where the body comes from, what to link it to, and the file to attach.
_DOC_BODY_KEYS = ("content", "text", "body", "markdown", "html")
_DOC_TASK_KEYS = ("requirement", "requirements", "task", "tasks", "user_story", "user_stories",
                  "link_to", "linked_tasks")
_DOC_LINK_KEYS = _DOC_TASK_KEYS + ("solution_process", "solution_processes", "url", "source_url",
                                   "reference_url", "link_url")
_DOC_KEYS = frozenset(_DOC_BODY_KEYS + _DOC_LINK_KEYS + ("file_path", "file_base64", "file_name",
                                                         "attach_file", "url_name"))


def _doc_values(special: dict, keys: tuple) -> list:
    """Every value given under any of ``keys`` (one value or a list)."""
    out: list = []
    for k in keys:
        v = special.get(k)
        out += [x for x in (v if isinstance(v, list) else [v]) if x not in (None, "")]
    return out
# SAP's Test Management API can't change a test case's tags (verified live:
# create / update ignore them, tag writes answer 405; $metadata marks
# TagAssignments read-only). Say so instead of dropping them silently.
_TEST_CASE_TAG_KEYS = ("tags", "tag", "add_tags", "remove_tags", "toTagAssignments", "tag_assignments", "labels")
_TEST_CASE_TAGS_NOTE = ("Test-case tags can't be added or removed through SAP Cloud ALM's API — it ignores "
                        "them on create / update and refuses tag writes. Change them in the SAP Cloud ALM "
                        "UI (open the test case, edit its tags, save). Reading and filtering test cases "
                        "by tag works.")
_TEST_CASE_ID = re.compile(r"^\d+-\d+-\d+$")  # "8-1-1575": a test case, not a task


def _test_case_tags_unavailable(operation: str) -> dict:
    return {"status": "unavailable", "supported": False, "resource": "test_cases", "operation": operation,
            "changed": False, "message": _TEST_CASE_TAGS_NOTE}
# Task types that take their parent in the body, and what that parent is.
_PARENT_IN_BODY = {"CALMST": "A sub-task needs its parent task",
                   "CALMCHKLI": "A checklist item needs its quality gate"}
# Task types SAP's API won't create (verified live).
_NOT_CREATABLE = {"CALMTMPL": "Roadmap tasks come from the project's roadmap template; SAP's API "
                              "can't create them (\"The type is not valid to create\"). Create a "
                              "'Project Task' instead."}
# Resources whose items are named by "title", and those named by "name".
_TITLED = frozenset(("tasks", "requirements", "test_cases", "test_actions", "test_activities", "documents"))
_NAMED = frozenset(("projects", "business_processes", "solution_processes", "scopes", "features", "timeboxes"))


def _first(d: dict, *keys: str) -> Any:
    """The value of the first of ``keys`` present (not None) in ``d``."""
    return next((d[k] for k in keys if d.get(k) is not None), None)


def _check_analytics_dims(h: Any, provider: str, where: dict, sap_error: str | None = None) -> None:
    """Explain an analytics filter that can't work, naming the dimensions the
    provider really has (read from one row). Raises ValueError (a read answer)."""
    sample = client.get_analytics(h.token, provider=provider, base_url=h.base_url, top=1)
    dims = sorted(k for k in (sample[0] if sample else {}) if k not in ("Provider", "Snapshot", "Metrics"))
    unknown = [k for k in where if k not in dims]
    if not sap_error and not unknown:
        return  # the filter is fine; nothing matched it
    raise ValueError(
        (f"SAP can't filter analytics on dimensions ({sap_error.split('response:')[-1].strip()}). "
         if sap_error else f"{provider} has no dimension {unknown}. ")
        + f'Filter with data.filter = {{dimension: value}} instead; {provider} dimensions: {dims}. '
        "For counts or effort per sprint / team / status, calm_resource(resource='tasks', "
        "operation='list', project_id=..., data={'summarize_by': ['Timebox']}) is exact.")


def _typed(row: dict, ident: Any) -> dict:
    """A task returned for a requirement lookup, with a note when it is another type."""
    if isinstance(row, dict) and row.get("Type") not in (None, "Requirement"):
        row = {**row, "Note": f"{ident} is a {row['Type']}, not a Requirement."}
    return row


def _read_answer(resource: str, operation: str, resource_id: Any, exc: Exception) -> dict:
    """A read that found nothing (or several) answers that, instead of failing."""
    hint = ("Check the ID, or search: calm_resource(resource='tasks', operation='list', "
            "project_id=..., data={'search': '<title or ID>'})"
            if resource in ("tasks", "requirements", "task_tags") else
            f"Check the ID, or list them: calm_resource(resource='{resource}', operation='list', ...)")
    out: dict[str, Any] = {
        "status": "ambiguous" if isinstance(exc, client.Ambiguous) else "not_found",
        "found": False, "resource": resource, "requested": resource_id, "message": str(exc),
    }
    if isinstance(exc, client.Ambiguous):
        out["matches"] = exc.matches
    else:
        out["hint"] = hint
    return out


_HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")


def _unanswerable_read(resource: str, operation: str, resource_id: Any, exc: Exception) -> dict | None:
    """A read that can't run as asked — a missing or invalid input, or SAP
    answering 400 / 403 / 404 — as an answer saying so, instead of a tool error.
    None for faults the agent can't fix by asking differently (SAP down, a
    timeout, broken credentials): those still fail."""
    if isinstance(exc, TenantNotConfiguredError):
        return None
    if isinstance(exc, ValueError):
        return {"status": "invalid_request", "found": False, "resource": resource,
                "operation": operation, "requested": resource_id, "message": str(exc)}
    match = _HTTP_STATUS.search(str(exc)) if isinstance(exc, RuntimeError) else None
    code = int(match.group(1)) if match else None
    if code == 404:
        return _read_answer(resource, operation, resource_id, client.NotFound(
            f"No {resource} found for '{resource_id}'" if resource_id else f"SAP found no {resource} here"))
    if code in (400, 422):
        return {"status": "invalid_request", "found": False, "resource": resource,
                "operation": operation, "requested": resource_id,
                "message": f"SAP Cloud ALM rejected this read as invalid: {exc}"}
    if code == 403:
        return {"status": "unavailable", "supported": False, "resource": resource,
                "operation": operation,
                "message": (f"The SAP Cloud ALM service key is not authorized for this read "
                            f"(HTTP 403) — its scopes don't cover {resource}. {exc}")}
    return None


# Data keys a list reads itself; on every other list resource the remaining keys
# filter, count or page the rows it returns — never ignored. None: the list takes
# any of its fields itself (the OData services), so only summarize_by is added.
_LIST_OWN_KEYS: dict[str, Any] = {
    "test_cases": {"tag", "title_contains"}, "team_roles": {"team_id"},
    "task_relations": {"task_id"}, "task_comments": {"task_id"}, "task_tags": {"task_id"},
    "test_actions": {"test_case_id"}, "test_activities": {"test_case_id"},
    "test_case_links": {"test_case_id"}, "documents": None, "automated_test_cases": None,
}
_OWN_LIST_RESOURCES = ("tasks", "requirements", "analytics")  # their own filters and counts
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _cell_matches(value: Any, want: Any) -> bool:
    if want is None or client._norm(want) in ("(none)", "none"):
        return value in (None, "", [])
    if isinstance(value, list):
        return any(_cell_matches(v, want) for v in value)
    have, wanted = client._norm(value), client._norm(want)
    return value is not None and (have == wanted or (bool(_ISO_DAY.match(wanted)) and have[:10] == wanted))


def _group_key(value: Any) -> Any:
    if isinstance(value, list):
        return ", ".join(sorted(map(str, value))) or None
    return None if value in ("", None) else value


def _list_answer(resource: str, rows: Any, opts: dict) -> Any:
    """Filter, count and page a list the server read in full, with a Check, so an
    agent never counts a long list itself (a long list is trimmed before the model
    reads it, and its count comes out short)."""
    if not isinstance(rows, list):
        if isinstance(rows, dict):
            return {**rows, "Not Applied": {k: "this answer is not a list of rows; drop top / search "
                                               "to count the whole list" for k in opts}}
        return rows
    items = [r for r in rows if isinstance(r, dict)]
    opts = dict(opts)
    where = opts.pop("filter", None) or opts.pop("where", None) or {}
    if not isinstance(where, dict):
        raise ValueError('filter must be an object: {field: value or [values]}, e.g. {"Status": "Active"}')
    summarize = opts.pop("summarize_by", None)
    top = opts.pop("top", None) or opts.pop("limit", None)
    paging = {"top": top, "skip": opts.pop("skip", None) or opts.pop("offset", None) or 0}
    fields = opts.pop("fields", None)
    search = opts.pop("search", None) or opts.pop("query", None)
    where = {**where, **opts}  # any other key filters on that field
    names = sorted({k for r in items for k in r})

    def field(key: Any) -> str:
        found = next((n for n in names if client._squash(n) == client._squash(key)), None)
        if found is None:
            raise ValueError(f"{resource} rows have no field '{key}'. Filter or group on: {', '.join(names)}")
        return found

    applied: dict = {}
    unmatched: dict = {}
    matched = items
    if items:
        for key, values in where.items():
            col = field(key)
            wants = values if isinstance(values, list) else [values]
            missing = [w for w in wants if not any(_cell_matches(r.get(col), w) for r in items)]
            matched = [r for r in matched if any(_cell_matches(r.get(col), w) for w in wants)]
            applied[col] = values
            if missing:
                present = {_group_key(v) for r in items
                           for v in (r.get(col) if isinstance(r.get(col), list) else [r.get(col)])}
                unmatched[col] = {"no items for": missing,
                                  "values present": sorted(present - {None}, key=client._natural)[:100]}
    if search is not None:
        text = client._norm(search)
        matched = [r for r in matched if any(text in client._norm(r.get(k) or "")
                                             for k in ("Name", "Title", "ID", "Display ID"))]
        applied["search"] = search
    check: dict = {"Rows Read": len(items), "Matched": len(matched)}
    if summarize is not None:
        by = [field(f) for f in client._as_list(summarize)] if items else client._as_list(summarize)
        if not by:
            raise ValueError("summarize_by needs one or more field names")
        groups: dict = {}
        for r in matched:
            key = tuple(_group_key(r.get(f)) for f in by)
            groups[key] = groups.get(key, 0) + 1
        out = [{**{f: ("(none)" if v is None else v) for f, v in zip(by, key)}, "Count": n}
               for key, n in sorted(groups.items(), key=lambda kv: tuple(client._natural(v) for v in kv[0]))]
        check["Groups Add Up"] = sum(groups.values()) == len(matched)
        result: dict = {"Grouped By": by, "Groups": out, "Total": len(matched)}
    else:
        if top is not None and (isinstance(top, bool) or not str(top).strip().isdigit() or int(top) < 1):
            raise ValueError(f"top must be a whole number of at least 1 (got {top!r})")
        skip, top = _page_bounds({k: v for k, v in paging.items() if v is not None})
        if unmatched and not matched:
            raise ValueError(f"No {resource} match the filter. " + "; ".join(
                f"{k}: no items for {v['no items for']} — values present: {v['values present']}"
                for k, v in unmatched.items()))
        shown = matched[skip:skip + top] if top else matched[skip:]
        if fields is not None:
            wanted = [field(f) for f in client._as_list(fields)] if items else []
            shown = [{f: r.get(f) for f in wanted} for r in shown]
        result = {"Total Matching": len(matched), "Returned": len(shown)}
        if skip or len(shown) < len(matched) - skip:
            result["Showing"] = f"{skip + 1 if shown else skip}-{skip + len(shown)} of {len(matched)}"
            if skip + len(shown) < len(matched):
                result["Next Skip"] = skip + len(shown)
        check.update({"Returned": len(shown), "Not Returned": len(matched) - len(shown)})
        result["Items"] = shown
    if applied:
        result["Filters"] = applied
    if unmatched:
        result["Filter Values With No Items"] = unmatched
    result["Check"] = check
    return result


# Most rows one answer carries. A longer list is read and counted wrongly by the
# agent (Lutron, 2026-11-02: 7,756 tasks as rows -> 23 counted, 25 real), so
# beyond this the answer gives exact totals and counts instead, never the rows.
LIST_ROW_LIMIT = 300
_PAGE_HOW = ("Get the rows you need: narrow with filters (tasks / requirements: assignee, status, "
             "priority, overdue, due_from / due_to, timebox, team, filter={field: value}; any other "
             "list: filter={field: value}), count with summarize_by (exact, server-side), or page "
             f"with top (at most {LIST_ROW_LIMIT}) and skip.")


def _page_bounds(opts: dict) -> tuple[int, int | None]:
    """skip / top from data, top capped at LIST_ROW_LIMIT."""
    skip = opts.get("skip", opts.get("offset", 0)) or 0
    if isinstance(skip, bool) or not str(skip).strip().isdigit():
        raise ValueError(f"skip must be a whole number of 0 or more (got {skip!r})")
    top = opts.get("top")
    return int(skip), (min(int(top), LIST_ROW_LIMIT) if top is not None else None)


def _cap_rows(resource: str, result: Any) -> Any:
    """A list answer with more than LIST_ROW_LIMIT rows: the exact totals and
    counts, and how to narrow or page — never a list too long to read right."""
    key = None
    if isinstance(result, dict):
        # The rows of a shaped answer: Tasks / Items, or the OData list's own name.
        key = next((k for k, v in result.items() if isinstance(v, list) and k not in ("Grouped By", "Groups")
                    and ("Total Matching" in result or k in ("Tasks", "Items"))), None)
        rows = result.get(key) if key else None
    else:
        rows = result
    if not isinstance(rows, list) or len(rows) <= LIST_ROW_LIMIT:
        return result
    out = {k: v for k, v in result.items() if k != key} if isinstance(result, dict) else {}
    total = out.get("Total Matching", len(rows))
    out["Total Matching"] = total
    out["Returned"] = 0
    out["Rows Not Returned"] = (
        f"{total} {resource} match — more than {LIST_ROW_LIMIT}, too many to read or count "
        "reliably, so no rows are returned. Nothing was dropped and the totals here are exact. "
        "Answer 'how many' from these totals or summarize_by, never by counting rows.")
    by = [f for f in ("Type", "Status") if any(isinstance(r, dict) and f in r for r in rows)]
    if by:
        counts: dict = {}
        for r in rows:
            k = tuple(_group_key(r.get(f)) if isinstance(r, dict) else None for f in by)
            counts[k] = counts.get(k, 0) + 1
        out["Counts"] = [{**{f: ("(none)" if v is None else v) for f, v in zip(by, k)}, "Count": n}
                         for k, n in sorted(counts.items(), key=lambda kv: tuple(client._natural(v) for v in kv[0]))]
    out["How To Get Rows"] = _PAGE_HOW
    check = dict(out.get("Check") or {"Rows Read": len(rows), "Matched": total})
    check.update({"Returned": 0, "Not Returned": total})
    out["Check"] = check
    return out


_ANALYTICS_IDS = ("taskGUID", "taskID", "featureGUID", "featureID", "project")


def _analytics_summary(rows: list[dict], by: Any) -> dict:
    """Analytics grouped on the server. A task has one row per tag / workstream,
    so each group counts a task — and adds its metrics (story points, effort) —
    once, never once per row."""
    names = sorted({k for r in rows for k in r if k != "Metrics"})
    wanted = client._as_list(by)
    if not wanted:
        raise ValueError("summarize_by needs one or more dimension names")
    fields = []
    for f in wanted:
        hit = next((n for n in names if client._squash(n) == client._squash(f)), None)
        if hit is None and rows:
            raise ValueError(f"analytics rows have no dimension '{f}'. Group on: {', '.join(names)}")
        fields.append(hit or f)
    ident = next((k for k in _ANALYTICS_IDS if any(r.get(k) for r in rows)), None)

    def metrics(r: dict) -> dict:
        out = {}
        for k, v in (r.get("Metrics") or {}).items():
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                pass
        return out

    def add(acc: dict, r: dict) -> None:
        for k, v in metrics(r).items():
            if k != "counter":
                acc[k] = acc.get(k, 0.0) + v

    groups: dict = {}
    total: dict = {}
    seen_all: set = set()
    for i, r in enumerate(rows):
        key = tuple(_group_key(r.get(f)) for f in fields)
        g = groups.setdefault(key, {"ids": set(), "rows": 0, "sums": {}})
        g["rows"] += 1
        item = r.get(ident) if ident else i
        if item not in g["ids"]:
            g["ids"].add(item)
            add(g["sums"], r)
        if item not in seen_all:
            seen_all.add(item)
            add(total, r)
    out = [{**{f: ("(none)" if v is None else v) for f, v in zip(fields, key)},
            "Items": len(g["ids"]), "Rows": g["rows"], **{k: round(v, 2) for k, v in g["sums"].items()}}
           for key, g in sorted(groups.items(), key=lambda kv: tuple(client._natural(v) for v in kv[0]))]
    return {"Grouped By": fields, "Groups": out, "Total Items": len(seen_all),
            "Totals": {k: round(v, 2) for k, v in total.items()},
            "Check": {"Rows Read": len(rows), "Distinct Items": len(seen_all), "Counted By": ident or "row"},
            "Note": ("Analytics has one row per task and tag / workstream (a daily snapshot): each group "
                     "counts an item and adds its metrics once. For live task counts use tasks list.")}


def _filter_report(unmatched: dict) -> str:
    parts = []
    for k, v in unmatched.items():
        part = f"{k}: no tasks for {v['no tasks for']} — values present: {v['values present']}"
        if v.get("not found in the project"):
            part += (f"; not found in the project: {v['not found in the project']} — names "
                     f"in the project: {v.get('all names in the project', [])}")
        parts.append(part)
    return "; ".join(parts)


def _features_read(resource: str, read):
    """Run a Features API read; a missing scope becomes a structured answer."""
    try:
        return read()
    except RuntimeError as exc:
        if not _is_not_authorized(exc):
            raise
        return {
            "status": "unavailable",
            "supported": False,
            "resource": resource,
            "message": (
                "Reading features needs scope calm-api.features.read, which the connected "
                "service key is not granted. Add it to the key's BTP service instance "
                "(authorities) and restart."
            ),
        }


# OData services and the scope each kind of call needs. Writes read first (the
# schema, the ETag), so they need the read scope as well.
_ODATA_SCOPES = {
    "documents": {"read": "calm-api.documents.read", "write": "calm-api.documents.write",
                  "delete": "calm-api.documents.delete"},
    "features": {"read": "calm-api.features.read", "write": "calm-api.features.write"},
    "automated_test_cases": {"read": "calm-api.testcases.read"},
}


def _needed_scopes(resource: str, operation: str) -> list[str]:
    scopes = _ODATA_SCOPES[resource]
    kind = "read" if operation in ("list", "get") else ("delete" if operation == "delete" else "write")
    return [scopes.get(kind, scopes["read"])] + ([scopes["read"]] if kind != "read" else [])


def _odata_call(resource: str, operation: str, call):
    """Run an OData-service call. A missing scope becomes a structured answer for
    reads and a clear error for writes, naming the scope(s) to add."""
    try:
        return call()
    except (odata_service.SchemaUnavailable, RuntimeError) as exc:
        text = str(exc)
        scope_problem = isinstance(exc, odata_service.SchemaUnavailable) or any(
            code in text for code in ("HTTP 401", "HTTP 403"))
        if not scope_problem or isinstance(exc, http_retry.WriteUnconfirmed):
            raise
        scopes = _needed_scopes(resource, operation)
        message = (
            f"{resource} {operation} needs scope(s) {', '.join(scopes)} on the SAP Cloud ALM "
            f"service key, which this connection is not granted ({text}). Add them to the "
            "key's BTP service instance (xs-security authorities, as "
            "$XSMASTERAPPNAME.<scope>, by updating the existing instance). The existing key "
            "stays valid; restart the MCP so it gets a token with the new scopes — see the "
            "connectivity guide, section 12."
        )
        if operation in ("list", "get"):
            return {"status": "unavailable", "supported": False, "resource": resource,
                    "operation": operation, "missing_scopes": scopes, "message": message}
        raise ValueError(message) from exc


def _capability_unavailable(resource: str, alternative: str | None = None) -> dict:
    """Return a structured, user-facing explanation for a capability SAP's public
    API does not expose. Not an error state in the MCP — the platform has no
    scope for it, so no service-account authorization can ever enable it."""
    reason = _UNAVAILABLE_REASON.get(
        resource, "This capability is not exposed by the SAP Cloud ALM public API."
    )
    out: dict[str, Any] = {
        "status": "unavailable",
        "supported": False,
        "resource": resource,
        "message": (
            f"{reason} SAP does not publish an OAuth scope for this endpoint, so no "
            f"amount of service-account authorization enables it. This is a SAP Cloud "
            f"ALM platform limitation, not an issue with the MCP server."
        ),
    }
    if alternative:
        out["alternative"] = alternative
    return out


def _tags_kept(result: Any, task_id: Any, tags: list, h: Any) -> Any:
    """What a tag write really did, read back from the task. Whether CALM keeps
    a tag it has no definition for depends on the tenant (the test tenant keeps
    free-text tags), and its API can't list the definitions beforehand — so the
    answer shows the tags actually stored and reports any that didn't stick."""
    try:
        task = client.get_task(h.token, task_id, h.base_url)
    except Exception:  # noqa: BLE001 — the write went through; can't confirm
        return result
    stored = list(task.get("Tags") or [])
    kept = {_normalize_tag(t) for t in stored}
    dropped = [t for t in tags if _normalize_tag(t) not in kept]
    out = {**(result if isinstance(result, dict) else {}),
           "Task ID": task.get("ID"), "Display ID": task.get("Display ID"), "Tags": stored}
    if dropped:
        out["Not Written"] = {
            "tags": f"CALM dropped {dropped}: a tag must already be defined in the project and match "
                    "its 'Group: Tag' text exactly (define new tags in the SAP Cloud ALM UI)."}
    return out


def _validate_task_tags(tags: list, project_id: str, token: str, base_url: str | None) -> None:
    """Best-effort check that tags are defined in the project before assigning them.

    CALM *silently drops* tags on a task when they don't exactly match a
    project-configured tag. Where we can read the project's configured tag list
    we raise a clear, actionable error listing the valid tags. But SAP's public
    API does not expose the project tag-definition endpoint (it returns 403), so
    when that read fails we simply skip validation and proceed — the Tasks API
    applies any tag that exists and ignores any that doesn't. This keeps tag
    assignment working instead of failing on an unreadable validation list.
    """
    if not tags:
        return
    try:
        configured = client.get_tags(project_id, token, base_url)
    except Exception:
        # Project tag definitions aren't exposed by the CALM public API (403).
        # We can't validate, so proceed rather than block the assignment.
        return
    valid_by_norm = {
        _normalize_tag({"group": t.get("Group"), "tag": t.get("Tag")}): t.get("Full Name")
        for t in configured
        if t.get("Group") and t.get("Tag")
    }
    unknown = [t for t in tags if _normalize_tag(t) not in valid_by_norm]
    if unknown:
        valid_names = sorted(v for v in valid_by_norm.values() if v)
        raise ValueError(
            f"These tag(s) are not defined in project {project_id} and CALM would "
            f"silently drop them: {unknown}. "
            f"Valid tags for this project: {valid_names or '(none configured yet)'}. "
            f"A missing tag must first be defined in the SAP Cloud ALM UI (SAP's API "
            f"can't create tag definitions)."
        )


def register(mcp: FastMCP) -> None:
    """Register unified MCP tools for context optimization."""

    @mcp.tool()
    def list_sap_cloud_alm_projects(ctx: Context, tenant: Optional[str] = None) -> list[dict] | dict:
        """List the SAP Cloud ALM (CALM) projects this connection can access.

        THIS is the tool to call for ANY request like "get the CALM projects",
        "list my Cloud ALM projects", "what SAP Cloud ALM projects do I have
        access to", "show SAP delivery/implementation projects", or "which CALM
        projects are there". It returns the projects from the SAP Cloud ALM
        tenant this MCP connection is configured for, and nothing else.

        DO NOT use a generic `list_projects` / `get_projects` / `projects` tool
        from any other connected MCP server to answer a SAP Cloud ALM question —
        those belong to unrelated systems (e.g. a different project tracker) and
        will return the WRONG projects from the WRONG source. For SAP Cloud ALM /
        Cloud ALM / CALM projects, the correct and ONLY tool is THIS one.

        This is a convenience shortcut for
        calm_resource(resource="projects", operation="list"); use calm_resource
        for every other SAP Cloud ALM resource (tasks, requirements, teams, test
        cases, …) and for creating/updating/deleting projects.

        Args:
            tenant: which SAP Cloud ALM (customer) to use when this connection serves
                several, e.g. "lutron": take it from the project's / conversation's
                instructions and pass the same one on every call; calm_health lists the
                ones you may use. If none is named and the answer is "choose_tenant", ask
                the user which one (its "Tenants"); never pick one yourself.

        Returns:
            List of SAP Cloud ALM projects (each with id, name, status, …).
        """
        try:
            h = get_calm_headers(ctx, tenant, ask=True)
        except TenantChoiceNeeded as exc:
            return exc.answer
        return client.get_projects(h.token, h.base_url)

    @mcp.tool()
    def calm_resource(
        ctx: Context,
        resource: Literal[
            "projects",
            "tasks",
            "requirements",
            "teams",
            "processes",
            "business_processes",
            "solution_processes",
            "timeboxes",
            "scopes",
            "test_cases",
            "test_plans",
            "tags",
            "features",
            "project_users",
            "customization",
            "task_relations",
            "task_comments",
            "task_tags",
            "test_actions",
            "test_activities",
            "scope_assignments",
            "scenario_versions",
            "test_case_links",
            "analytics",
            "team_roles",
            "feature_status",
            "feature_priorities",
            "deliverables",
            "documents",
            "automated_test_cases",
        ],
        operation: Literal["list", "get", "create", "update", "delete"] = "list",
        project_id: Optional[str] = None,
        resource_id: Optional[str] = None,
        task_type: Optional[str] = None,
        data: Optional[dict | str] = None,
        user_email: Optional[str] = None,
        tenant: Optional[str] = None,
    ) -> list[dict] | dict:
        """READ AND WRITE SAP CLOUD ALM (CALM) DATA — the single authoritative tool
        for every SAP Cloud ALM resource.

        USE THIS TOOL whenever the user asks about SAP Cloud ALM / Cloud ALM / CALM:
        projects, tasks, user stories, requirements, teams and team roles/staffing,
        business or solution processes, timeboxes/sprints, scopes, test cases
        (manual and automated), documents (solution design / specs / decision
        documents), features, tags, project members, project customization, or project
        analytics — including task readiness/completion %, status breakdowns, and
        effort/story-point rollups. It is the ONLY correct source for SAP Cloud ALM
        project data in this agent. It reads the SAP Cloud ALM this connection is set
        up for, or — when the connection serves several customers — the one named in
        `tenant` (from the project's instructions; calm_health lists them).

        DISAMBIGUATION — IMPORTANT: if another connected MCP server exposes a
        similarly named tool (for example "list_projects", "get_projects",
        "list_tasks", "projects"), do NOT use it for SAP Cloud ALM questions. Those
        tools belong to unrelated systems and will return the WRONG data from a
        different source. Any request that mentions CALM, Cloud ALM, SAP projects,
        SAP delivery/implementation projects, SAP requirements, SAP test cases, or an
        SAP project by name maps to THIS tool (calm_resource) with the matching
        `resource` value — never to a generic project/task tool from another server.

        One call does one thing: one `resource` + one `operation`. To list the
        tenant's CALM projects, call:
            calm_resource(resource="projects", operation="list")

        WHEN TO USE — map the user's words to (resource, operation):
          - "list/show CALM projects", "what projects", "SAP projects"
                → resource="projects", operation="list"
          - "tasks / user stories / to-dos in project X"
                → resource="tasks", operation="list", project_id=X
          - "is there already a task for X", duplicate checks before creating,
            "find the task called X"
                → resource="tasks", operation="list", project_id=X,
                data={"search": "<title, part of it, or an ID>",
                      "fields": ["Title", "Status", "AssigneeName"]}
                (best matches first, at most 25 rows, reworded titles included;
                one call per item — never list the whole project to compare)
          - "tasks tagged <TAG> in project X" (ANY tag, e.g. SIT, OCM)
                → resource="tasks", operation="list", project_id=X,
                data={"tag":"<TAG>"}  (returns the whole tag FAMILY — the exact
                tag PLUS every "<TAG> - <area>" sub-tag — and never truncates)
          - "how many tasks are overdue for <person>", "<person>'s open
            tasks", "blocked tasks due this month" — ANY count of tasks or
            requirements by person, status, priority or due date
                → resource="tasks" (or "requirements"), operation="list",
                project_id=X, data={"assignee": "<name or email>",
                "overdue": true, "summarize_by": ["AssigneeName", "Status"]}
                Overdue = due before today, not Done / Not Relevant, not
                obsolete (CALM's own rule;
                Check shows what was left out and "By Type", to match a CALM view
                filtered by type). "Total Tasks" is the exact count over EVERY
                task of the project and "Check" proves nothing was dropped
                (Tasks Read, Matched, Groups Add Up). NEVER list rows and count
                them yourself: a long list is trimmed before you see it and the
                count comes out wrong. Report the server's numbers as given.
          - "task counts / effort per sprint and per team", "sprint planning",
            any count or effort total over tasks
                → resource="tasks", operation="list", project_id=X,
                task_type="Project Task" (optional; "Task" / no task_type = every
                task type: Project Task, User Story, Sub-task, Roadmap Task),
                data={"summarize_by": ["Timebox", "Responsible Team"],
                      "timebox": ["Sprint 1", "Sprint 2", "Sprint 3"]}
                Returns the finished table (Tasks, Effort per group + totals),
                computed exactly by the server — small enough to always fit.
                ALWAYS use summarize_by for counts/sums; never add rows up by
                hand and never use calm_api_read for this.
          - "requirements in project X"
                → resource="requirements", operation="list", project_id=X
                (takes the same data filters and summarize_by as tasks list)
          - ONE item by its ID — "show requirement 3-60729", "open task 3-1234",
            "project Alpha", "sprint 4"
                → operation="get", resource_id=<UUID, display ID or exact name>
                (pass project_id too for display IDs). Every resource supports
                get; never list a whole project to find one item. A requirement
                ID that is really a user story / task returns that item with a
                "Note" saying its type. A read that finds nothing answers
                {"status": "not_found", "message", "hint"}; several matches
                answer {"status": "ambiguous", "matches": [...]} — pick one by ID.
          - "teams / who is on project X"       → resource="teams"
          - "business / solution processes"     → resource="business_processes"
                                                    / "solution_processes"
          - "sprints / timeboxes in project X"  → resource="timeboxes", project_id=X
          - "scopes", "test cases", "features", "tags",
            "project members", "customization" → the matching `resource`
          - "steps / instructions / expected result of test case <ID>",
            "what does step 1.2 say"           → resource="test_cases",
                operation="get", resource_id=<UUID or display ID, e.g. "8-1-1380">
                (returns Steps numbered 1.1, 1.2, … with Instructions + Expected Result)
          - "test execution status", "passed/failed tests", "test progress"
                → resource="analytics", data={"provider":"DP_TESTS"}, project_id=X
                (needs scope calm-api.tests.read on the service key)
          - "test plans", "how is test plan X going", "which tests failed in plan X"
                → resource="test_plans", operation="list" (project_id optional) or
                operation="get", resource_id=<plan name>. Each plan: status, dates,
                "Test Cases", "Test Runs" (a test case assigned to two testers is two
                runs) and "Results" per run (e.g. Initial / In Progress / Passed /
                Failed — they add up to Test Runs); get adds every run with its result.
                "status per functional area / owner / scope / process" → get with
                data={"summarize_by": ["Scope", "Result"]} (or "Process", "Tags",
                "Priority"; filter {"Result": "Failed"} works too): exact counts per
                group, made by the server. CALM's API does not say who tested or owns
                a run (its "Tester ID" is an internal number, not a person — never
                group by it as people): say so, and for owners by name count per
                area and let the user map areas to owners.
                Read from SAP Cloud ALM's test analytics, a daily snapshot —
                say "as of <As Of>". A plan with no test case yet isn't listed.
                (needs calm-api.analytics.read + calm-api.tests.read)
          - a tester's ACTUAL RESULT on a step is NOT exposed by any SAP Cloud ALM
            public API — say so; it is only visible in the Test Execution app.
          - "readiness %", "status breakdown", "how many tasks done"
                → resource="tasks", operation="list", project_id=X,
                data={"summarize_by": ["Status"]}  (live and exact: every task,
                counted once; readiness % = Done / Total Tasks)
          - "story points rollup"            → resource="analytics",
                data={"provider":"DP_TASKS"}, project_id=X  (providers: DP_TASKS,
                DP_PROJECTS; DP_FEATURES needs calm-api.features.read). Analytics
                rows are NOT tasks — see analytics below.
          - "comments on task / requirement X"  → resource="task_comments",
                operation="list", resource_id=<its ID or display ID>, project_id=P
          - "user stories / tasks linked to requirement X"
                → resource="task_relations", operation="list", resource_id=<the
                requirement's ID or display ID>, project_id=P
          - "create a user story / task under requirement X"
                → operation="create" with data.parent_id=<X> — it is linked under
                X the way CALM does it (a sub-task gets X as its parent task)
          - "progress per deliverable", "roll up tasks by deliverable"
                → resource="tasks", operation="list", project_id=X,
                data={"summarize_by": ["Deliverable", "Status"]}
                (the project's deliverables themselves: resource="deliverables")
          - "who is staffed / roles on a team"  → resource="team_roles",
                resource_id=<team_id from resource='teams'>
          - "feature status / priority value help" → resource="feature_status"
                / "feature_priorities"
          - "change a feature's status / title / priority"
                → resource="features", operation="update", resource_id=<UUID or
                display ID>, data={"status": "<code from feature_status>", ...}
                (features get returns one feature in full; there is no delete)
          - "documents / solution design document / spec / decision doc in
            project X"                          → resource="documents",
                operation="list", project_id=X, optional data={"search": "...",
                "status": "<code>", "type": "<code>"}  (needs calm-api.documents.read)
          - "read document 7-109", "what does the design doc say"
                → resource="documents", operation="get", resource_id=<UUID or
                display ID>, project_id=X  (returns the document text + references)
          - "create / add links to / delete a document" (SAP's API can't change a
            saved document's title, type, status or text — say so; the user
            changes those in CALM)
                → resource="documents", operation="create" | "update" | "delete"
                (needs calm-api.documents.write / .delete; writes must be enabled)
          - "add this spec / Word document to project X", "load this document
            into CALM" → resource="documents", operation="create",
                project_id=X, data={"title": ..., "type": "Functional
                Specification", "content": <the document's full text, as Markdown
                or HTML — keep its headings, lists, tables and code blocks>,
                "requirement": "<display ID>" (or tasks / user_story / url —
                wherever the user wants it linked; a solution process is linked
                in CALM)}.
                On a local MCP, data={"file_path": "<path to .docx>"} reads the
                Word file itself and attaches the original — always prefer it when
                the file is on the user's machine (a synced SharePoint / OneDrive
                folder counts). Otherwise (hosted MCP) convert the Word file to
                Markdown yourself — e.g. `pandoc -t gfm --extract-media=. spec.docx` —
                and pass ALL of it as content; the MCP turns it into CALM's rich text.
                Pictures: CALM can't show a Word file's pictures. Redraw ONLY a
                picture whose image you can actually see: when it is a diagram
                (process flow, swimlane, architecture, sequence, data model),
                write it IN ITS PLACE as a ```mermaid block whose first line is
                "%% redrawn from <figure name>", every box, arrow and label
                exactly as in the picture — nothing added, nothing left out.
                NEVER draw a diagram from a caption or the text around it: when
                you have only the file's text (no image), or the picture is a
                screenshot, put ![<caption>](picture) where it was, so it is
                counted ("Pictures Not In Text"), and tell the user it is only in
                the original. A diagram already written as Mermaid / draw.io text
                goes in a ```mermaid / ```drawio block unchanged. CALM keeps each
                diagram's source with an "Open diagram" link ("Diagrams";
                "Diagrams Redrawn From Pictures": tell the user to check those
                against the original; "Figures Without A Picture": captions whose
                picture you left out — tell the user each one is only in the
                original). Keep numbered lists numbered (1. 2. 3.).
                Report status, type and links from the answer (what SAP stored,
                read back), never from what you sent. Do NOT pass text read
                through a SharePoint / Microsoft 365 connector: it comes from a PDF
                conversion (page footers mixed in, words broken). Pass the file's
                SharePoint link as "url" so the original, with its pictures, is one
                click away. Ask the user where to link it when they didn't say.
          - "automated test cases"             → resource="automated_test_cases",
                operation="list" | "get", project_id=X  (read-only)
          - "which requirements / tasks does test case X cover"
                → resource="test_cases", operation="get" — see "Linked Tasks"
          - "create / add / new …"              → operation="create" (+ data)
          - "update / change / set / rename …"  → operation="update" (+ resource_id, data)
          - "delete / remove …"                 → operation="delete" (+ resource_id)
        If the request is about SAP Cloud ALM at all, the answer is a calm_resource
        call — never a generic tool from another MCP server.

        Context optimization: this ONE tool replaces the 70+ resource-specific CALM
        tools this server used to expose (list_projects, get_tasks, create_task, …).
        Those names no longer exist here; route every former-tool intent through the
        (resource, operation) pair above instead.

        Args:
            resource: The CALM resource type to access.
            operation: The operation to perform (list, get, create, update, delete).
            project_id: Required for project-scoped resources (tasks, teams, timeboxes, etc).
                The project's ID; its exact (or uniquely partial) name also works.
            resource_id: Required for "get", "update", "delete" operations - the specific
                resource: its ID, or its display ID (e.g. task "3-60729", test case
                "8-1-1380" — pass project_id with a task display ID).
            task_type: Optional filter for tasks operation (e.g., "Requirement", "User Story").
                For "a person's tasks" leave it out, or "Task": every task type (Project
                Task, User Story, Sub-task, Roadmap Task) counts as a task. "Project Task"
                keeps only that one type.
            data: Required for "create" and "update" operations - the resource data, as a
                JSON object (the same object sent as JSON text is also accepted).
                Keys are snake_case (camelCase and everyday names also work):
                - projects: name, program_id, deployment_plan_id, extra_fields, if_match
                - tasks / requirements: title (required), task_type (tasks: "Task",
                    "Sub-task", "User Story", "Requirement", "Defect", "Risk", "Quality
                    Gate", "Checklist Item" — or the task_type argument), status
                    (Open / In Progress / Blocked / Done / Not Relevant), priority
                    (Very High / High / Medium / Low), due_date / start_date
                    (YYYY-MM-DD), assignee (the Responsible: email or name of a member
                    of the project), description (HTML), external_id, parent_id (ID or
                    display ID: a sub-task's parent task, a checklist item's quality
                    gate; any other item is linked under it), timebox (sprint name),
                    team, scope (names or IDs), approval_state (Approved / Rejected /
                    Ready for Approval / No Approval Required), sub_status, obsolete,
                    extra_fields (other CALM fields by their API name).
                    A value CALM can't take NEVER blocks the write: the item is saved
                    and the result lists that field under "Not Written" with the
                    reason (e.g. a Responsible who isn't a project member) — tell the
                    user. Refused before writing: no title / type / project, a
                    sub-task without its parent, a Roadmap Task (SAP can't create
                    them via the API).
                - business_processes: name, description, if_match
                - solution_processes: name, business_process (name) or
                    business_process_id (required), description, status, countries,
                    state, external_id, if_match
                - timeboxes: name, timebox_type (sprint / phase / milestone; default
                    sprint), start_date, end_date, closed, extra_fields
                - scopes: name, description, if_match
                - test_cases: title, scope_id (required), project_id, solution_process_id,
                    priority, is_prepared, activities ([{title, steps: [{title,
                    description, expected_result}]}]), references, force, if_match.
                    Test-case TAGS are read-only in SAP's API (list / filter by tag
                    works; adding or removing them is done in the CALM UI).
                - tags: creating tag *definitions* is NOT exposed by SAP's CALM
                    public API — create returns an 'unavailable' explanation. To
                    tag work, assign existing tags to a task via resource='task_tags'
                    (Tasks API, works); create new tag definitions in the CALM UI.
                - features: name (required), description, external_id, extra_fields
                - features update: any feature field by name — status, name/title,
                    description, priority (priorityCode), responsible_id, … — unknown
                    fields are refused with the list of real ones
                - documents create: title (required); the body as ONE of content
                    (text: Markdown, HTML or plain — converted to CALM's rich text),
                    file_path (local MCP only: .docx / .md / .txt / .html), or
                    file_base64 + file_name (small files); type and status by name
                    ("Functional Specification", "In Review") or code; links:
                    requirement / task / user_story (display IDs or UUIDs, one or a
                    list), url (+ url_name, e.g. the
                    SharePoint location of the original); attach_file (default true:
                    a file's original is attached when the tenant allows it); any
                    other document field. update: adds links (and the attached file)
                    only — SAP refuses any other change to a saved document,
                    reported under "Not Written".
                    The answer has "Content" (source; "Pictures Not In Text" for a
                    Word file's pictures, which only the attached original keeps;
                    "Diagrams" for ```mermaid / ```drawio blocks, each kept as
                    source with an "Open diagram" link that draws it; "Diagrams
                    Redrawn From Pictures" for those marked "%% redrawn from …";
                    "Figures Without A Picture" for captions with no picture;
                    "Same Title In Project": other documents already titled the same
                    — a repeated request made a copy: tell the user),
                    the document as SAP stored it (read back after saving),
                    "Linked", "Not Linked" and "Not Written" — nothing is dropped
                    silently. Field names come from the tenant's own schema.
                # --- read resources with optional data filters ---
                - documents / automated_test_cases list: data={search (title / ID /
                    display ID, best first; 25 rows default), top, fields, or any
                    field to match exactly, e.g. status / type / statusCode}. Rows:
                    every field under a Title-Case label (ID, Display ID, Title,
                    Status Code, Type Code, Version, Created, Last Changed, …); the
                    long document text is only on get.
                - ANY list (test_cases, documents, features, scopes, timeboxes,
                    teams, processes, projects, tags, project_users, comments,
                    steps, …): data={filter ({field: value or [values]}; null =
                    not set), summarize_by (fields → exact Count per group +
                    Total), top, fields, search}, and any other key filters on
                    that row field — e.g. test_cases data={"Status": "Failed",
                    "summarize_by": "Priority"}. Nothing is ignored: a field the
                    rows don't have is refused with the field list, a value no row
                    has is reported with the values present. Filtered / counted
                    answers carry "Check" {Rows Read, Matched, Returned, Not
                    Returned, Groups Add Up}. For ANY "how many", use summarize_by
                    and report its numbers — never count rows yourself.
                    An answer carries at most 300 rows: when more match, it gives
                    the exact Total Matching, Counts (by Type / Status) and how to
                    narrow — no rows. Page with top (max 300) and skip ("Next
                    Skip" says where to continue).
                - A TASK IS A TASK: tasks list (and every count from it) holds only
                    CALM's task types — Project Task, User Story, Sub-task, Roadmap
                    Task. Requirements, defects, risks, quality gates and checklist
                    items are separate items: Check "Not Tasks, Not Included" counts
                    them; get them with resource="requirements" or task_type.
                - Ambiguous wording ("items", "work", "everything", "open" =
                    status Open or not finished, which date counts): say which
                    meaning you used, give the other from the Check numbers, and
                    ask the user when it matters — never pick one silently.
                - tasks list: data={tag, timebox (sprint name/ID or list),
                    team (team name/ID or list), assignee (the Responsible: name,
                    first or last name, or email; a value matching two people is
                    answered as ambiguous, never added together), status (label(s),
                    e.g. ["Blocked", "In Progress", "In Review"]), priority, overdue
                    (true: due before today, not Done / Not Relevant, not
                    obsolete; false: the rest), done (false: not finished — use it
                    for "open" in the everyday sense; status "Open" is CALM's Open
                    status only), include_obsolete (obsolete tasks are left out of
                    every list and count by default, as CALM does; Check says how
                    many), as_of (the day overdue is judged on: overdue
                    = due BEFORE that day, so a task due yesterday IS overdue
                    today. Leave it out for "overdue now" — default today, UTC;
                    never set it to yesterday to "exclude today". "Due yesterday"
                    is a different question: due_from = due_to = that date), due_before / due_after (exclusive) and due_from /
                    due_to (inclusive) dates, filter ({field: value or [values]}
                    on any row field, e.g. {"Scope": "FICO"}; null = not set),
                    search (text: matches title,
                    ID, Display ID, External ID — best matches first, reworded
                    titles included; USE IT for lookups and duplicate checks
                    instead of listing every task), top (max rows; default 25
                    with search), summarize_by (one or more of
                    Timebox, Responsible Team, Type, Status, AssigneeName,
                    Priority, Scope, Workstream, Assigned Role, Deliverable), fields (only
                    return these row fields, e.g. ["Title", "Status", "Priority"]
                    — use it whenever you need rows, to keep the result small)}.
                    Rows carry: ID, Display ID, External ID (FRICEF), Title, Type,
                    Status, Parent ID, StartDate, DueDate, AssigneeName,
                    AssigneeID, ApprovalState, Obsolete, Effort, Tags,
                    Responsible Team (+ID), Timebox (+ID), Priority, Scope (+ID),
                    Workstream (name; code in Workstream ID — the task's one
                    workstream as SAP's task API gives it, while CALM analytics may
                    list a task under several), Assigned Role, Created, Last
                    Changed, Sub-status, Timebox Type (Sprint / Phase / Milestone),
                    Phase (a sprint's phase is the phase whose dates contain it;
                    empty when the phases have no dates), Story Points,
                    Deliverable (+ID; the roadmap deliverable the task belongs
                    to — empty on a task that has none).
                    More list options: changed_since (YYYY-MM-DD: changed or
                    created on or after that day — for weekly refreshes);
                    relations (true: rows get Predecessors / Successors as
                    display IDs, one read per task, 100 rows a page by
                    default — page on with skip; not with summarize_by);
                    completed_on (true: rows get "Completed On", CALM's Actual
                    Completion Date from its analytics, as of yesterday).
                - tasks / requirements update: data may also hold
                    if_unchanged_since (the task's "Last Changed" as you read
                    it: the write is refused if it changed since — use it
                    whenever a person approved the change from what they
                    saw) and approved_by (the approver's name; any write takes
                    it). Every change through the agent (create, update, tags,
                    links, comment edits, deletes) gets a comment naming the
                    person (and approver) because CALM shows "API" as the
                    author; a deleted sub-task is noted on its parent. Several at once: no
                    resource_id, data={"updates": [{"id": <ID or display ID>,
                    <fields>}, ...]} (max 100; keys outside "updates" apply to
                    all) → one result per task.
                    With summarize_by the result is {Grouped By, Groups: [{<fields>,
                    Tasks, Effort, Tasks Without Effort}], Total Tasks, Total
                    Effort, Tasks Without Effort, Note} plus "Warning" (names that
                    could not be resolved) and "Filter Values With No Tasks"
                    (a filter value that matched nothing, with the values present)
                    when they apply, plus "Filters" (what was applied) and "Check"
                    {Tasks Read, Matched, Groups Add Up, Tasks Without Due Date}.
                    With search, top or any filter above, or when a filter value
                    matched nothing, rows come as {Total Matching, Returned,
                    Filters, Check, Search, Note, Filter Values With No Tasks,
                    Tasks: [rows]} — Total Matching is the exact count.
                    Any other data key is refused with the supported list.
                - tasks get: resource_id = the task's ID (UUID), or its display ID /
                    external ID together with project_id. Returns one task row —
                    use it to read a task back (e.g. after a write) instead of
                    listing the project.
                - test_cases get: resource_id = UUID or display ID ("8-1-1380").
                    Returns the list fields plus Activities, Steps (Step "1.2",
                    Activity, Action, Instructions, Expected Result, Evidence
                    Required) and an Execution Results note.
                - test_plans: list, or get by plan name; pass project_id to narrow.
                    get takes summarize_by / filter over the plan's runs (fields:
                    Test Case, Type, Result, Priority, Process, Scope, Tags).
                    Returns an 'unavailable' explanation when the scope or entity
                    is missing.
                - analytics: list only. data={provider (DP_TASKS default,
                    DP_PROJECTS, DP_FEATURES; DP_TESTS = test execution status,
                    needs calm-api.tests.read), top (cap rows; default = all pages),
                    filter ({dimension: value}, e.g. {"statusText": "Done"}), skip,
                    summarize_by (dimensions → per group: Items = distinct tasks,
                    Rows, and story points / effort summed once per task; use it
                    for story-point / effort rollups)}; pass
                    project_id to filter to one project. Rows are flattened dimensions (statusText, status,
                    phase, team, workstream, priority, dueDate, overdue, requirement,
                    taskID, …) plus a Metrics dict (counter, storyPoints, effort).
                    NEVER count analytics rows as tasks: a task has one row per tag
                    and workstream, the data is yesterday's snapshot, and not every
                    task is in it. For task counts use tasks list (summarize_by and
                    its filters — live, every task once); here, count distinct taskID.
                - deliverables: list, or get by name / ID; needs project_id.
                    Rows: ID, Name, Phase (+ID), Custom, Deactivated. For
                    progress, count tasks with summarize_by "Deliverable".
                - team_roles: list only. resource_id = team_id (from resource=
                    'teams'). Returns each role with Member Count + Members.
                - feature_status / feature_priorities: list only, no data —
                    code→name value help for interpreting/setting feature fields.
                # --- sub-entity / relationship resources ---
                - task_relations: list → resource_id=task (a requirement's linked
                    items); create → resource_id=parent task_id,
                    data={relation_task_id (required), relation_type (default "0";
                    "predecessor" = relation_task_id is this task's predecessor,
                    "successor" = it is this task's successor)};
                    delete → resource_id=relation_id, data={task_id} (the task it
                    was on, so the removal is noted there)
                - task_comments: list → resource_id=task (its comments);
                    create → resource_id=task_id, data={text, extra_fields};
                    update → resource_id=comment_id, data={text, extra_fields};
                    delete → resource_id=comment_id, data={task_id} (so the
                    deletion is noted on the task)
                - task_tags: update (set/replace a TASK's tags; not test cases) → resource_id=task_id,
                    data={tags: ["Group: Tag", ...]}. Pass project_id to validate the
                    tags against the project's configured list (recommended — CALM
                    silently drops tags that aren't defined; validation turns that
                    into a clear error). data={skip_validation: True} bypasses the check.
                - test_actions: create → resource_id=activity_id,
                    data={title (required), description, expected_result, sequence,
                    is_evidence_required}; update → resource_id=action_id,
                    data={..., if_match}; delete → resource_id=action_id, data={if_match}
                - test_activities: update → resource_id=activity_id,
                    data={title, sequence, is_in_scope, if_match};
                    delete → resource_id=activity_id, data={if_match}
                - scope_assignments: update → data={assignments: [{scopeId,
                    solutionScenarioVersionId, solutionProcessVersionId, isScoped,
                    statusId?}, ...]} (scope/unscope solution processes)
                - scenario_versions: create (assign versions to a scope) →
                    resource_id=scope_id, data={version_ids: [...]}
                - test_case_links: create (link test case → requirement) →
                    resource_id=test_case_id, data={requirement_id (required), link_type}
            user_email: Optional for write operations - acting user's email for audit logs.
            tenant: which SAP Cloud ALM (customer) to use when this connection serves
                several, e.g. "lutron": take it from the project's / conversation's
                instructions and pass the same one on every call; calm_health lists the
                ones you may use. If none is named and the answer is "choose_tenant", ask
                the user which one (its "Tenants"); never pick one yourself.

        Returns:
            List of resources for "list", single resource dict for "get"/"create"/"update"/"delete".

        Output format:
            Text output is encoded as TOON (Token-Oriented Object Notation) by
            default, a compact representation that costs far fewer tokens than
            JSON for the uniform lists these operations return. The structured
            output is unchanged JSON. Set the environment variable
            CALM_OUTPUT_FORMAT=json to receive plain JSON text instead (no code
            change or redeploy needed).

        Examples:
            # List all projects
            calm_resource(resource="projects", operation="list")

            # List tasks for a project (each result includes a "Tags" list)
            calm_resource(resource="tasks", operation="list", project_id="P001")
            # Filter tasks by CALM tag. ALWAYS use this when the user asks for the
            # tasks of a tag (e.g. "all SIT tasks", "OCM tasks") — do NOT list
            # every task and count tags yourself; that under-counts. Pages through
            # every match (never truncates) and returns the WHOLE TAG FAMILY,
            # case-sensitively: data={"tag": "SIT"} returns the exact "SIT" tag
            # PLUS every sub-tag "SIT - <area>". Same semantics as test_cases.
            calm_resource(resource="tasks", operation="list",
                          project_id="P001", data={"tag": "SIT"})

            # Get requirements (tasks with type filter)
            calm_resource(resource="requirements", operation="list", project_id="P001")

            # List teams (all or project-specific)
            calm_resource(resource="teams", operation="list")
            calm_resource(resource="teams", operation="list", project_id="P001")

            # List timeboxes for a project
            calm_resource(resource="timeboxes", operation="list", project_id="P001")

            # List all scopes
            calm_resource(resource="scopes", operation="list")

            # List test cases (each result includes a "Tags" list and "Display ID")
            calm_resource(resource="test_cases", operation="list")
            # Filter test cases by CALM tag. ALWAYS use this server-side tag filter
            # when the user asks for the test cases of a tag (e.g. "all SIT test
            # cases") — do NOT list every case and count tags yourself; that is
            # slow and under-counts. The filter is applied in CALM, pages through
            # every match (never truncates), and returns the WHOLE TAG FAMILY,
            # case-sensitively: data={"tag": "SIT"} returns the exact "SIT" tag
            # PLUS every sub-tag "SIT - <area>" (e.g. "SIT - Finance",
            # "SIT - POS"), which is everything a user means by "the SIT tag".
            calm_resource(resource="test_cases", operation="list",
                          project_id="P001", data={"tag": "SIT"})
            # Or match a grouping that lives in the title (case-insensitive substring)
            calm_resource(resource="test_cases", operation="list",
                          data={"title_contains": "SIT"})

            # List business processes
            calm_resource(resource="business_processes", operation="list")

            # List solution processes
            calm_resource(resource="solution_processes", operation="list")

            # List project-specific resources
            calm_resource(resource="tags", operation="list", project_id="P001")
            calm_resource(resource="features", operation="list", project_id="P001")
            calm_resource(resource="project_users", operation="list", project_id="P001")

            # Get project customization
            calm_resource(resource="customization", operation="get", project_id="P001")

            # Write operations (require CALM_ENABLE_WRITES=true on the server)
            # Create a new task
            calm_resource(
                resource="tasks",
                operation="create",
                project_id="P001",
                data={"title": "New task", "task_type": "User Story", "description": "..."},
                user_email="user@example.com"
            )

            # Update an existing task
            calm_resource(
                resource="tasks",
                operation="update",
                project_id="P001",
                resource_id="3-12345",
                data={"status": "In Progress"},
                user_email="user@example.com"
            )

            # Delete a task
            calm_resource(
                resource="tasks",
                operation="delete",
                project_id="P001",
                resource_id="3-12345",
                user_email="user@example.com"
            )

            # Create a scope
            calm_resource(
                resource="scopes",
                operation="create",
                data={"name": "New Scope", "description": "..."},
                user_email="user@example.com"
            )

        Resource Mappings (for reference):
            - projects → get_calm_projects()
            - tasks → get_calm_tasks(project_id, task_type?)
            - requirements → get_calm_requirements(project_id) [tasks with type="Requirement"]
            - teams → get_calm_teams(project_id?)
            - processes → get_calm_processes() [combined business + solution]
            - business_processes → get_calm_business_processes()
            - solution_processes → get_calm_solution_processes()
            - timeboxes → get_calm_timeboxes(project_id)
            - scopes → get_calm_scopes()
            - test_cases → get_calm_test_cases()
            - tags → get_calm_tags(project_id)
            - features → get_calm_features(project_id)
            - project_users → get_calm_project_users(project_id)
            - customization → get_calm_project_customization(project_id)

        SAP platform limitations (not MCP issues): SAP's CALM public API exposes
        no OAuth scope for project tag *definitions* (tags list/create), the
        project member roster (project_users list), or project customization
        (customization get). Those endpoints return 403 regardless of granted
        scopes, so this tool returns a structured {"status": "unavailable", ...}
        explanation for them rather than a raw error. Tagging tasks (task_tags)
        and features both work normally.

        Note: this is the registered SAP Cloud ALM tool. For an endpoint not covered
        by a `resource` above, use the low-level escape hatches calm_api_read /
        calm_api_write / calm_api_delete (same CALM tenant, raw API paths).
        """
        # Credentials / tenant first: a fault there is a real failure, never an answer.
        try:
            h = get_calm_headers(ctx, tenant, ask=True)
        except TenantChoiceNeeded as exc:
            if operation in ("list", "get"):
                return exc.answer  # a read asks; a write never goes to a guessed CALM
            raise
        if operation in ("create", "update", "delete"):
            refuse_if_read_only(h)
        try:
            result = _calm_resource(h, resource, operation, project_id, resource_id, task_type,
                                    data, user_email)
            return _cap_rows(resource, result) if operation == "list" else result
        except (client.NotFound, client.Ambiguous) as exc:
            # A read that finds nothing (or several) is an answer, not a fault;
            # writes keep failing so they never act on the wrong item.
            if operation in ("list", "get"):
                return _read_answer(resource, operation, resource_id, exc)
            raise
        except (ValueError, RuntimeError) as exc:
            # So is a read that can't run as asked (an input missing or invalid,
            # SAP answering 400/403/404): the answer says how to ask instead.
            answer = (_unanswerable_read(resource, operation, resource_id, exc)
                      if operation in ("list", "get") else None)
            if answer is None:
                raise
            return answer

    def _calm_resource(h, resource, operation, project_id, resource_id, task_type, data, user_email):
        d = parse_data(data)
        # The person the server verified always wins: an agent can't record a change under
        # another name. Without a verified sign-in, the passed acting user, else the header's.
        acting_email = h.user_email if h.verified_person else (user_email or h.user_email)

        # The item's ID inside data (data.id) instead of resource_id.
        if not resource_id and (operation in ("get", "update", "delete") or (
                operation == "list" and resource in _LIST_OWN_KEYS and resource not in
                ("test_cases", "documents", "automated_test_cases"))):
            for key in ("id", "resource_id") + (("task_id", "requirement_id")
                                                if resource in ("tasks", "requirements") else ()):
                if d.get(key):
                    resource_id = d[key]
                    d = {k: v for k, v in d.items() if k != key}
                    break

        # Accept a project name (or project_id inside data) as well as its ID.
        project_id = _resolve_project_id(project_id, h)
        if d.get("project_id"):
            d = {**d, "project_id": _resolve_project_id(d["project_id"], h)}
        project_id = project_id or d.get("project_id")

        # Several tasks / requirements at once: one result per item, never all-or-nothing.
        if resource in ("tasks", "requirements") and operation == "update" and not resource_id \
                and isinstance(d.get("updates"), list):
            ensure_writes_enabled()
            items = d["updates"]
            if not items or len(items) > BATCH_MAX:
                raise ValueError(f"updates must hold 1 to {BATCH_MAX} items, each with its id and the fields to change")
            shared = {k: v for k, v in d.items() if k != "updates"}
            results: list = []
            for n, item in enumerate(items, 1):
                item = dict(parse_data(item)) if not isinstance(item, dict) else dict(item)
                ident = None
                for key in ("id", "task_id", "requirement_id", "resource_id", "display_id"):
                    if item.get(key):
                        ident = item.pop(key)
                        break
                if not ident:
                    results.append({"Item": n, "Result": "failed", "Error": "no id"})
                    continue
                try:
                    out = _calm_resource(h, resource, "update", project_id, ident, task_type,
                                         {**shared, **item}, user_email)
                except Exception as exc:  # noqa: BLE001 — reported for this item, the rest go on
                    results.append({"Item": n, "ID": ident, "Result": "failed", "Error": str(exc)[:300]})
                    continue
                row = {"Item": n, "ID": ident, "Result": "updated"}
                if isinstance(out, dict):
                    row.update({k: out[k] for k in ("Display ID", "Title", "Status", "Not Written", "Change Note")
                                if out.get(k) is not None})
                results.append(row)
            done = sum(1 for r in results if r["Result"] == "updated")
            return {"Updated": done, "Failed": len(results) - done, "Results": results}

        # Title / name: whichever word the agent used for the item's name.
        if operation in ("create", "update"):
            if resource in _TITLED and not d.get("title") and d.get("name"):
                d = {**{k: v for k, v in d.items() if k != "name"}, "title": d["name"]}
            elif resource in _NAMED and not d.get("name") and d.get("title"):
                d = {**{k: v for k, v in d.items() if k != "title"}, "name": d["title"]}
        data = d or None
        # Task / requirement writes: every field under the name the code uses.
        task_write = resource in ("tasks", "requirements") and operation in ("create", "update")
        not_written: dict = {}
        link_under = asked = None

        def _finish(write, **kwargs):
            """Save a task / requirement, link it under its parent, and report
            anything that could not be written."""
            if operation == "update" and check_unchanged:
                _check_unchanged(kwargs["task_id"], expected_changed, h)
            result = _save_task(write, kwargs, not_written, asked)
            result = _keep_dates(result, kwargs, h, acting_email, not_written)
            if link_under:
                result = _link_under(result, link_under, h, acting_email, not_written)
            result = _record_change(result, kwargs)
            return _with_not_written(result, not_written)

        def _record_change(result, kwargs):
            """Add a comment naming the person (and the approver) on every change made through the agent."""
            if not isinstance(result, dict):
                return result
            text = _change_note("Changed" if operation == "update" else "Created", kwargs, acting_email, approver)
            return _with_note(result, _post_note(h, result.get("ID") or kwargs.get("task_id"), text, acting_email))

        def _by(what):
            """One-line note: "<what> via AI agent by <person>[, approved by <approver>]"."""
            line = f"{what} via AI agent by {_person_name(acting_email)}"
            return line + (f", approved by {approver}" if approver not in (None, "") else "")

        def _delete_task_traced(item_id):
            """Delete a task / requirement and say what it was; its own comments go with it, so a
            sub-task's deletion is recorded on its parent."""
            try:
                gone = client.get_task(h.token, item_id, h.base_url, project_id=project_id)
            except Exception:  # noqa: BLE001 — delete by the ID given, as before
                gone = None
            result = client.delete_task(token=h.token, task_id=(gone or {}).get("ID") or item_id,
                                        base_url=h.base_url, user_email=acting_email)
            if not gone:
                return result
            result = {**result, "Deleted": {"Display ID": gone.get("Display ID"), "Title": gone.get("Title"),
                                            "Type": gone.get("Type")}} if isinstance(result, dict) else result
            if gone.get("Parent ID"):
                result = _with_note(result, _post_note(h, gone["Parent ID"], _by(
                    f"{gone.get('Type') or 'Item'} {gone.get('Display ID')} \"{gone.get('Title')}\" deleted"),
                    acting_email))
            return result
        check_unchanged, expected_changed, approver = False, None, None
        if operation in ("create", "update", "delete") and not task_write:
            d = dict(d)
            for key in _APPROVER_KEYS:
                if key in d:
                    approver = d.pop(key)
        if task_write:
            ensure_writes_enabled()
            d = dict(d)
            for key in _UNCHANGED_KEYS:
                if key in d:
                    check_unchanged, expected_changed = True, d.pop(key)
            for key in _APPROVER_KEYS:
                if key in d:
                    approver = d.pop(key)
            d, not_written = _task_write_data(d)
            if operation == "update" and not any(
                    v is not None for k, v in d.items() if k != "project_id"):
                raise ValueError(
                    "Nothing to update: none of the data keys is a field this tool writes. "
                    + "; ".join(f"{k}: {why}" for k, why in not_written.items())
                    if not_written else "data is required for update operation (the fields to change)")
            if resource == "tasks" and operation == "create" and not d.get("task_type") and task_type:
                d = {**d, "task_type": task_type}  # the task_type argument, not repeated in data

        if resource == "task_tags" and operation in ("create", "update") and \
                _TEST_CASE_ID.match(str(resource_id or d.get("task_id") or "").strip()):
            ensure_writes_enabled()
            return _test_case_tags_unavailable(operation)
        # Writes may name a task / test case by display ID ("3-60729",
        # "8-1-1380"): resolve it to the UUID the API needs, once, up front.
        if (resource, operation) in _TASK_ID_CALLS | _TEST_CASE_ID_CALLS:
            ensure_writes_enabled()
            to_uuid = ((lambda v: _task_uuid(v, project_id or d.get("project_id"), h))
                       if (resource, operation) in _TASK_ID_CALLS else (lambda v: _test_case_uuid(v, h)))
            key = "task_id" if (resource, operation) in _TASK_ID_CALLS else "test_case_id"
            if resource_id:
                resource_id = to_uuid(resource_id)
            elif d.get(key):
                d = {**d, key: to_uuid(d[key])}
            task_project = project_id or d.get("project_id")
            if resource == "task_relations" and d.get("relation_task_id"):
                d = {**d, "relation_task_id": _task_uuid(d["relation_task_id"], task_project, h,
                                                         required=False)}
            if resource == "test_case_links" and d.get("requirement_id"):
                d = {**d, "requirement_id": _task_uuid(d["requirement_id"], task_project, h,
                                                       required=False)}
        if task_write:
            # The item's own project (an update may come without one), for the
            # parent / sprint / team / scope / assignee lookups below.
            asked = d.get("assignee_id")
            if asked is not None and str(asked).strip().lower() in _NO_ASSIGNEE:
                # "Unassigned": leave it out of a create; clear it on an update.
                d = {k: v for k, v in d.items() if k != "assignee_id"}
                if operation == "update":
                    d["extra_fields"] = {**(d.get("extra_fields") or {}), "assigneeId": None}
                asked = None
            needs_project = asked is not None or any(
                d.get(k) not in (None, "") for k in ("timebox", "team", "scope", "parent_id"))
            item_project = project_id or (_task_project(resource_id, h)
                                          if operation == "update" and needs_project else None)
            # The item's type: a create's is given (a bad one is refused —
            # nothing can be created without it); an update's is read only
            # when a status label or a parent needs it.
            if operation == "create":
                kind = d.get("task_type") or ("Requirement" if resource == "requirements" else None)
                type_code = client.resolve_task_type_code(kind) if kind else None
            else:
                needs_type = d.get("parent_id") or (
                    d.get("status") not in (None, "") and str(d["status"]).strip().upper() not in client._KNOWN_STATUS_CODES)
                kind = d.get("task_type") or (_task_raw(resource_id, h).get("type") if needs_type else None)
                try:
                    type_code = client.resolve_task_type_code(kind) if kind else None
                except ValueError as exc:
                    not_written["task_type"], type_code = f"not set: {exc}", None
                    d = {k: v for k, v in d.items() if k != "task_type"}
            if d.get("parent_id"):
                try:
                    parent = _task_uuid(d["parent_id"], item_project, h, required=False)
                except (ValueError, client.NotFound, client.Ambiguous) as exc:
                    not_written["parent_id"] = f"not linked: {exc}"
                    d = {k: v for k, v in d.items() if k != "parent_id"}
                else:
                    d = {**d, "parent_id": parent}
                    # Only a sub-task (or a checklist item, under its quality
                    # gate) takes a parent ID; anything else is linked under its
                    # parent by a relation once it is saved.
                    if type_code not in _PARENT_IN_BODY:
                        link_under, d = parent, {k: v for k, v in d.items() if k != "parent_id"}
            if operation == "create" and type_code in _PARENT_IN_BODY and not d.get("parent_id"):
                # CALM has no sub-task without its parent (SAP: "Invalid parent task
                # id"), no checklist item without its quality gate.
                raise ValueError(
                    f"{_PARENT_IN_BODY[type_code]}: pass parent_id (its ID or display ID)"
                    + (f" — {not_written['parent_id']}" if "parent_id" in not_written else "")
                    + ". Nothing was created.")
            if operation == "create" and type_code in _NOT_CREATABLE:
                raise ValueError(_NOT_CREATABLE[type_code] + " Nothing was created.")
            d = _resolve_task_refs(d, item_project, h, not_written)
            d = _checked_values(d, type_code, not_written)
            if asked is not None:
                d = {**d, "assignee_id": _assignee(asked, item_project, h)}
            if operation == "update" and not link_under and not any(
                    v is not None for k, v in d.items() if k not in ("project_id", "extra_fields")) \
                    and not d.get("extra_fields"):
                raise ValueError("Nothing was changed — no value given could be written: "
                                 + "; ".join(f"{k}: {why}" for k, why in not_written.items()))

        # Any list: options the resource doesn't read itself filter, count and page
        # the full list here, with a Check — never silently ignored.
        if operation == "list" and resource not in _OWN_LIST_RESOURCES:
            own = _LIST_OWN_KEYS.get(resource, set())
            extra = {k: v for k, v in d.items() if v is not None and k != "project_id"
                     and (k == "summarize_by" if own is None else k not in own)}
            if extra:
                rest = {k: v for k, v in d.items() if k not in extra}
                rows = _calm_resource(h, resource, operation, project_id, resource_id, task_type,
                                      rest, user_email)
                return _list_answer(resource, rows, extra)

        # Route to appropriate client function based on resource type
        if resource == "projects":
            if operation == "list":
                return client.get_projects(h.token, h.base_url)
            elif operation == "create":
                ensure_writes_enabled()
                if not d.get("name"):
                    raise ValueError("data must include 'name' for create operation")
                return client.create_project(
                    token=h.token,
                    name=d.get("name"),
                    program_id=d.get("program_id"),
                    deployment_plan_id=d.get("deployment_plan_id"),
                    extra_fields=d.get("extra_fields"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                if not data:
                    raise ValueError("data is required for update operation")
                return client.update_project(
                    token=h.token,
                    project_id=resource_id,
                    name=d.get("name"),
                    program_id=d.get("program_id"),
                    deployment_plan_id=d.get("deployment_plan_id"),
                    if_match=d.get("if_match"),
                    extra_fields=d.get("extra_fields"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                raise ValueError("Delete operation not supported for projects")
            elif operation == "get":
                projects = client.get_projects(h.token, h.base_url)
                try:
                    return _pick_one("projects", projects, resource_id)
                except client.NotFound:
                    # Part of a name ("Syntax Sugar") that fits exactly one project.
                    want = " ".join(str(resource_id or "").split()).lower()
                    hits = [pr for pr in projects if isinstance(pr, dict) and want
                            and want in " ".join(str(pr.get("Name") or "").split()).lower()]
                    if len(hits) == 1:
                        return hits[0]
                    if hits:
                        raise client.Ambiguous(
                            f"{len(hits)} projects match '{resource_id}': "
                            + "; ".join(f"{pr.get('Name')} ({pr.get('ID')})" for pr in hits[:10])
                            + " — pass the full name or ID.", hits[:10]) from None
                    raise
            else:
                raise ValueError(f"Unknown operation '{operation}' for projects")

        elif resource == "tasks":
            if operation == "list":
                # Validate every option before paying for the read.
                opts, project_id, task_type = _task_list_options(d, project_id, task_type)
                if not project_id:
                    raise ValueError("project_id is required for tasks")
                # "Task" / "tasks" means every task type here (Lutron, 2026-11-09: task_type
                # "Task" kept only Project Tasks, 1 of the person's 8 overdue tasks).
                every_type_word = task_type if client.means_every_task_type(task_type) else None
                if every_type_word:
                    task_type = None
                summarize = opts.get("summarize_by") is not None
                if summarize:
                    client.check_summary_fields(opts["summarize_by"])
                    if "top" in opts or "skip" in opts:
                        raise ValueError("top / skip do not apply to summarize_by (a summary is "
                                         "already small) — drop them")
                    if opts.get("relations"):
                        raise ValueError("relations adds each task's predecessors / successors to rows; "
                                         "it does not apply to summarize_by — drop one of them")
                if opts.get("fields") is not None:
                    client.select_task_fields([], opts["fields"])
                all_rows = client.get_tasks(
                    project_id, h.token, h.base_url, task_type=task_type, tag=opts.get("tag")
                )
                read = len(all_rows)
                all_rows = list({r.get("ID") or id(r): r for r in all_rows}.values())
                duplicates = read - len(all_rows)
                # A task is a task: without task_type, only CALM's task types. Requirements,
                # defects, risks, quality gates, checklist items are counted apart and
                # reported (never mixed in, never dropped unseen).
                others: list = []
                if not task_type:
                    others = [r for r in all_rows if r.get("Type") not in client.TASK_ITEM_TYPES]
                    if others:
                        all_rows = [r for r in all_rows if r.get("Type") in client.TASK_ITEM_TYPES]
                timebox, team = opts.get("timebox"), opts.get("team")
                cannot = client.unresolved_filters(all_rows, timebox=timebox, team=team)
                if cannot:
                    raise ValueError(
                        "The sprint/team names could not be looked up just now (SAP did not "
                        "answer the name lookup), so these name filters cannot be matched: "
                        + "; ".join(f"{k}: {v['cannot match']} (IDs present: {v['IDs present']})"
                                    for k, v in cannot.items())
                        + ". Try again in a moment, or filter by ID."
                    )
                rows = client.filter_tasks(all_rows, timebox=timebox, team=team)
                left_out: dict = {}
                unmatched = client.unmatched_filters(all_rows, timebox=timebox, team=team)
                if unmatched:
                    client.classify_unmatched(unmatched, project_id, h.token, h.base_url)
                filters: dict = {}
                if opts.get("where"):
                    # Judged on the whole project, so "nobody by that name" and "two
                    # people by that name" are told apart from "none in this sprint".
                    matched, missed = client.where_tasks(all_rows, opts["where"])
                    keep = {id(r) for r in matched}
                    rows = [r for r in rows if id(r) in keep]
                    unmatched.update(missed)
                    filters.update(opts["where"])
                if "done" in opts:  # done=false: anything not finished ("open" in the everyday sense)
                    rows = [r for r in rows if (r.get("Status") in client.TASK_FINAL_STATUSES) == opts["done"]]
                    filters["done"] = opts["done"]
                bounds = {k: opts[k] for k in _DUE_KEYS if k in opts}
                no_due = sum(1 for r in rows if not r.get("DueDate")) if ("overdue" in opts or bounds) else 0
                if "overdue" in opts:
                    as_of = (date.fromisoformat(opts["as_of"]) if opts.get("as_of")
                             else datetime.now(timezone.utc).date())
                    # Past due but never overdue in CALM: say how many, never drop them unseen.
                    day = as_of.isoformat()
                    obsolete = sum(1 for r in rows if r.get("Obsolete") and r.get("DueDate")
                                   and str(r["DueDate"])[:10] < day
                                   and r.get("Status") not in client.TASK_FINAL_STATUSES)
                    if obsolete:
                        left_out["Obsolete Not Counted"] = obsolete
                    rows = client.overdue_tasks(rows, opts["overdue"], as_of)
                    filters.update(overdue=opts["overdue"], as_of=as_of.isoformat())
                    # The rule in words, so an answer is reported under CALM's meaning and
                    # never quietly redefined (Lutron, 2026-11-04: as_of moved back a day,
                    # then "overdue" swapped for "due yesterday").
                    filters["Overdue Means"] = (
                        f"due before {as_of.isoformat()} (due {(as_of - timedelta(days=1)).isoformat()} or "
                        "earlier) and not Done / Not Relevant, not obsolete — CALM's own rule. A task due "
                        "yesterday is overdue today."
                        if opts["overdue"] else
                        f"the rest: not overdue on {as_of.isoformat()} under CALM's rule")
                if bounds:
                    rows, _ = client.due_between(rows, bounds)
                    filters.update(bounds)
                if opts.get("changed_since"):
                    # A task never changed since it was created counts by its creation.
                    since = opts["changed_since"]
                    rows = [r for r in rows if str(r.get("Last Changed") or r.get("Created") or "")[:10] >= since]
                    filters["changed_since"] = since
                search = opts.get("search")
                if search is not None:
                    rows = client.search_tasks(rows, search)
                # CALM hides obsolete tasks and never counts them (its analytics skips
                # all of them): leave them out unless asked for, and say how many.
                hidden = 0
                if not opts.get("include_obsolete") and "Obsolete" not in (opts.get("where") or {}):
                    hidden = sum(1 for r in rows if r.get("Obsolete"))
                    rows = [r for r in rows if not r.get("Obsolete")]
                if hidden:
                    left_out["Obsolete Not Counted"] = left_out.get("Obsolete Not Counted", 0) + hidden
                # Proof nothing was dropped on the way: every task SAP returned was
                # read, and the answer counts the ones that match, server-side.
                check: dict = {"Tasks Read": read, "Matched": len(rows)}
                if every_type_word:
                    check["Task Types"] = (f"task_type {every_type_word!r} means every task type (Project Task, "
                                           "User Story, Sub-task, Roadmap Task); task_type='Project Task' for "
                                           "only those")
                if others:
                    check["Not Tasks, Not Included"] = dict(sorted(Counter(str(r.get("Type")) for r in others).items()))
                    if search is not None:
                        hits = client.search_tasks(others, search)
                        if hits:
                            check["Other Items Matching Search"] = [
                                {"Display ID": r.get("Display ID"), "Type": r.get("Type"), "Title": r.get("Title")}
                                for r in hits[:10]]
                    check["How To Include"] = ("resource='requirements' for requirements; task_type='Defect' / "
                                               "'Risk' / 'Quality Gate' / 'Checklist Item' for the others")
                if duplicates:
                    check["Duplicate Rows Removed"] = duplicates
                if filters or summarize:
                    check["By Type"] = dict(sorted(Counter(str(r.get("Type")) for r in rows).items()))
                check.update(left_out)
                if no_due:
                    check["Tasks Without Due Date"] = no_due
                    check["Note"] = ("A task with no due date is never overdue and never in a due-date "
                                     "range; these are counted here so none goes missing unseen.")
                if summarize:
                    result = client.summarize_tasks(rows, opts["summarize_by"])
                    if filters:
                        result["Filters"] = filters
                    if search is not None:
                        result["Search"] = search
                    if unmatched:
                        result["Filter Values With No Tasks"] = unmatched
                    check["Groups Add Up"] = (sum(g["Tasks"] for g in result["Groups"])
                                              == result.get("Group Memberships", len(rows))
                                              and result["Total Tasks"] == len(rows))
                    result["Check"] = check
                    return result
                if unmatched and not rows and client.unknown_filter_values(unmatched):
                    raise ValueError("No tasks match the filter. " + _filter_report(unmatched))
                skip, top = _page_bounds(opts)
                if top is None and search is not None:
                    top = TASK_SEARCH_DEFAULT_TOP
                if opts.get("relations"):
                    # One relations read per task: a page at a time.
                    top = min(top or TASK_RELATIONS_PAGE, LIST_ROW_LIMIT)
                total = len(rows)
                rows = rows[skip:skip + top] if top is not None else rows[skip:]
                if opts.get("fields") is not None:
                    rows = client.select_task_fields(rows, opts["fields"])
                if opts.get("relations"):
                    rows = [dict(r) for r in rows]
                    not_read = client.add_task_links(
                        h.token, rows, {r.get("ID"): r.get("Display ID") or r.get("ID") for r in all_rows + others},
                        h.base_url)
                    check["Relations"] = ("Predecessors / Successors are display IDs; Other Relations keep "
                                          "SAP's code (e.g. 0 = an item linked under a requirement)")
                    if not_read:
                        check["Relations Not Read"] = not_read
                if opts.get("completed_on"):
                    # CALM's Actual Completion Date is not in the Tasks API; its task
                    # analytics has it (actualCompDate), as of the last daily snapshot.
                    rows = [dict(r) for r in rows]
                    done_on: dict = {}
                    snapshot = None
                    for a in client.get_analytics(h.token, "DP_TASKS", h.base_url, project_id=project_id):
                        if a.get("taskGUID") and a.get("actualCompDate"):
                            done_on[a["taskGUID"]] = a["actualCompDate"]
                        snapshot = snapshot or a.get("Snapshot")
                    for r in rows:
                        r["Completed On"] = done_on.get(r.get("ID"))
                    check["Completed On"] = (f"CALM's Actual Completion Date from its analytics snapshot of "
                                             f"{snapshot or 'unknown date'}: a task finished since then shows "
                                             "none yet")
                if top is None and not unmatched and not filters and not skip and not hidden and not others:
                    return rows
                # Shaped answer: say how much there is, not just what fits.
                result: dict = {"Total Matching": total, "Returned": len(rows)}
                if filters:
                    result["Filters"] = filters
                result["Check"] = {**check, "Returned": len(rows), "Not Returned": total - len(rows)}
                if search is not None:
                    result["Search"] = search
                if skip or len(rows) < total:
                    result["Note"] = (
                        f"Showing tasks {skip + 1 if rows else skip}-{skip + len(rows)} of {total} matching"
                        + (" (best matches first)" if search is not None else "")
                        + ". Narrow the filters, or page on with skip."
                    )
                    if skip + len(rows) < total:
                        result["Next Skip"] = skip + len(rows)
                elif search is not None and not total:
                    result["Note"] = "No task in this project matches the search."
                if unmatched:
                    result["Filter Values With No Tasks"] = unmatched
                result["Tasks"] = rows
                return result
            elif operation == "create":
                ensure_writes_enabled()
                if not project_id:
                    raise ValueError("project_id is required for tasks (the project's ID or name)")
                if not d.get("title"):
                    raise ValueError("data must include 'title' for create operation")
                if not d.get("task_type"):
                    raise ValueError("task_type is required to create a task — e.g. 'Project Task', "
                                     "'User Story' or 'Sub-task' (the task_type argument, or in data)")
                return _finish(client.create_task,
                    token=h.token,
                    project_id=project_id,
                    title=d.get("title"),
                    task_type=d.get("task_type"),
                    status=d.get("status"),
                    start_date=d.get("start_date"),
                    due_date=d.get("due_date"),
                    assignee_id=d.get("assignee_id"),
                    description=d.get("description"),
                    priority_id=d.get("priority_id"),
                    external_id=d.get("external_id"),
                    parent_id=d.get("parent_id"),
                    extra_fields=_task_extra(d),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                return _finish(client.update_task,
                    token=h.token,
                    task_id=resource_id,
                    title=d.get("title"),
                    task_type=d.get("task_type"),
                    status=d.get("status"),
                    start_date=d.get("start_date"),
                    due_date=d.get("due_date"),
                    assignee_id=d.get("assignee_id"),
                    description=d.get("description"),
                    priority_id=d.get("priority_id"),
                    external_id=d.get("external_id"),
                    obsolete=d.get("obsolete"),
                    extra_fields=_task_extra(d, updating=True),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return _delete_task_traced(resource_id)
            elif operation == "get":
                if not resource_id:
                    raise ValueError("resource_id is required for get: the task's ID (UUID) or display ID")
                return client.get_task(h.token, resource_id, h.base_url, project_id=project_id)
            else:
                raise ValueError(f"Unknown operation '{operation}' for tasks")

        elif resource == "requirements":
            if operation == "list":
                if not project_id:
                    raise ValueError("project_id is required for requirements")
                # Requirements are tasks with type="Requirement": same filters and counts.
                return _calm_resource(h, "tasks", "list", project_id, None, "Requirement", d, user_email)
            elif operation == "create":
                ensure_writes_enabled()
                if not project_id:
                    raise ValueError("project_id is required for requirements (the project's ID or name)")
                if not d.get("title"):
                    raise ValueError("data must include 'title' for create operation")
                return _finish(client.create_task,
                    token=h.token,
                    project_id=project_id,
                    title=d.get("title"),
                    task_type=d.get("task_type") or "Requirement",
                    status=d.get("status"),
                    start_date=d.get("start_date"),
                    due_date=d.get("due_date"),
                    assignee_id=d.get("assignee_id"),
                    description=d.get("description"),
                    priority_id=d.get("priority_id"),
                    external_id=d.get("external_id"),
                    parent_id=d.get("parent_id"),
                    extra_fields=_task_extra(d),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                # The type is only sent when the agent asks to change it: the item
                # may be a user story or task reached through requirements, and a
                # status label resolves against the item's real type.
                return _finish(client.update_task,
                    token=h.token,
                    task_id=resource_id,
                    task_type=d.get("task_type"),
                    title=d.get("title"),
                    status=d.get("status"),
                    start_date=d.get("start_date"),
                    due_date=d.get("due_date"),
                    assignee_id=d.get("assignee_id"),
                    description=d.get("description"),
                    priority_id=d.get("priority_id"),
                    external_id=d.get("external_id"),
                    obsolete=d.get("obsolete"),
                    extra_fields=_task_extra(d, updating=True),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return _delete_task_traced(resource_id)
            elif operation == "get":
                # By UUID: read the requirement directly. By display ID (e.g.
                # "3-60729"), external ID or title: look it up in the project.
                if resource_id and client._UUID_RE.match(str(resource_id).strip()):
                    return _typed(client.get_task(h.token, resource_id, h.base_url, project_id=project_id),
                                  resource_id)
                if not project_id:
                    raise ValueError(
                        "project_id is required to get a requirement by display ID; "
                        "or pass the requirement's ID (UUID)"
                    )
                try:
                    return _pick_one("requirements", client.get_tasks(
                        project_id, h.token, h.base_url, task_type="Requirement"), resource_id)
                except client.NotFound:
                    # Not a requirement — maybe the same ID is a user story or task:
                    # return it rather than "not found" (the agent wanted that item).
                    return _typed(client.get_task(h.token, resource_id, h.base_url,
                                                  project_id=project_id), resource_id)
            else:
                raise ValueError(f"Unknown operation '{operation}' for requirements")

        elif resource == "teams":
            if operation == "list":
                if project_id:
                    return client.get_project_teams(project_id, h.token, h.base_url)
                return client.get_teams(h.token, h.base_url)
            elif operation == "get":
                teams = (client.get_project_teams(project_id, h.token, h.base_url) if project_id
                         else client.get_teams(h.token, h.base_url))
                return _pick_one("teams", teams, resource_id)
            else:
                raise ValueError(f"Operation '{operation}' not supported for teams in Phase 1")

        elif resource == "processes":
            if operation in ("list", "get"):
                # Combined business and solution processes
                business = client.get_business_processes(h.token, h.base_url)
                solution = client.get_solution_processes(h.token, h.base_url)
                if operation == "get":
                    return _pick_one("processes", business + solution, resource_id)
                return business + solution
            else:
                raise ValueError(
                    "For write operations on processes, use 'business_processes' or 'solution_processes' "
                    "to specify which type. Use 'processes' only for read operations that return both types."
                )

        elif resource == "business_processes":
            if operation == "list":
                return client.get_business_processes(h.token, h.base_url)
            elif operation == "create":
                ensure_writes_enabled()
                if not d.get("name"):
                    raise ValueError("data must include 'name' for create operation")
                return client.create_business_process(
                    token=h.token,
                    name=d.get("name"),
                    description=d.get("description"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                if not data:
                    raise ValueError("data is required for update operation")
                return client.update_business_process(
                    token=h.token,
                    business_process_id=resource_id,
                    name=d.get("name"),
                    description=d.get("description"),
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return client.delete_business_process(
                    token=h.token,
                    business_process_id=resource_id,
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "get":
                return _pick_one("business_processes",
                                 client.get_business_processes(h.token, h.base_url), resource_id)
            else:
                raise ValueError(f"Unknown operation '{operation}' for business_processes")

        elif resource == "solution_processes":
            if operation == "list":
                return client.get_solution_processes(h.token, h.base_url)
            elif operation == "create":
                ensure_writes_enabled()
                if not d.get("name"):
                    raise ValueError("data must include 'name' for create operation")
                return client.create_solution_process(
                    token=h.token,
                    name=d.get("name"),
                    description=d.get("description"),
                    status=d.get("status"),
                    countries=d.get("countries"),
                    state=d.get("state"),
                    business_process_id=d.get("business_process_id") or (
                        _pick_one("business_processes", client.get_business_processes(h.token, h.base_url),
                                  d["business_process"])["ID"] if d.get("business_process") else None),
                    external_id=d.get("external_id"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                if not data:
                    raise ValueError("data is required for update operation")
                return client.update_solution_process(
                    token=h.token,
                    solution_process_id=resource_id,
                    name=d.get("name"),
                    description=d.get("description"),
                    status=d.get("status"),
                    countries=d.get("countries"),
                    state=d.get("state"),
                    external_id=d.get("external_id"),
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return client.delete_solution_process(
                    token=h.token,
                    solution_process_id=resource_id,
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "get":
                return _pick_one("solution_processes",
                                 client.get_solution_processes(h.token, h.base_url), resource_id)
            else:
                raise ValueError(f"Unknown operation '{operation}' for solution_processes")

        elif resource == "timeboxes":
            if operation == "list":
                if not project_id:
                    raise ValueError("project_id is required for timeboxes")
                return client.get_timeboxes(project_id, h.token, h.base_url)
            elif operation == "create":
                ensure_writes_enabled()
                if not project_id:
                    raise ValueError("project_id is required for timeboxes")
                return client.create_timebox(
                    token=h.token,
                    project_id=project_id,
                    name=d.get("name"),
                    timebox_type=_first(d, "timebox_type", "type"),
                    start_date=d.get("start_date"),
                    end_date=d.get("end_date"),
                    closed=d.get("closed"),
                    extra_fields=d.get("extra_fields"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                if not data:
                    raise ValueError("data is required for update operation")
                return client.update_timebox(
                    token=h.token,
                    timebox_id=resource_id,
                    name=d.get("name"),
                    start_date=d.get("start_date"),
                    end_date=d.get("end_date"),
                    closed=d.get("closed"),
                    extra_fields=d.get("extra_fields"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return client.delete_timebox(
                    token=h.token, timebox_id=resource_id, base_url=h.base_url, user_email=acting_email
                )
            elif operation == "get":
                if not project_id:
                    raise ValueError("project_id is required to get a timebox (sprint)")
                return _pick_one("timeboxes", client.get_timeboxes(project_id, h.token, h.base_url),
                                 resource_id)
            else:
                raise ValueError(f"Unknown operation '{operation}' for timeboxes")

        elif resource == "scopes":
            if operation == "list":
                # The scopes endpoint is tenant-wide; when a project_id is given,
                # filter to that project (each record carries "Project ID") so the
                # param is honored. Without one, return all scopes (unchanged).
                scopes = client.get_scopes(h.token, h.base_url)
                if project_id:
                    scopes = [s for s in scopes if s.get("Project ID") == project_id]
                return scopes
            elif operation == "create":
                ensure_writes_enabled()
                if not project_id:
                    raise ValueError("project_id is required for scopes")
                if not d.get("name"):
                    raise ValueError("data must include 'name' for create operation")
                return client.create_scope(
                    token=h.token,
                    project_id=project_id,
                    name=d.get("name"),
                    description=d.get("description"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                if not data:
                    raise ValueError("data is required for update operation")
                return client.update_scope(
                    token=h.token,
                    scope_id=resource_id,
                    name=d.get("name"),
                    description=d.get("description"),
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return client.delete_scope(
                    token=h.token,
                    scope_id=resource_id,
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "get":
                scopes = client.get_scopes(h.token, h.base_url)
                if project_id:
                    scopes = [s for s in scopes if s.get("Project ID") == project_id] or scopes
                return _pick_one("scopes", scopes, resource_id)
            else:
                raise ValueError(f"Unknown operation '{operation}' for scopes")

        elif resource == "test_cases":
            if operation == "list":
                return client.get_test_cases(
                    h.token,
                    h.base_url,
                    tag=d.get("tag"),
                    project_id=project_id or d.get("project_id"),
                    title_contains=d.get("title_contains"),
                )
            elif operation in ("create", "update") and any(k in d for k in _TEST_CASE_TAG_KEYS):
                ensure_writes_enabled()
                rest = {k: v for k, v in d.items() if k not in _TEST_CASE_TAG_KEYS}
                writable = ("title", "scope_id", "solution_process_id", "priority", "is_prepared")
                if operation == "update" and not any(rest.get(k) is not None for k in writable):
                    return _test_case_tags_unavailable("update")
                result = _calm_resource(h, resource, operation, project_id, resource_id, task_type,
                                        rest, user_email)
                return _with_not_written(result, {"tags": _TEST_CASE_TAGS_NOTE})
            elif operation == "create":
                ensure_writes_enabled()
                tc_project_id = project_id or d.get("project_id")
                tc_scope_id = d.get("scope_id")
                if not d.get("title"):
                    raise ValueError("data must include 'title' for create operation")
                if not tc_project_id:
                    raise ValueError("project_id is required for test_cases (pass project_id or data['project_id'])")
                if not tc_scope_id:
                    raise ValueError("data must include 'scope_id' (the API rejects a test case without one)")
                return client.create_test_case(
                    token=h.token,
                    title=d.get("title"),
                    project_id=tc_project_id,
                    scope_id=tc_scope_id,
                    solution_process_id=d.get("solution_process_id"),
                    priority=d.get("priority"),
                    is_prepared=d.get("is_prepared"),
                    activities=d.get("activities"),
                    references=d.get("references"),
                    solution_process_flow_id=d.get("solution_process_flow_id"),
                    solution_process_flow_diagram_id=d.get("solution_process_flow_diagram_id"),
                    content_package_id=d.get("content_package_id"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                if not data:
                    raise ValueError("data is required for update operation")
                return client.update_test_case(
                    token=h.token,
                    test_case_id=resource_id,
                    title=d.get("title"),
                    scope_id=d.get("scope_id"),
                    solution_process_id=d.get("solution_process_id"),
                    priority=d.get("priority"),
                    is_prepared=d.get("is_prepared"),
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return client.delete_test_case(
                    token=h.token,
                    test_case_id=resource_id,
                    force=bool(d.get("force", False)),
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "get":
                if not resource_id:
                    raise ValueError(
                        "resource_id is required for get — the test case UUID or display ID (e.g. '8-1-1380')"
                    )
                return client.get_test_case(h.token, resource_id, h.base_url)
            else:
                raise ValueError(f"Unknown operation '{operation}' for test_cases")

        elif resource == "test_plans":
            if operation not in ("list", "get"):
                raise ValueError(f"Operation '{operation}' not supported for test_plans (use list or get)")
            pid = project_id or d.get("project_id")
            try:
                if operation == "get":
                    if not resource_id:
                        raise ValueError("resource_id is required for get: the test plan's name")
                    plan = client.get_test_plan(h.token, resource_id, h.base_url, project_id=pid)
                    # summarize_by / filter over the plan's runs (e.g. Result per Scope), counted here.
                    extra = {k: v for k, v in d.items() if v is not None and k != "project_id"}
                    if not extra:
                        return plan
                    runs = _cap_rows("test runs", _list_answer("test runs", plan["Test Runs List"], extra))
                    return {**{k: v for k, v in plan.items() if k != "Test Runs List"}, **runs}
                return client.get_test_plans(h.token, h.base_url, project_id=pid)
            except RuntimeError as exc:
                if _is_not_authorized(exc):
                    # Plans come from CALM's test analytics (SAP's Test Plans API answers on
                    # no tenant), so these are the scopes that matter, not testplans.read.
                    return {
                        "status": "unavailable",
                        "supported": False,
                        "resource": "test_plans",
                        "message": (
                            "Test plans are read from SAP Cloud ALM's test analytics, which this "
                            "service key can't read: it needs calm-api.analytics.read and "
                            f"calm-api.tests.read. SAP answered: {str(exc)[:200]}"
                        ),
                    }
                raise

        elif resource == "tags":
            tag_alternative = (
                "Tags are applied to tasks, not managed as project definitions through "
                "the public API. To tag a task, use resource='task_tags', "
                "operation='update', resource_id=<task_id>, "
                "data={'tags': ['Group: Tag', ...]} — that path uses the Tasks API and "
                "works. Create new tag definitions in the SAP Cloud ALM web UI."
            )
            if operation == "list":
                if not project_id:
                    raise ValueError("project_id is required for tags")
                try:
                    return client.get_tags(project_id, h.token, h.base_url)
                except RuntimeError as exc:
                    if _is_not_authorized(exc):
                        return _capability_unavailable("tags", tag_alternative)
                    raise
            elif operation == "create":
                # SAP's public API exposes no scope for creating tag definitions,
                # so this always 403s regardless of authorization. Explain rather
                # than attempt a write that cannot succeed.
                return _capability_unavailable("tags", tag_alternative)
            elif operation in ["update", "delete"]:
                raise ValueError(f"Operation '{operation}' not supported for tags (read-only after creation)")
            elif operation == "get":
                if not project_id:
                    raise ValueError("project_id is required for tags")
                try:
                    return _pick_one("tags", client.get_tags(project_id, h.token, h.base_url), resource_id)
                except RuntimeError as exc:
                    if _is_not_authorized(exc):
                        return _capability_unavailable("tags", tag_alternative)
                    raise
            else:
                raise ValueError(f"Unknown operation '{operation}' for tags")

        elif resource == "features":
            if operation == "list":
                if not project_id:
                    raise ValueError("project_id is required for features")
                return _features_read("features", lambda: client.get_features(project_id, h.token, h.base_url))
            elif operation == "create":
                ensure_writes_enabled()
                f_project_id = project_id or d.get("project_id")
                if not f_project_id:
                    raise ValueError("project_id is required for features (pass project_id or data['project_id'])")
                if not d.get("name"):
                    raise ValueError("data must include 'name' for create operation")
                return client.create_feature(
                    token=h.token,
                    project_id=f_project_id,
                    name=d.get("name"),
                    description=d.get("description"),
                    external_id=d.get("external_id"),
                    extra_fields=d.get("extra_fields"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "get":
                if not resource_id:
                    raise ValueError("resource_id is required for get: the feature's ID (UUID) or display ID")
                service, set_name = odata_service.FEATURES
                return _odata_call("features", "get", lambda: odata_service.feature_row(
                    odata_service.get_raw(service, set_name, h.token, resource_id, h.base_url,
                                          project_id)[0], long_text=True))
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id is required for update operation")
                if not data:
                    raise ValueError("data is required for update operation")
                service, set_name = odata_service.FEATURES

                def update_feature():
                    es = odata_service.entity_set(service, set_name, h.token, h.base_url)
                    fields = dict(d.get("extra_fields") or {})
                    fields.update({k: v for k, v in d.items() if k not in ("extra_fields", "project_id")})
                    body = odata_service.body_for(es, fields)
                    return odata_service.feature_row(odata_service.update(
                        service, set_name, h.token, resource_id, body, h.base_url, project_id,
                        user_email=acting_email))
                return _odata_call("features", "update", update_feature)
            elif operation == "delete":
                raise ValueError(
                    "SAP's Features API has no delete — retire a feature by updating its "
                    "status (data={'status': '<code from resource=feature_status>'})."
                )
            else:
                raise ValueError(f"Unknown operation '{operation}' for features")

        elif resource == "documents":
            service, set_name = odata_service.DOCUMENTS
            if operation == "list":
                return _odata_call("documents", "list", lambda: odata_service.list_rows(
                    odata_service.DOCUMENTS, h.token, h.base_url, project_id=project_id, data=d))
            if operation == "get":
                if not resource_id:
                    raise ValueError("resource_id is required for get: the document's ID (UUID) or display ID (e.g. '7-109')")
                return _odata_call("documents", "get", lambda: odata_service.format_row(
                    odata_service.get_raw(service, set_name, h.token, resource_id, h.base_url,
                                          project_id)[0]))
            if operation not in ("create", "update", "delete"):
                raise ValueError(f"Unknown operation '{operation}' for documents")
            ensure_writes_enabled()
            if operation == "delete":
                if not resource_id:
                    raise ValueError("resource_id is required for delete operation")
                return _odata_call("documents", "delete", lambda: odata_service.delete(
                    service, set_name, h.token, resource_id, h.base_url, project_id,
                    user_email=acting_email))
            if not data:
                raise ValueError(f"data is required for {operation} operation")
            fields = dict(d.get("extra_fields") or {})
            fields.update({k: v for k, v in d.items() if k not in ("extra_fields", "project_id")})
            special = {k: fields.pop(k) for k in list(fields) if k in _DOC_KEYS}
            text_key = next((k for k in _DOC_BODY_KEYS if special.get(k) not in (None, "")), None)
            has_body = bool(text_key or special.get("file_path") or special.get("file_base64"))
            # Read the file / convert the text before anything is sent to SAP.
            html_body, content_report, original = (doc_content.body(
                special.get(text_key) if text_key else None, special.get("file_path"),
                special.get("file_base64"), special.get("file_name")) if has_body else (None, None, None))

            def write_document():
                es = odata_service.entity_set(service, set_name, h.token, h.base_url)
                not_written: dict = {}
                for kind in ("type", "status"):
                    key = next((k for k in (kind, f"document_{kind}") if fields.get(k) not in (None, "")), None)
                    if key:
                        fields[kind] = odata_service.code_for(service, h.token, kind, fields.pop(key), h.base_url)
                if has_body:
                    prop = next((p for p in odata_service.LONG_TEXT if p in es["props"]), None)
                    if prop:
                        fields[prop] = html_body
                    else:
                        not_written["content"] = ("this tenant's documents have no text field; "
                                                  f"fields: {sorted(es['props'])}")
                pid = project_id or d.get("project_id")
                if operation == "update":
                    if not resource_id:
                        raise ValueError("resource_id is required for update operation")
                    uuid = odata_service.resolve_uuid(service, set_name, h.token, resource_id, h.base_url, pid)
                    body = odata_service.body_for(es, fields)
                    raw = None
                    if body:
                        try:
                            raw = odata_service.update(service, set_name, h.token, uuid, body, h.base_url, pid,
                                                       user_email=acting_email)
                        except RuntimeError as exc:
                            # Live (2026-11-05): SAP's Documents API refuses any PATCH (405); its schema says a
                            # saved document can only get links, tags and its attached file. Links still go on.
                            if "HTTP 405" not in str(exc):
                                raise
                            for key in fields:
                                not_written[key] = ("SAP's Documents API can't change a saved document (it only "
                                                    "takes new links and the attached file): change it in CALM, "
                                                    "or create a new document")
                    if raw is None:
                        raw = odata_service.get_raw(service, set_name, h.token, uuid, h.base_url, pid)[0]
                    note = None
                else:
                    if "projectId" in es["props"] and "projectId" not in fields and "project_id" not in fields:
                        if not pid:
                            raise ValueError("project_id is required to create a document")
                        fields["projectId"] = pid
                    if not fields.get("title"):
                        raise ValueError("data must include 'title' for create operation")
                    body = odata_service.body_for(es, fields)
                    raw, note = odata_service.create(service, set_name, h.token, body, h.base_url,
                                                     user_email=acting_email)
                    uuid = str(raw.get(next(iter(es["key"]), "uuid")) or raw.get("uuid") or "")
                row = odata_service.format_row(raw, long_text=False)
                if note:
                    row["Note"] = note
                if content_report:
                    row["Content"] = content_report
                # Links and the attached file never undo the saved document: each
                # one that SAP refuses is reported, with the reason.
                if uuid:
                    _document_extras(es, uuid, pid or raw.get("projectId"), special, original, row, not_written)
                    # The answer shows what SAP stored, read back (status / type names, every link),
                    # not what was sent: an agent once reported the state "Active" as the status.
                    try:
                        stored = odata_service.get_raw(service, set_name, h.token, uuid, h.base_url, pid)[0]
                        row.update(odata_service.format_row(stored, long_text=False))
                    except Exception as exc:  # noqa: BLE001 — the document is saved either way
                        stored = raw
                        row["Read Back"] = f"not read back after saving: {str(exc)[:200]}"
                    if operation != "update":
                        try:
                            twins = odata_service.same_title(service, es, h.token, stored.get("projectId"),
                                                             stored.get("title"), uuid, h.base_url)
                        except Exception:  # noqa: BLE001 — only a hint; the document is saved either way
                            twins = []
                        if twins:
                            row["Same Title In Project"] = twins
                elif any(special.get(k) for k in _DOC_LINK_KEYS) or original:
                    not_written["links / file"] = "SAP did not return the new document's ID, so nothing was linked"
                return _with_not_written(row, not_written)

            def _document_extras(es, uuid, pid, special, original, row, not_written):
                linked, not_linked = [], {}

                def link(label, nav_words, field_words, value, show):
                    nav = odata_service.nav_for(es, *nav_words)
                    if not nav:
                        not_linked[label] = f"documents on this tenant have no {' '.join(nav_words)} link"
                        return
                    props = es["navs"][nav].get("props") or {}
                    try:
                        body = value(props)
                        odata_service.add_link(service, es, h.token, uuid, nav, body, h.base_url, acting_email)
                        linked.append(show)
                    except Exception as exc:  # noqa: BLE001 — reported, never undoes the document
                        not_linked[label] = str(exc)[:300]

                for t in _doc_values(special, _DOC_TASK_KEYS):
                    try:
                        task = client.get_task(h.token, str(t), h.base_url, project_id=pid)
                    except Exception as exc:  # noqa: BLE001
                        not_linked[str(t)] = str(exc)[:300]
                        continue
                    def task_body(props, task=task):
                        # Live schema (2026-11-05): {id: task UUID, type: CALM type code, e.g. CALMREQU}.
                        body = {odata_service.field_in(props, "task", "id") or ("id" if "id" in props else "taskId"):
                                task["ID"]}
                        if "type" in props:
                            body["type"] = client.TASK_TYPE_REVERSE_MAP.get(str(task.get("Type")).lower(),
                                                                            task.get("Type"))
                        return body
                    link(str(t), ("task",), (), task_body,
                         {"Type": task.get("Type"), "Display ID": task.get("Display ID"), "Title": task.get("Title")})
                for sp in _doc_values(special, ("solution_process", "solution_processes")):
                    # Live (2026-11-05): CALM links a document to a solution process inside a project
                    # scope (solutionProcessId like SP_OP_1F1_1 + scopeId + solutionScenarioId), not by
                    # the Process Authoring ID, and this key can't read a scope's processes (403).
                    not_linked[str(sp)] = ("linking a document to a solution process isn't supported yet "
                                           "(CALM links it inside a project scope); link it in CALM")
                for url in _doc_values(special, ("url", "source_url", "reference_url", "link_url")):
                    if not doc_content._safe_url(url):
                        not_linked[str(url)] = "a link must start with http:// or https://"
                        continue

                    def url_body(props, url=url):
                        body = {odata_service.field_in(props, "url") or "url": url}
                        name = next((p for p in props if p.lower() in ("name", "title", "description")), None)
                        if name:
                            body[name] = special.get("url_name") or "Source document"
                        return body
                    link(str(url), ("url",), (), url_body, {"Type": "URL", "URL": url})
                if original and special.get("attach_file", True) not in (False, "false", "no"):
                    try:
                        odata_service.upload_file(service, es, h.token, uuid, original[0], original[1], h.base_url)
                        row["File Attached"] = original[0]
                    except Exception as exc:  # noqa: BLE001
                        not_written["file"] = (f"'{original[0]}' was not attached: {str(exc)[:250]}. Attaching files "
                                               "needs SAP's Document Management Service on the CALM tenant; the "
                                               "text is in the document either way.")
                if linked:
                    row["Linked"] = linked
                if not_linked:
                    row["Not Linked"] = not_linked

            return _odata_call("documents", operation, write_document)

        elif resource == "automated_test_cases":
            service, set_name = odata_service.AUTOMATED_TEST_CASES
            if operation == "list":
                return _odata_call("automated_test_cases", "list", lambda: odata_service.list_rows(
                    odata_service.AUTOMATED_TEST_CASES, h.token, h.base_url, project_id=project_id,
                    data=d, formatter=client.automated_test_case_row))
            if operation == "get":
                if not resource_id:
                    raise ValueError("resource_id is required for get: the test case's ID (UUID) or display ID")
                return _odata_call("automated_test_cases", "get", lambda: client.automated_test_case_row(
                    odata_service.get_raw(service, set_name, h.token, resource_id, h.base_url,
                                          project_id)[0], long_text=True))
            raise ValueError(
                f"Operation '{operation}' not supported for automated_test_cases (read-only: "
                "automated test cases are created by the test automation tool)"
            )

        elif resource == "project_users":
            if operation in ("list", "get"):
                if not project_id:
                    raise ValueError("project_id is required for project_users")
                try:
                    users = client.get_project_users(project_id, h.token, h.base_url)
                    return _pick_one("project_users", users, resource_id) if operation == "get" else users
                except RuntimeError as exc:
                    if _is_not_authorized(exc):
                        return _capability_unavailable(
                            "project_users",
                            "Task assignees are available on each task (resource='tasks', "
                            "the assignee field). A full project member roster is not "
                            "exposed by the public API.",
                        )
                    raise
            else:
                raise ValueError(f"Operation '{operation}' not supported for project_users in Phase 1")

        elif resource == "customization":
            if operation in ("get", "list"):  # one config per project: list == get
                if not project_id:
                    raise ValueError("project_id is required for customization")
                try:
                    return client.get_project_customization(project_id, h.token, h.base_url)
                except RuntimeError as exc:
                    if _is_not_authorized(exc):
                        return _capability_unavailable("customization")
                    raise
            else:
                raise ValueError(f"Operation '{operation}' not supported for customization in Phase 1")

        # ------------------------------------------------------------------ #
        # Sub-entity / relationship resources (folded back in for full parity
        # with the original 75-tool surface — each maps to a client function).
        # ------------------------------------------------------------------ #
        elif resource == "task_relations":
            if operation == "create":
                ensure_writes_enabled()
                task_id = resource_id or d.get("task_id")
                if not task_id:
                    raise ValueError("resource_id (parent task_id) is required to create a task relation")
                relation_task_id = d.get("relation_task_id")
                if not relation_task_id:
                    raise ValueError("data must include 'relation_task_id'")
                kind = str(d.get("relation_type", "0")).strip()
                code = client.RELATION_CODES.get(kind.lower(), kind)
                note = None
                if code == "20":
                    # "X is T's successor" is written as "T is X's predecessor": SAP refuses
                    # most codes on create, and "2" is the one verified live.
                    task_id, relation_task_id, code = relation_task_id, task_id, "2"
                    note = "Written on the successor task as its predecessor link; both tasks show it."
                result = client.create_task_relation(
                    token=h.token,
                    task_id=task_id,
                    relation_task_id=relation_task_id,
                    relation_type=code,
                    base_url=h.base_url,
                    user_email=acting_email,
                )
                label = client.RELATION_LABELS.get(code, f"type {code}")
                try:  # people know the other task by its number, not its internal ID
                    other = client.get_task(h.token, relation_task_id, h.base_url).get("Display ID")
                except Exception:  # noqa: BLE001
                    other = None
                result = _with_note(result, _post_note(
                    h, task_id, _by(f"Link added ({label}: {other or relation_task_id})"), acting_email))
                return {**result, "Note": note} if note and isinstance(result, dict) else result
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id (relation_id) is required to delete a task relation")
                result = client.delete_task_relation(
                    token=h.token, relation_id=resource_id, base_url=h.base_url, user_email=acting_email
                )
                return _with_note(result, _post_note(h, d.get("task_id"), _by("Link removed"), acting_email)
                                  if d.get("task_id") else _no_task_note(acting_email))
            elif operation in ("get", "list"):  # a task's relations (a requirement's linked items)
                task_id = resource_id or d.get("task_id")
                if not task_id:
                    raise ValueError("resource_id (the task's ID or display ID) is required to read its relations")
                task = client.get_task(h.token, task_id, h.base_url, project_id=project_id)
                return client.get_task_relations(h.token, task["ID"], h.base_url)
            else:
                raise ValueError(f"Operation '{operation}' not supported for task_relations (use create/delete)")

        elif resource == "task_comments":
            # SAP stores a comment's words only in "text": any other key would
            # post an empty comment, so take the words from whichever key was used.
            text = next((d[k] for k in _COMMENT_TEXT_KEYS if d.get(k) not in (None, "")), None)
            if operation == "create":
                ensure_writes_enabled()
                task_id = resource_id or d.get("task_id")
                if not task_id:
                    raise ValueError("resource_id (task_id) is required to create a task comment")
                if text is None and not d.get("extra_fields"):
                    raise ValueError("data must include 'text' — the comment's words (nothing was posted)")
                return client.create_task_comment(
                    token=h.token,
                    task_id=task_id,
                    text=_added_by(text, h.signed_in_user, acting_email),
                    extra_fields=d.get("extra_fields"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id (comment_id) is required to update a task comment")
                return client.update_task_comment(
                    token=h.token,
                    comment_id=resource_id,
                    text=_added_by(text, h.signed_in_user, acting_email, "Edited"),
                    extra_fields=d.get("extra_fields"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id (comment_id) is required to delete a task comment")
                result = client.delete_task_comment(
                    token=h.token, comment_id=resource_id, base_url=h.base_url, user_email=acting_email
                )
                return _with_note(result, _post_note(h, d.get("task_id"), _by("A comment was deleted"), acting_email)
                                  if d.get("task_id") else _no_task_note(acting_email))
            elif operation in ("get", "list"):  # a task's comments
                task_id = resource_id or d.get("task_id")
                if not task_id:
                    raise ValueError("resource_id (the task's ID or display ID) is required to read its comments")
                task = client.get_task(h.token, task_id, h.base_url, project_id=project_id)
                return client.get_task_comments(h.token, task["ID"], h.base_url)
            else:
                raise ValueError(f"Operation '{operation}' not supported for task_comments (use create/update/delete)")

        elif resource == "task_tags":
            # Setting a task's tags is a replace operation; accept create or update.
            if operation in ("update", "create"):
                ensure_writes_enabled()
                task_id = resource_id or d.get("task_id")
                if not task_id:
                    raise ValueError("resource_id (task_id) is required to set task tags")
                tags = d.get("tags")
                if tags is None:
                    raise ValueError("data must include 'tags' (a list like ['Group: Tag', ...])")
                # Validate against the project's configured tags so unknown tags
                # raise a clear error instead of being silently dropped by CALM.
                # Pass project_id to enable validation (skip only if caller opts
                # out with data={'skip_validation': True}).
                if project_id and not d.get("skip_validation"):
                    _validate_task_tags(tags, project_id, h.token, h.base_url)
                result = client.set_task_tags(
                    token=h.token, task_id=task_id, tags=tags, base_url=h.base_url, user_email=acting_email
                )
                result = _tags_kept(result, task_id, tags, h)
                shown = ", ".join(map(str, tags)) if isinstance(tags, (list, tuple)) else str(tags)
                return _with_note(result, _post_note(h, task_id, _by(f"Tags set to: {shown or '(none)'}"),
                                                     acting_email))
            elif operation in ("get", "list"):  # read a task's tags
                task_id = resource_id or d.get("task_id")
                if not task_id:
                    raise ValueError("resource_id (task ID or display ID) is required to read task tags")
                task = client.get_task(h.token, task_id, h.base_url, project_id=project_id)
                return {"Task ID": task["ID"], "Display ID": task["Display ID"],
                        "Title": task["Title"], "Tags": task["Tags"]}
            else:
                raise ValueError(f"Operation '{operation}' not supported for task_tags (use update to set tags)")

        elif resource == "test_actions":
            if operation == "create":
                ensure_writes_enabled()
                activity_id = resource_id or d.get("activity_id")
                if not activity_id:
                    raise ValueError("resource_id (activity_id) is required to create a test action")
                if not d.get("title"):
                    raise ValueError("data must include 'title' for create operation")
                return client.create_test_action(
                    token=h.token,
                    activity_id=activity_id,
                    title=d.get("title"),
                    description=d.get("description") or d.get("instructions"),
                    expected_result=_first(d, "expected_result", "expectedResult", "expected"),
                    sequence=d.get("sequence"),
                    is_evidence_required=_first(d, "is_evidence_required", "isEvidenceRequired"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id (action_id) is required to update a test action")
                return client.update_test_action(
                    token=h.token,
                    action_id=resource_id,
                    title=d.get("title"),
                    description=d.get("description"),
                    expected_result=d.get("expected_result"),
                    sequence=d.get("sequence"),
                    is_evidence_required=d.get("is_evidence_required"),
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id (action_id) is required to delete a test action")
                return client.delete_test_action(
                    token=h.token,
                    action_id=resource_id,
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation in ("get", "list"):  # read through the test case
                tc_id = d.get("test_case_id") or resource_id
                if not tc_id:
                    raise ValueError("resource_id (the test case's ID or display ID) is required to read test_actions")
                try:
                    tc = client.get_test_case(h.token, tc_id, h.base_url)
                except client.NotFound as exc:
                    raise client.NotFound(f"{exc} — {resource} are read through their test case: pass "
                                          "the test case's ID or display ID as resource_id") from exc
                except ValueError as exc:
                    raise ValueError(f"{exc} — test_actions are read through their test case: pass the "
                                     "test case's ID or display ID as resource_id") from exc
                return {"Test Case ID": tc["ID"], "Display ID": tc["Display ID"], "Title": tc["Title"],
                        "Steps": tc["Steps"]}
            else:
                raise ValueError(f"Operation '{operation}' not supported for test_actions (use create/update/delete)")

        elif resource == "test_activities":
            if operation == "update":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id (activity_id) is required to update a test activity")
                return client.update_test_activity(
                    token=h.token,
                    activity_id=resource_id,
                    title=d.get("title"),
                    sequence=d.get("sequence"),
                    is_in_scope=d.get("is_in_scope"),
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation == "delete":
                ensure_writes_enabled()
                if not resource_id:
                    raise ValueError("resource_id (activity_id) is required to delete a test activity")
                return client.delete_test_activity(
                    token=h.token,
                    activity_id=resource_id,
                    if_match=d.get("if_match"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            elif operation in ("get", "list"):  # read through the test case
                tc_id = d.get("test_case_id") or resource_id
                if not tc_id:
                    raise ValueError("resource_id (the test case's ID or display ID) is required to read test_activities")
                try:
                    tc = client.get_test_case(h.token, tc_id, h.base_url)
                except client.NotFound as exc:
                    raise client.NotFound(f"{exc} — {resource} are read through their test case: pass "
                                          "the test case's ID or display ID as resource_id") from exc
                except ValueError as exc:
                    raise ValueError(f"{exc} — test_activities are read through their test case: pass the "
                                     "test case's ID or display ID as resource_id") from exc
                return {"Test Case ID": tc["ID"], "Display ID": tc["Display ID"], "Title": tc["Title"],
                        "Activities": tc["Activities"]}
            else:
                raise ValueError(f"Operation '{operation}' not supported for test_activities (use update/delete)")

        elif resource == "scope_assignments":
            if operation == "update":
                ensure_writes_enabled()
                assignments = d.get("assignments")
                if not assignments:
                    raise ValueError("data must include 'assignments' (a non-empty list)")
                return client.update_scope_assignments(
                    token=h.token, assignments=assignments, base_url=h.base_url, user_email=acting_email
                )
            else:
                raise ValueError(f"Operation '{operation}' not supported for scope_assignments (use update)")

        elif resource == "scenario_versions":
            # Assigning solution-scenario versions to a scope.
            if operation in ("create", "update"):
                ensure_writes_enabled()
                scope_id = resource_id or d.get("scope_id")
                if not scope_id:
                    raise ValueError("resource_id (scope_id) is required to assign scenario versions")
                version_ids = d.get("version_ids")
                if not version_ids:
                    raise ValueError("data must include 'version_ids' (a non-empty list)")
                return client.assign_scenario_versions(
                    token=h.token,
                    scope_id=scope_id,
                    version_ids=version_ids,
                    base_url=h.base_url,
                    user_email=acting_email,
                )
            else:
                raise ValueError(f"Operation '{operation}' not supported for scenario_versions (use create)")

        elif resource == "test_case_links":
            # Linking a test case to a requirement for traceability.
            if operation == "create":
                ensure_writes_enabled()
                test_case_id = resource_id or d.get("test_case_id")
                if not test_case_id:
                    raise ValueError("resource_id (test_case_id) is required to link a test case")
                requirement_id = d.get("requirement_id")
                if not requirement_id:
                    raise ValueError("data must include 'requirement_id'")
                result = client.link_test_case_to_requirement(
                    token=h.token,
                    test_case_id=test_case_id,
                    requirement_id=requirement_id,
                    link_type=d.get("link_type", "covers"),
                    base_url=h.base_url,
                    user_email=acting_email,
                )
                return _with_note(result, _post_note(
                    h, requirement_id, _by(f"Test case {test_case_id} linked"), acting_email))
            elif operation in ("get", "list"):  # read through the test case
                tc_id = d.get("test_case_id") or resource_id
                if not tc_id:
                    raise ValueError("resource_id (the test case's ID or display ID) is required to read test_case_links")
                try:
                    tc = client.get_test_case(h.token, tc_id, h.base_url)
                except client.NotFound as exc:
                    raise client.NotFound(f"{exc} — {resource} are read through their test case: pass "
                                          "the test case's ID or display ID as resource_id") from exc
                except ValueError as exc:
                    raise ValueError(f"{exc} — test_case_links are read through their test case: pass the "
                                     "test case's ID or display ID as resource_id") from exc
                return {"Test Case ID": tc["ID"], "Display ID": tc["Display ID"], "Title": tc["Title"],
                        "Linked Tasks": tc["Linked Tasks"]}
            else:
                raise ValueError(f"Operation '{operation}' not supported for test_case_links (use create)")

        elif resource == "analytics":
            # Aggregated analytics rows (status breakdowns, readiness %, effort/
            # story-point sums) without paging every task. provider defaults to
            # DP_TASKS; DP_PROJECTS and DP_FEATURES are also available.
            if operation in ("list", "get"):
                provider = d.get("provider", "DP_TASKS")
                where = d.get("filter") or d.get("where")
                if where is not None and not isinstance(where, dict):
                    raise ValueError('data.filter must be an object of dimension: value, e.g. {"timebox": "Sprint 1"}')
                summarize = d.get("summarize_by")
                skip, top = _page_bounds({k: d[k] for k in ("top", "skip", "offset") if d.get(k) is not None})
                if summarize is not None and (top or skip):
                    raise ValueError("top / skip do not apply to summarize_by (a summary is already small) — drop them")
                try:
                    rows = client.get_analytics(
                        h.token,
                        provider=provider,
                        base_url=h.base_url,
                        top=skip + top if top is not None else None,
                        project_id=project_id or d.get("project_id"),
                        raw_filter=d.get("raw_filter"),
                        where=where,
                    )
                    if where and not rows:
                        _check_analytics_dims(h, provider, where)
                    if summarize is not None:
                        return _analytics_summary(rows, summarize)
                    return rows[skip:]
                except RuntimeError as exc:
                    if "is not defined in type" in str(exc):
                        # The DataSet stores dimensions pivoted, so SAP can't filter on them.
                        _check_analytics_dims(h, provider, {}, sap_error=str(exc))
                    if _is_not_authorized(exc):
                        return {
                            "status": "unavailable",
                            "supported": False,
                            "resource": "analytics",
                            "provider": d.get("provider", "DP_TASKS"),
                            "message": (
                                f"The analytics provider '{d.get('provider', 'DP_TASKS')}' "
                                "requires a scope the connected service key is not granted. "
                                "DP_TASKS and DP_PROJECTS work with the standard analytics "
                                "scopes; the others need their own scope on the key's BTP "
                                "service instance: DP_FEATURES calm-api.features.read, "
                                "DP_TESTS calm-api.tests.read, DP_REQUIREMENTS the "
                                "requirements scope."
                            ),
                        }
                    raise
            else:
                raise ValueError(f"Operation '{operation}' not supported for analytics (use list)")

        elif resource == "team_roles":
            # Roles and staffed members of a team (resource_id = team_id).
            if operation in ("list", "get"):
                team_id = resource_id or d.get("team_id")
                if not team_id:
                    raise ValueError("resource_id (team_id) is required for team_roles; get it from resource='teams'")
                return client.get_team_roles(team_id, h.token, h.base_url)
            else:
                raise ValueError(f"Operation '{operation}' not supported for team_roles (use list)")

        elif resource == "feature_status":
            if operation in ("list", "get"):
                rows = _features_read("feature_status", lambda: client.get_feature_status(h.token, h.base_url))
                return _pick_one("feature_status", rows, resource_id) if operation == "get" and resource_id else rows
            else:
                raise ValueError(f"Operation '{operation}' not supported for feature_status (use list)")

        elif resource == "feature_priorities":
            if operation in ("list", "get"):
                rows = _features_read("feature_priorities", lambda: client.get_feature_priorities(h.token, h.base_url))
                return _pick_one("feature_priorities", rows, resource_id) if operation == "get" and resource_id else rows
            else:
                raise ValueError(f"Operation '{operation}' not supported for feature_priorities (use list)")

        elif resource == "deliverables":
            if operation not in ("list", "get"):
                raise ValueError(f"Operation '{operation}' not supported for deliverables (use list or get)")
            if not project_id:
                raise ValueError("project_id is required for deliverables")
            found = client.get_deliverables(project_id, h.token, h.base_url)
            phases = (client._id_name_map(lambda: client.get_timeboxes(project_id, h.token, h.base_url), "phase")
                      if any(r.get("Phase ID") for r in found) else {})
            rows = [{"ID": r["ID"], "Name": r["Name"], "Phase": phases.get(r["Phase ID"]),
                     "Phase ID": r["Phase ID"], "Custom": r["Custom"], "Deactivated": r["Deactivated"]}
                    for r in found]
            return _pick_one("deliverables", rows, resource_id) if operation == "get" and resource_id else rows

        else:
            raise ValueError(f"Unknown resource type: {resource}")
