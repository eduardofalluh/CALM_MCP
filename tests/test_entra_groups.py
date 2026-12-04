"""Project teams (Microsoft Entra groups) as who may use a client's CALM: Graph is asked
with the server's own app, answers are kept 5 minutes, and anything unclear means no.
Graph is faked here; group IDs and people are made up."""
import json

import pytest
import requests

from src.calm import entra_groups

TEAM = "11111111-2222-3333-4444-555555555555"
OTHER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _resp(status: int, body) -> requests.Response:
    r = requests.Response()
    r.status_code, r._content, r.url = status, json.dumps(body).encode(), "https://graph.microsoft.com/x"
    r.headers["Content-Type"] = "application/json"
    return r


@pytest.fixture
def graph(monkeypatch):
    """A fake Graph: ``members`` maps a user (sign-in name or id) to their groups, ``mail`` maps email → ids."""
    for k in ("CALM_GRAPH_TENANT_ID", "CALM_GRAPH_CLIENT_ID", "CALM_GRAPH_CLIENT_SECRET"):
        monkeypatch.setenv(k, "test-" + k.lower())
    monkeypatch.setattr(entra_groups, "_token", None)
    monkeypatch.setattr(entra_groups, "_answers", {})
    state = {"members": {}, "mail": {}, "calls": [], "tokens": 0, "status": None}

    def post(url, data=None, timeout=None):
        assert url == "https://login.microsoftonline.com/test-calm_graph_tenant_id/oauth2/v2.0/token"
        assert data["grant_type"] == "client_credentials" and data["scope"] == "https://graph.microsoft.com/.default"
        state["tokens"] += 1
        return _resp(200, {"access_token": "graph-token", "expires_in": 3600})

    def request(method, url, headers=None, timeout=None, json=None, params=None):
        assert headers["Authorization"] == "Bearer graph-token"
        path = url[len(entra_groups.GRAPH):]
        state["calls"].append((method, path, json, params))
        if state["status"]:
            return _resp(state["status"], {"error": {"code": "Authorization_RequestDenied"}})
        if method == "GET" and path == "/users":
            email = params["$filter"].split("'")[1]
            return _resp(200, {"value": [{"id": i} for i in state["mail"].get(email, [])]})
        user = path.split("/")[2]
        if user not in state["members"]:
            return _resp(404, {"error": {"code": "Request_ResourceNotFound"}})
        assert len(json["groupIds"]) <= 20
        return _resp(200, {"value": [g for g in json["groupIds"] if g in state["members"][user]]})
    monkeypatch.setattr(entra_groups.requests, "post", post)
    monkeypatch.setattr(entra_groups.requests, "request", request)
    return state


def test_group_ids_are_read_and_anything_else_left_out():
    assert entra_groups.parse(f" {TEAM.upper()}, not-a-guid;{OTHER} ") == (TEAM, OTHER)
    assert entra_groups.parse("") == ()


def test_a_team_member_gets_in_and_the_answer_is_kept(graph):
    graph["members"]["jane@example.com"] = {TEAM}
    assert entra_groups.is_member("Jane@Example.com", [TEAM]) is True
    assert entra_groups.is_member("jane@example.com", [TEAM]) is True
    assert len(graph["calls"]) == 1 and graph["tokens"] == 1  # asked once, then kept
    graph["members"]["carol@example.com"] = {OTHER}
    assert entra_groups.is_member("carol@example.com", [TEAM]) is False
    assert entra_groups.is_member("carol@example.com", [TEAM]) is False
    assert len(graph["calls"]) == 2  # a "no" is kept too, for 5 minutes


def test_removed_from_the_team_loses_access_once_the_answer_expires(graph, monkeypatch):
    graph["members"]["jane@example.com"] = {TEAM}
    assert entra_groups.is_member("jane@example.com", [TEAM])
    graph["members"]["jane@example.com"] = set()
    clock = entra_groups.time.monotonic() + entra_groups.TTL + 1
    monkeypatch.setattr(entra_groups.time, "monotonic", lambda: clock)
    assert entra_groups.is_member("jane@example.com", [TEAM]) is False


def test_found_by_email_when_the_sign_in_name_differs(graph):
    graph["mail"]["jane@example.com"] = ["user-id-1"]
    graph["members"]["user-id-1"] = {TEAM}
    assert entra_groups.is_member("jane@example.com", [TEAM]) is True
    assert [c[:2] for c in graph["calls"]] == [("POST", "/users/jane@example.com/checkMemberGroups"),
                                               ("GET", "/users"), ("POST", "/users/user-id-1/checkMemberGroups")]


def test_unknown_or_ambiguous_people_are_not_members(graph):
    assert entra_groups.is_member("nobody@example.com", [TEAM]) is False
    graph["mail"]["twin@example.com"] = ["id-a", "id-b"]
    graph["members"].update({"id-a": {TEAM}, "id-b": {TEAM}})
    assert entra_groups.is_member("twin@example.com", [TEAM]) is False


def test_more_than_twenty_groups_are_checked_in_parts(graph):
    many = [f"{i:08d}-0000-0000-0000-000000000000" for i in range(45)]
    graph["members"]["jane@example.com"] = {many[44]}
    assert entra_groups.is_member("jane@example.com", many) is True
    assert len(graph["calls"]) == 3


def test_fails_closed(graph, monkeypatch):
    graph["members"]["jane@example.com"] = {TEAM}
    for bad in ("jane'@example.com", "jane@example.com/x", "", "jane"):
        assert entra_groups.is_member(bad, [TEAM]) is False
    assert entra_groups.is_member("jane@example.com", []) is False
    assert graph["calls"] == []  # nothing odd ever reaches Graph
    graph["status"] = 403  # the app's permission isn't granted
    assert entra_groups.is_member("jane@example.com", [TEAM]) is False
    graph["status"] = None
    assert entra_groups.is_member("jane@example.com", [TEAM]) is True  # an error is never kept as the answer
    monkeypatch.delenv("CALM_GRAPH_CLIENT_SECRET")
    monkeypatch.setattr(entra_groups, "_answers", {})
    assert entra_groups.ready() is False and entra_groups.is_member("jane@example.com", [TEAM]) is False
