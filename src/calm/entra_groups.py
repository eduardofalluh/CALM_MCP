"""Who may use a client's SAP Cloud ALM, from its project team in Microsoft 365.

``CALM_TENANT_<NAME>_ALLOWED_GROUPS`` lists Microsoft Entra group object IDs: the project's
Team / Microsoft 365 group (the one behind its SharePoint), or a group made for it. A
verified person who is a member (nested groups count) may use that client's CALM, as if
they were on its ALLOWED_USERS list, so PMs manage access by managing their team.

The server asks Microsoft Graph with its own app registration (client credentials):

    CALM_GRAPH_TENANT_ID   CALM_GRAPH_CLIENT_ID   CALM_GRAPH_CLIENT_SECRET

with the application permissions User.ReadBasic.All and GroupMember.Read.All (admin
consent), what Graph's checkMemberGroups needs for other users. An answer is kept 5
minutes, so someone removed from the team loses access within 5 minutes. It fails
closed: no Graph app, a Graph error or a person Graph doesn't know is "not a member".
"""

from __future__ import annotations

import logging
import os
import re
import time
from urllib.parse import quote

import requests

from . import http_retry

log = logging.getLogger("calm-mcp.groups")

GRAPH = "https://graph.microsoft.com/v1.0"
TTL = 300.0
_GROUP_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_EMAIL = re.compile(r"^[^@\s'\"/\\?#%&]+@[^@\s'\"/\\?#%&]+\.[^@\s'\"/\\?#%&]+$")
_token: tuple[float, str] | None = None
_answers: dict[tuple[str, str], tuple[float, bool]] = {}


def parse(value: str) -> tuple[str, ...]:
    """Group object IDs from a comma / space separated setting; anything else is left out and logged,
    since one malformed ID makes Graph refuse the whole check."""
    out = []
    for item in re.split(r"[\s,;]+", value or ""):
        if not item:
            continue
        if _GROUP_ID.match(item.lower()):
            out.append(item.lower())
        else:
            log.warning("ALLOWED_GROUPS: %r is not a group object ID (a GUID); left out", item)
    return tuple(out)


def ready() -> bool:
    """Whether the server has a Graph app to check team membership with."""
    return all(os.getenv(k, "").strip() for k in
               ("CALM_GRAPH_TENANT_ID", "CALM_GRAPH_CLIENT_ID", "CALM_GRAPH_CLIENT_SECRET"))


def _graph_token() -> str:
    global _token
    if _token and _token[0] > time.monotonic():
        return _token[1]
    tenant = quote(os.getenv("CALM_GRAPH_TENANT_ID", "").strip(), safe="")
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    data = {"grant_type": "client_credentials", "scope": "https://graph.microsoft.com/.default",
            "client_id": os.getenv("CALM_GRAPH_CLIENT_ID", "").strip(),
            "client_secret": os.getenv("CALM_GRAPH_CLIENT_SECRET", "").strip()}
    resp = http_retry.send(lambda t: requests.post(url, data=data, timeout=t), "POST", url, repeatable=True,
                           timeout=10)
    resp.raise_for_status()
    body = resp.json()
    _token = (time.monotonic() + max(int(body.get("expires_in", 3600)) - 120, 60), body["access_token"])
    return _token[1]


def _graph(method: str, path: str, **kwargs) -> requests.Response:
    url = GRAPH + path
    headers = {"Authorization": f"Bearer {_graph_token()}", "Accept": "application/json"}
    # checkMemberGroups is a POST that changes nothing, so it may be sent again.
    return http_retry.send(lambda t: requests.request(method, url, headers=headers, timeout=t, **kwargs),
                           method, url, repeatable=True, timeout=10)


def _member_of(email: str, groups: list[str]) -> set[str]:
    """The groups (of ``groups``) the person is in, asking Graph by sign-in name, then by email address."""
    user, by_name = quote(email, safe="@"), True
    found: set[str] = set()
    for i in range(0, len(groups), 20):  # Graph checks at most 20 groups per call
        chunk = groups[i:i + 20]
        resp = _graph("POST", f"/users/{user}/checkMemberGroups", json={"groupIds": chunk})
        if resp.status_code == 404 and by_name:
            # Their sign-in name isn't this email: find them by email address instead.
            look = _graph("GET", "/users", params={"$filter": f"mail eq '{email}'", "$select": "id"})
            look.raise_for_status()
            ids = [u.get("id") for u in look.json().get("value", []) if u.get("id")]
            if len(ids) != 1:
                return found  # nobody, or more than one person, with that email: not a member
            user, by_name = quote(str(ids[0]), safe=""), False
            resp = _graph("POST", f"/users/{user}/checkMemberGroups", json={"groupIds": chunk})
        resp.raise_for_status()
        found |= {str(g).lower() for g in resp.json().get("value", [])}
    return found


def is_member(email: str, groups) -> bool:
    """Whether the verified person is in one of ``groups``. Fails closed."""
    email = (email or "").strip().lower()
    groups = [str(g) for g in groups or ()]
    if not groups or not _EMAIL.match(email):
        return False
    if not ready():
        log.warning("ALLOWED_GROUPS is set but the server has no Graph app (CALM_GRAPH_*): nobody gets in by team")
        return False
    now = time.monotonic()
    known = {g: hit[1] for g in groups if (hit := _answers.get((email, g))) and hit[0] > now}
    if any(known.values()):
        return True
    ask = [g for g in groups if g not in known]
    if not ask:
        return False
    try:
        found = _member_of(email, ask)
    except Exception as exc:  # an outage or a refused permission: nobody gets in by team until it answers
        log.warning("Couldn't check team membership with Microsoft Graph: %s", type(exc).__name__)
        return False
    for g in ask:
        _answers[(email, g)] = (now + TTL, g in found)
    return bool(found)
