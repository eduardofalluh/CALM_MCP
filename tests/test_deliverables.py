"""Deliverables: tasks carry the deliverable's name, counts group by it, and the
project's deliverables can be listed.

Requested 2026-12-14 for the project planning skill: SAP sends only
`deliverableId` on a task and the MCP dropped it, so progress per deliverable
needed an export. Checked live on the test tenant: `calm-tasks/v1/deliverables`
gives id, name, projectPhaseId (a phase timebox), isCustom and deactivated.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.calm import client  # noqa: E402

BASE = "https://x.alm.cloud.sap"
RAW_DELIVERABLES = [
    {"id": "d1", "projectId": "p1", "name": "SAP Cloud ALM Setup", "description": "<p>long</p>",
     "projectPhaseId": "ph1", "isCustom": False, "deactivated": False},
    {"id": "d2", "projectId": "p1", "name": "Production Cutover", "description": "",
     "projectPhaseId": "ph2", "isCustom": True, "deactivated": True},
]
DELIVERABLES = [{"ID": "d1", "Name": "SAP Cloud ALM Setup", "Phase ID": "ph1", "Custom": False, "Deactivated": False},
                {"ID": "d2", "Name": "Production Cutover", "Phase ID": "ph2", "Custom": True, "Deactivated": True}]


class Ctx:
    """No request_context — credentials come from env."""


@pytest.fixture
def calm(monkeypatch):
    monkeypatch.setenv("CALM_TOKEN", "tok")
    monkeypatch.setenv("CALM_BASE_URL", BASE)
    monkeypatch.delenv("CALM_CLIENT_ID", raising=False)
    monkeypatch.delenv("CALM_CLIENT_SECRET", raising=False)
    from fastmcp import FastMCP

    from src.calm.tools.unified import register

    mcp = FastMCP("t")
    register(mcp)
    return asyncio.run(mcp.get_tool("calm_resource")).fn


def test_deliverables_are_read_from_the_tasks_api_without_the_description():
    with patch("src.calm.client._get", return_value=RAW_DELIVERABLES) as get:
        assert client.get_deliverables("p1", "tok", BASE) == DELIVERABLES
    assert get.call_args.args[0] == f"{BASE}/api/calm-tasks/v1/deliverables?projectId=p1"


def test_a_task_row_carries_the_deliverable_name_and_id():
    raw = [{"id": "t1", "type": "CALMTMPL", "status": "CIPTKOPEN", "deliverableId": "d1"},
           {"id": "t2", "type": "CALMTASK", "status": "CIPTKOPEN", "deliverableId": None}]
    with patch("src.calm.client._get_all", return_value=raw), \
            patch("src.calm.client.get_deliverables", return_value=DELIVERABLES) as lookup:
        rows = client.get_tasks("p1", "tok", BASE)
    assert (rows[0]["Deliverable"], rows[0]["Deliverable ID"]) == ("SAP Cloud ALM Setup", "d1")
    assert (rows[1]["Deliverable"], rows[1]["Deliverable ID"]) == (None, None)
    assert lookup.call_count == 1  # read once for the whole list


def test_no_deliverable_on_any_task_means_no_lookup():
    raw = [{"id": "t1", "type": "CALMTASK", "status": "CIPTKOPEN"}]
    with patch("src.calm.client._get_all", return_value=raw), \
            patch("src.calm.client.get_deliverables") as lookup:
        client.get_tasks("p1", "tok", BASE)
    lookup.assert_not_called()


def test_a_failed_name_lookup_never_fails_the_task_read():
    raw = [{"id": "t1", "type": "CALMTASK", "status": "CIPTKOPEN", "deliverableId": "d1"}]
    with patch("src.calm.client._get_all", return_value=raw), \
            patch("src.calm.client.get_deliverables", side_effect=RuntimeError("403")):
        row = client.get_tasks("p1", "tok", BASE)[0]
    assert (row["Deliverable"], row["Deliverable ID"]) == (None, "d1")
    # A name that could not be read is not "no deliverable".
    assert client.summarize_tasks([row], ["Deliverable"])["Groups"][0]["Deliverable"] == "(unresolved: d1)"


def _task(i, status, deliverable, did):
    return {"ID": f"id-{i}", "Display ID": f"3-{i}", "Title": f"Task {i}", "Type": "Roadmap Task",
            "Status": status, "DueDate": None, "AssigneeName": None, "AssigneeID": None, "Priority": "Medium",
            "Scope": None, "Scope ID": None, "Tags": [], "Effort": None, "Timebox": None, "Timebox ID": None,
            "Responsible Team": None, "Responsible Team ID": None, "Deliverable": deliverable, "Deliverable ID": did}


TASKS = [_task(1, "Done", "SAP Cloud ALM Setup", "d1"), _task(2, "Open", "SAP Cloud ALM Setup", "d1"),
         _task(3, "Open", "Production Cutover", "d2"), _task(4, "Open", None, None)]


def test_tasks_are_counted_per_deliverable_and_status(calm):
    with patch("src.calm.client.get_tasks", return_value=TASKS):
        out = calm(Ctx(), resource="tasks", operation="list", project_id="p1",
                   data={"summarize_by": ["Deliverable", "Status"]})
    counts = {(g["Deliverable"], g["Status"]): g["Tasks"] for g in out["Groups"]}
    assert counts == {("SAP Cloud ALM Setup", "Done"): 1, ("SAP Cloud ALM Setup", "Open"): 1,
                      ("Production Cutover", "Open"): 1, ("(none)", "Open"): 1}
    assert out["Total Tasks"] == 4 and out["Check"]["Groups Add Up"] is True


@pytest.mark.parametrize("value", ["sap cloud alm setup", "d1"])
def test_tasks_filter_by_deliverable_name_or_id(calm, value):
    with patch("src.calm.client.get_tasks", return_value=TASKS):
        out = calm(Ctx(), resource="tasks", operation="list", project_id="p1",
                   data={"filter": {"Deliverable": value}, "summarize_by": "Status"})
    assert out["Total Tasks"] == 2


def test_deliverables_list_names_the_phase(calm):
    timeboxes = [{"ID": "ph1", "Name": "Prepare", "Type": 1}, {"ID": "ph2", "Name": "Deploy", "Type": 1}]
    with patch("src.calm.client.get_deliverables", return_value=DELIVERABLES), \
            patch("src.calm.client.get_timeboxes", return_value=timeboxes):
        rows = calm(Ctx(), resource="deliverables", operation="list", project_id="p1")
        one = calm(Ctx(), resource="deliverables", operation="get", project_id="p1",
                   resource_id="production cutover")
        active = calm(Ctx(), resource="deliverables", operation="list", project_id="p1",
                      data={"Deactivated": False})
    assert rows[0] == {"ID": "d1", "Name": "SAP Cloud ALM Setup", "Phase": "Prepare", "Phase ID": "ph1",
                       "Custom": False, "Deactivated": False}
    assert (one["ID"], one["Phase"]) == ("d2", "Deploy")
    assert active["Total Matching"] == 1 and active["Items"][0]["ID"] == "d1"


def test_deliverables_need_a_project_and_are_read_only(calm):
    assert calm(Ctx(), resource="deliverables", operation="list")["status"] == "invalid_request"
    with pytest.raises(Exception):
        calm(Ctx(), resource="deliverables", operation="create", project_id="p1", data={"name": "x"})
