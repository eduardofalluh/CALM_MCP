"""The project planning skill's requests (Cara, 2026-12-14).

Checked live on the test tenant the same day: one link between two tasks shows
as relation type "2" on one and "20" on the other; a timebox's start and end
dates can be changed; the Tasks API has no completion date, but CALM's task
analytics carries it (actualCompDate).
"""

from __future__ import annotations

import asyncio
import io
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.calm import access_files, client, tenants  # noqa: E402
from src.calm.dependencies import refuse_if_read_only  # noqa: E402
from src.calm.models import CALMHeaders  # noqa: E402

BASE = "https://x.alm.cloud.sap"


class Ctx:
    """No request_context — credentials come from env."""


@pytest.fixture
def calm(monkeypatch):
    monkeypatch.setenv("CALM_TOKEN", "tok")
    monkeypatch.setenv("CALM_BASE_URL", BASE)
    monkeypatch.setenv("CALM_ENABLE_WRITES", "true")
    monkeypatch.delenv("CALM_CLIENT_ID", raising=False)
    monkeypatch.delenv("CALM_CLIENT_SECRET", raising=False)
    from fastmcp import FastMCP

    from src.calm.tools.unified import register

    mcp = FastMCP("t")
    register(mcp)
    return asyncio.run(mcp.get_tool("calm_resource")).fn


def _row(i, changed=None, created="2026-01-01T00:00:00Z"):
    return {"ID": f"id-{i}", "Display ID": f"3-{i}", "Title": f"Task {i}", "Type": "Project Task",
            "Status": "Open", "DueDate": None, "AssigneeName": None, "AssigneeID": None, "Priority": "Medium",
            "Scope": None, "Scope ID": None, "Tags": [], "Effort": None, "Timebox": None, "Timebox ID": None,
            "Responsible Team": None, "Responsible Team ID": None, "Obsolete": False,
            "Last Changed": changed, "Created": created}


ROWS = [_row(1, "2026-12-10T08:00:00Z"), _row(2, "2026-11-01T08:00:00Z"), _row(3, None, "2026-12-12T09:00:00Z")]


# --- 1. predecessors / successors on the task list --------------------------

def test_relations_put_predecessors_and_successors_on_each_row(calm):
    links = {"id-1": [{"id": "r", "type": "2", "relationTaskId": "id-2"}],
             "id-2": [{"id": "r", "type": "20", "relationTaskId": "id-1"}, {"id": "s", "type": "0", "relationTaskId": "id-3"}],
             "id-3": []}

    def fake_get(url, token):
        return links[url.split("/tasks/")[1].split("/")[0]]

    with patch("src.calm.client.get_tasks", return_value=ROWS), patch("src.calm.client._get", side_effect=fake_get):
        out = calm(Ctx(), resource="tasks", operation="list", project_id="p1", data={"relations": True})
    rows = {r["ID"]: r for r in out["Tasks"]}
    assert rows["id-1"]["Predecessors"] == ["3-2"] and rows["id-1"]["Successors"] == []
    assert rows["id-2"]["Successors"] == ["3-1"] and rows["id-2"]["Other Relations"] == [{"Task": "3-3", "Type": "0"}]
    assert out["Total Matching"] == 3


def test_fields_can_name_the_relation_columns(calm):
    # Live 2026-12-14: fields with "Predecessors" was refused as an unknown field.
    links = {"id-1": [{"id": "r", "type": "2", "relationTaskId": "id-2"}], "id-2": []}
    with patch("src.calm.client.get_tasks", return_value=ROWS[:2]), \
            patch("src.calm.client._get", side_effect=lambda url, token: links[url.split("/tasks/")[1].split("/")[0]]):
        out = calm(Ctx(), resource="tasks", operation="list", project_id="p1",
                   data={"relations": True, "fields": ["Display ID", "Title", "Predecessors", "Successors"]})
    row = {r["ID"]: r for r in out["Tasks"]}["id-1"]
    assert row["Predecessors"] == ["3-2"] and row["Title"] == "Task 1" and "Status" not in row


def test_a_failed_relations_read_is_reported_on_its_row(calm):
    with patch("src.calm.client.get_tasks", return_value=ROWS[:1]), \
            patch("src.calm.client._get", side_effect=RuntimeError("HTTP 500")):
        out = calm(Ctx(), resource="tasks", operation="list", project_id="p1", data={"relations": True})
    assert "HTTP 500" in out["Tasks"][0]["Relations Not Read"] and out["Check"]["Relations Not Read"] == 1


def test_relations_do_not_apply_to_a_summary(calm):
    out = calm(Ctx(), resource="tasks", operation="list", project_id="p1",
               data={"relations": True, "summarize_by": "Status"})
    assert out["status"] == "invalid_request"


def test_relation_rows_name_predecessor_and_successor():
    with patch("src.calm.client._get", return_value=[{"id": "r", "type": "2", "relationTaskId": "b"}]), \
            patch("src.calm.client._read_task_back", return_value={"displayId": "3-2", "title": "B", "type": "CALMTASK"}):
        assert client.get_task_relations("tok", "a", BASE)[0]["Relation"] == "Predecessor"


# --- 3. creating a link by name ---------------------------------------------

@pytest.mark.parametrize("kind, on_task, other", [("predecessor", "A", "B"), ("Successor", "B", "A"), ("2", "A", "B")])
def test_links_are_created_by_name(calm, kind, on_task, other):
    with patch("src.calm.client.create_task_relation", return_value={"id": "r1"}) as create, \
            patch("src.calm.tools.unified._task_uuid", side_effect=lambda v, *a, **k: v):
        calm(Ctx(), resource="task_relations", operation="create", resource_id="A",
             data={"relation_task_id": "B", "relation_type": kind})
    kw = create.call_args.kwargs
    assert (kw["task_id"], kw["relation_task_id"], kw["relation_type"]) == (on_task, other, "2")


# --- 7. changed since --------------------------------------------------------

def test_changed_since_keeps_tasks_changed_or_created_on_or_after_the_day(calm):
    with patch("src.calm.client.get_tasks", return_value=ROWS):
        out = calm(Ctx(), resource="tasks", operation="list", project_id="p1", data={"changed_since": "2026-12-10"})
    assert sorted(r["ID"] for r in out["Tasks"]) == ["id-1", "id-3"]
    assert out["Filters"]["changed_since"] == "2026-12-10"


# --- 8. completion date -------------------------------------------------------

def test_completed_on_comes_from_calms_analytics(calm):
    analytics = [{"taskGUID": "id-1", "actualCompDate": "2026-12-09", "Snapshot": "20261213"},
                 {"taskGUID": "id-2", "actualCompDate": None, "Snapshot": "20261213"}]
    with patch("src.calm.client.get_tasks", return_value=ROWS), \
            patch("src.calm.client.get_analytics", return_value=analytics) as read:
        out = calm(Ctx(), resource="tasks", operation="list", project_id="p1",
                   data={"completed_on": True, "top": 10})
    rows = {r["ID"]: r for r in out["Tasks"]}
    assert rows["id-1"]["Completed On"] == "2026-12-09" and rows["id-2"]["Completed On"] is None
    assert "20261213" in out["Check"]["Completed On"]
    assert read.call_args.kwargs["project_id"] == "p1"


# --- 4. overwrite protection --------------------------------------------------

TID = "11111111-2222-4333-8444-555555555555"


def _update(calm, data, last_changed):
    with patch("src.calm.client._get", return_value={"id": TID, "lastChangedTimestamp": last_changed}), \
            patch("src.calm.client.update_task", return_value={"ID": TID, "Title": "new"}) as write, \
            patch("src.calm.client.create_task_comment", return_value={}):
        out = calm(Ctx(), resource="tasks", operation="update", resource_id=TID, data=data)
    return out, write


def test_a_task_changed_after_it_was_read_is_not_overwritten(calm):
    with pytest.raises(Exception, match="changed at 2026-12-14T10:00:00Z after it was read"):
        _update(calm, {"title": "new", "if_unchanged_since": "2026-12-01T09:00:00Z"}, "2026-12-14T10:00:00Z")


def test_an_unchanged_task_is_written(calm):
    out, write = _update(calm, {"title": "new", "if_unchanged_since": "2026-12-01T09:00:00Z"}, "2026-12-01T09:00:00Z")
    assert write.called and out["Title"] == "new"


# --- 5. who made and approved the change --------------------------------------

def test_every_change_records_the_person_and_the_approver(calm):
    with patch("src.calm.client.update_task", return_value={"ID": TID, "Title": "new"}), \
            patch("src.calm.client._get", return_value={"id": TID}), \
            patch("src.calm.client.create_task_comment", return_value={}) as note:
        out = calm(Ctx(), resource="tasks", operation="update", resource_id=TID,
                   data={"title": "new", "approved_by": "Pat Lead"}, user_email="jane.doe@syntax.com")
    text = note.call_args.kwargs["text"]
    assert "Changed via AI agent by Jane Doe, approved by Pat Lead" in text and "title" in text
    assert out["Change Note"] == text


def test_the_note_names_fields_as_people_know_them(calm):
    with patch("src.calm.client.update_task", return_value={"ID": TID}), \
            patch("src.calm.client._get", return_value={"id": TID}), \
            patch("src.calm.client.create_task_comment", return_value={}) as note:
        calm(Ctx(), resource="tasks", operation="update", resource_id=TID,
             data={"priority": "High"}, user_email="jane.doe@syntax.com")
    text = note.call_args.kwargs["text"]
    assert text.endswith("fields: priority"), text


def test_no_note_without_a_known_person_or_when_switched_off(calm, monkeypatch):
    with patch("src.calm.client.update_task", return_value={"ID": TID}), \
            patch("src.calm.client._get", return_value={"id": TID}), \
            patch("src.calm.client.create_task_comment") as note:
        calm(Ctx(), resource="tasks", operation="update", resource_id=TID, data={"title": "x"})
        monkeypatch.setenv("CALM_CHANGE_NOTES", "false")
        calm(Ctx(), resource="tasks", operation="update", resource_id=TID, data={"title": "x"},
             user_email="jane.doe@syntax.com")
    note.assert_not_called()


# --- 6. batch updates -----------------------------------------------------------

def test_a_batch_reports_each_task(calm):
    def write(**kw):
        if kw["task_id"] == "bad":
            raise RuntimeError("HTTP 400 nope")
        return {"ID": kw["task_id"], "Title": kw.get("title")}

    with patch("src.calm.client.update_task", side_effect=write), \
            patch("src.calm.tools.unified._task_uuid", side_effect=lambda v, *a, **k: v):
        out = calm(Ctx(), resource="tasks", operation="update", project_id="p1",
                   data={"updates": [{"id": "a", "title": "A"}, {"id": "bad", "title": "B"}, {"title": "no id"}]})
    assert (out["Updated"], out["Failed"]) == (1, 2)
    assert [r["Result"] for r in out["Results"]] == ["updated", "failed", "failed"]


# --- 9. read-only access from the access file ------------------------------------

def _book(rows):
    def cell(ref, v):
        return f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>'
    sheet = "".join(f'<row r="{n}">' + "".join(cell(f"{c}{n}", v) for c, v in zip("ABC", r)) + "</row>"
                    for n, r in enumerate(rows, 1))
    buf = io.BytesIO()
    m = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{m}" xmlns:r="{r}"><sheets><sheet name="S" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{m}"><sheetData>{sheet}</sheetData></worksheet>')
    return buf.getvalue()


def test_the_access_column_marks_read_only_rows():
    people = access_files.read_access(_book([("Client", "Email", "Access"),
                                             ("lutron", "reader@syntax.com", "Read only"),
                                             ("lutron", "writer@syntax.com", ""),
                                             ("lutron", "both@syntax.com", "read"),
                                             ("nhl", "both@syntax.com", "read"),
                                             ("lutron", "both@syntax.com", "write")]))
    assert people["lutron"] == {"reader@syntax.com", "writer@syntax.com", "both@syntax.com"}
    assert people.read_only == {"lutron": {"reader@syntax.com"}, "nhl": {"both@syntax.com"}}


def test_a_file_without_an_access_column_gives_full_access():
    people = access_files.read_access(_book([("Client", "Email"), ("lutron", "a@syntax.com")]))
    assert people["lutron"] == {"a@syntax.com"} and not people.read_only


def test_read_only_only_when_let_in_by_the_file_alone():
    t = tenants.Tenant(name="lutron", identity_zone="lutron-z", base_url=BASE, auth_url="https://a", client_id="c",
                       client_secret="s", allowed=("boss@syntax.com",), missing=(), access_file="CALM Access.xlsx")
    with patch.object(access_files, "is_read_only", return_value=True), \
            patch.object(tenants, "person_email", side_effect=lambda c: c["email"]):
        assert tenants.read_only(t, {"email": "reader@syntax.com"}) is True
        assert tenants.read_only(t, {"email": "boss@syntax.com"}) is False


def test_a_read_only_person_cannot_write():
    refuse_if_read_only(CALMHeaders(token="t", base_url=BASE))
    with pytest.raises(PermissionError, match="read-only access"):
        refuse_if_read_only(CALMHeaders(token="t", base_url=BASE, read_only=True))


# --- every action through the agent leaves who did it in CALM ----------------

ME = "jane.doe@syntax.com"
OTHER = "22222222-3333-4444-8555-666666666666"


def _notes(note):
    return [c.kwargs["text"] for c in note.call_args_list]


def test_the_verified_person_wins_over_the_email_the_agent_passes(calm):
    h = CALMHeaders(token="t", base_url=BASE, user_email="real.person@syntax.com", verified_person=True)
    with patch("src.calm.tools.unified.get_calm_headers", return_value=h), \
            patch("src.calm.client.update_task", return_value={"ID": TID}), \
            patch("src.calm.client._get", return_value={"id": TID}), \
            patch("src.calm.client.create_task_comment", return_value={}) as note:
        calm(Ctx(), resource="tasks", operation="update", resource_id=TID,
             data={"title": "x"}, user_email="someone.else@syntax.com")
    assert "by Real Person" in _notes(note)[0] and "Someone" not in _notes(note)[0]


def test_tags_links_and_test_case_links_are_noted_on_the_task(calm):
    with patch("src.calm.client.set_task_tags", return_value={"ID": TID}), \
            patch("src.calm.client._get", return_value={"id": TID}), \
            patch("src.calm.tools.unified._tags_kept", side_effect=lambda r, *a: r), \
            patch("src.calm.client.create_task_relation", return_value={"ID": "rel"}), \
            patch("src.calm.client.link_test_case_to_requirement", return_value={"ok": True}), \
            patch("src.calm.client.create_task_comment", return_value={}) as note:
        calm(Ctx(), resource="task_tags", operation="update", resource_id=TID,
             data={"tags": ["SIT"], "approved_by": "Pat Lead"}, user_email=ME)
        calm(Ctx(), resource="task_relations", operation="create", resource_id=TID,
             data={"relation_task_id": OTHER, "relation_type": "predecessor"}, user_email=ME)
        out = calm(Ctx(), resource="test_case_links", operation="create", resource_id=OTHER,
                   data={"requirement_id": TID}, user_email=ME)
    tags, link, tc = _notes(note)
    assert tags == "Tags set to: SIT via AI agent by Jane Doe, approved by Pat Lead"
    assert link.startswith("Link added (Predecessor: ") and "Jane Doe" in link

    assert tc.startswith("Test case ") and tc.endswith(" linked via AI agent by Jane Doe")
    assert [c.kwargs["task_id"] for c in note.call_args_list] == [TID, TID, TID]
    assert out["Change Note"] == tc


def test_removing_a_link_or_comment_is_noted_when_the_task_is_named(calm):
    with patch("src.calm.client.delete_task_relation", return_value={"deleted": "r"}), \
            patch("src.calm.client.delete_task_comment", return_value={"deleted": "c"}), \
            patch("src.calm.client.create_task_comment", return_value={}) as note:
        named = calm(Ctx(), resource="task_relations", operation="delete", resource_id="r",
                     data={"task_id": TID}, user_email=ME)
        unnamed = calm(Ctx(), resource="task_comments", operation="delete", resource_id="c", user_email=ME)
    assert named["Change Note"] == "Link removed via AI agent by Jane Doe"
    assert unnamed["Change Note"].startswith("not added: pass data.task_id")
    assert len(note.call_args_list) == 1


def test_an_edited_comment_says_who_edited_it(calm):
    with patch("src.calm.client.update_task_comment", return_value={}) as up:
        calm(Ctx(), resource="task_comments", operation="update", resource_id="c",
             data={"text": "Fixed"}, user_email=ME)
    assert up.call_args.kwargs["text"] == "Fixed\n\nEdited by Jane Doe via AI agent"


def test_a_deleted_sub_task_is_recorded_on_its_parent(calm):
    gone = {"ID": TID, "Display ID": "3-9", "Title": "Old step", "Type": "Sub-task", "Parent ID": OTHER}
    with patch("src.calm.client.get_task", return_value=gone), \
            patch("src.calm.client.delete_task", return_value={"deleted": TID}) as dl, \
            patch("src.calm.client.create_task_comment", return_value={}) as note:
        out = calm(Ctx(), resource="tasks", operation="delete", resource_id=TID, user_email=ME)
    assert dl.call_args.kwargs["task_id"] == TID
    assert out["Deleted"] == {"Display ID": "3-9", "Title": "Old step", "Type": "Sub-task"}
    assert note.call_args.kwargs["task_id"] == OTHER
    assert note.call_args.kwargs["text"] == 'Sub-task 3-9 "Old step" deleted via AI agent by Jane Doe'


def test_a_link_note_names_the_other_task_by_its_number(calm):
    with patch("src.calm.client.create_task_relation", return_value={"ID": "rel"}), \
            patch("src.calm.client.get_task", return_value={"ID": OTHER, "Display ID": "3-65787"}), \
            patch("src.calm.client.create_task_comment", return_value={}) as note:
        calm(Ctx(), resource="task_relations", operation="create", resource_id=TID,
             data={"relation_task_id": OTHER, "relation_type": "predecessor"}, user_email=ME)
    assert note.call_args.kwargs["text"] == "Link added (Predecessor: 3-65787) via AI agent by Jane Doe"
