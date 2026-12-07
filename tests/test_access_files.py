"""A client's access file: the Excel workbook its PM keeps in SharePoint, read by the server
with its own Microsoft Graph app. Workbooks are built here as real .xlsx files; Graph and
SharePoint are faked; sites and people are made up."""
import io
import json
import zipfile
from datetime import date
from urllib.parse import unquote
from xml.sax.saxutils import escape

import pytest
import requests

from src.calm import access_files, entra_groups
from src.calm.access_files import AccessFileError, read_access

M = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
TODAY = date(2026, 12, 4)
FUTURE, PAST = 46477, 46000  # Excel day numbers: 2027-04-01 and 2025-12-08


def _col(i: int) -> str:
    out = ""
    while True:
        out = chr(65 + i % 26) + out
        i = i // 26 - 1
        if i < 0:
            return out


def xlsx(*sheets, inline=False, refs=True, date1904=False) -> bytes:
    """A workbook with ``sheets`` = (name, rows); a str cell is text, an int a number (e.g. a date)."""
    strings: list[str] = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i, (_, rows) in enumerate(sheets, 1):
            out = []
            for r, row in enumerate(rows, 1):
                cells = []
                for c, v in enumerate(row):
                    ref = f' r="{_col(c)}{r}"' if refs else ""
                    if v is None:
                        continue
                    if isinstance(v, int):
                        cells.append(f"<c{ref}><v>{v}</v></c>")
                    elif inline:
                        cells.append(f'<c{ref} t="inlineStr"><is><t>{escape(v)}</t></is></c>')
                    else:
                        strings.append(v)
                        cells.append(f'<c{ref} t="s"><v>{len(strings) - 1}</v></c>')
                row_ref = f' r="{r}"' if refs else ""
                out.append(f"<row{row_ref}>{''.join(cells)}</row>")
            z.writestr(f"xl/worksheets/sheet{i}.xml",
                       f'<worksheet xmlns="{M}"><sheetData>{"".join(out)}</sheetData></worksheet>')
        props = '<workbookPr date1904="1"/>' if date1904 else ""
        names = "".join(f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>' for i, (n, _) in enumerate(sheets, 1))
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{M}" xmlns:r="{R}">{props}<sheets>{names}</sheets></workbook>')
        rels = "".join(f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml" Type="{R}/worksheet"/>'
                       for i in range(1, len(sheets) + 1))
        z.writestr("xl/_rels/workbook.xml.rels",
                   f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}'
                   "</Relationships>")
        if strings:
            items = "".join(f"<si><t>{escape(s)}</t></si>" for s in strings)
            z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{M}">{items}</sst>')
    return buf.getvalue()


HEADER = ["Email", "Name", "Added by", "Added on", "Until"]


def test_the_people_in_the_file_are_read_and_ended_access_left_out():
    rows = [["Lutron – SAP Cloud ALM access"], [], HEADER,
            ["Ann@Example.com ", "Ann", "pm@example.com", FUTURE - 300, None],  # no end date
            ["bob@example.com", "Bob", None, None, FUTURE],                      # until a future day
            ["cy@example.com", "Cy", None, None, PAST],                          # ended
            ["dee@example.com", None, None, None, "2027-01-31"],                 # a date typed as text
            ["eve@example.com", None, None, None, "2026-12-03"],                 # ended yesterday
            ["fay@example.com", None, None, None, "2026-12-04"],                 # last day is today
            ["not an email", None, None, None, None],
            ["gus@example.com", None, None, None, "next spring"],                # unreadable: left out
            [],
            ["mailto:hal@example.com"]]
    assert read_access(xlsx(("Access", rows)), today=TODAY) == {"": {
        "ann@example.com", "bob@example.com", "dee@example.com", "fay@example.com", "hal@example.com"}}


def test_moved_columns_inline_text_cells_without_refs_and_a_notes_sheet_first():
    notes = ("How to use", [["Add one person per row on the Access sheet."], ["Email addresses only."]])
    for options in ({}, {"inline": True}, {"refs": False}):
        # without cell refs every cell must be written, so the empty Until is "" here
        access = ("Access", [["Until", "Notes", "E-mail"], ["", "x", "ann@example.com"],
                             [PAST, "", "bob@example.com"]])
        assert read_access(xlsx(notes, access, **options), today=TODAY) == {"": {"ann@example.com"}}


def test_the_1904_date_system():
    rows = [["Email", "Until"], ["ann@example.com", FUTURE - 1462], ["bob@example.com", PAST - 1462]]
    assert read_access(xlsx(("Access", rows), date1904=True), today=TODAY) == {"": {"ann@example.com"}}


def test_what_is_not_a_usable_workbook_is_refused():
    with pytest.raises(AccessFileError, match="not an .xlsx workbook"):
        read_access(b"Email\nann@example.com\n")
    with pytest.raises(AccessFileError, match='no "Email" column'):
        read_access(xlsx(("Access", [["Name"], ["Ann"]])))
    raw = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(xlsx(("Access", [HEADER])))) as src, zipfile.ZipFile(raw, "w") as dst:
        for item in src.namelist():
            data = src.read(item)
            if item == "xl/workbook.xml":
                data = b'<!DOCTYPE x [<!ENTITY a "aaaa">]>' + data
            dst.writestr(item, data)
    with pytest.raises(AccessFileError, match="isn't plain XML"):
        read_access(raw.getvalue())
    with pytest.raises(AccessFileError, match="larger than"):
        read_access(b"x" * (access_files.MAX_BYTES + 1))


def test_one_file_for_every_client_keeps_each_clients_rows_apart():
    rows = [["Client", "Email", "Until"],
            ["Lutron", "ann@example.com", None],
            ["Bauer AFS", "Ann@example.com", PAST],          # ended for Bauer AFS only
            ["bauer_afs", "bob@example.com", None],
            ["", "cy@example.com", None],                    # no client: left out
            ["nhl-cloudalm", "dee@example.com", None]]       # a client named by its identity zone
    people = read_access(xlsx(("Access", rows)), today=TODAY)
    assert people == {"lutron": {"ann@example.com"}, "bauer_afs": {"bob@example.com"},
                      "nhl_cloudalm": {"dee@example.com"}}
    assert access_files._in(people, "ann@example.com", ("lutron", "lutron-cloudalm"))
    assert not access_files._in(people, "ann@example.com", ("bauer_afs", ""))
    assert access_files._in(people, "dee@example.com", ("nhl", "nhl-cloudalm"))
    assert not access_files._in(people, "bob@example.com", ())
    assert read_access(xlsx(("Access", [["Client", "Email"]]))) == {}  # nobody yet, for any client


def test_the_files_path_must_stay_inside_the_access_site():
    assert access_files.parse_path(" /lutron/CALM Access.xlsx ") == "lutron/CALM Access.xlsx"
    for bad in ("../hr/salaries.xlsx", "lutron/../x.xlsx", "lutron/access.docx", "a:b.xlsx", "lutron//x.xlsx",
                "lutron/%2e%2e.xlsx", ""):
        assert access_files.parse_path(bad) == ""


SITE = "https://contoso.sharepoint.com/sites/SAPCloudALMAccess"
PATH = "lutron/CALM Access.xlsx"


def _resp(status: int, body: bytes | dict = b"", url="https://graph.microsoft.com/x") -> requests.Response:
    r = requests.Response()
    r.status_code, r.url = status, url
    r._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return r


@pytest.fixture
def sharepoint(monkeypatch):
    """A fake Graph + SharePoint holding one access site whose ``files`` map path → workbook bytes."""
    for k in ("CALM_GRAPH_TENANT_ID", "CALM_GRAPH_CLIENT_ID", "CALM_GRAPH_CLIENT_SECRET"):
        monkeypatch.setenv(k, "test-value")
    monkeypatch.setenv("CALM_ACCESS_SITE", SITE + "/SitePages/Home.aspx")
    for name in ("_lists", "_problems", "_site_ids"):
        monkeypatch.setattr(access_files, name, {})
    monkeypatch.setattr(entra_groups, "_token", None)
    state = {"files": {}, "status": None, "calls": [], "downloads": []}

    monkeypatch.setattr(entra_groups.requests, "post",
                        lambda url, data=None, timeout=None: _resp(200, {"access_token": "graph-token",
                                                                         "expires_in": 3600}))

    def request(method, url, headers=None, timeout=None, params=None, **_):
        assert headers["Authorization"] == "Bearer graph-token" and method == "GET"
        path = url[len(entra_groups.GRAPH):]
        state["calls"].append(path)
        if state["status"]:
            return _resp(state["status"], {"error": {"code": "accessDenied"}})
        if path == "/sites/contoso.sharepoint.com:/sites/SAPCloudALMAccess":
            assert params == {"$select": "id"}
            return _resp(200, {"id": "contoso.sharepoint.com,1111,2222"})
        prefix = "/sites/contoso.sharepoint.com,1111,2222/drive/root:/"
        assert path.startswith(prefix), path
        item = unquote(path[len(prefix):])
        if item not in state["files"]:
            return _resp(404, {"error": {"code": "itemNotFound"}})
        return _resp(200, {"name": item.split("/")[-1], "file": {}, "size": len(state["files"][item]),
                           "@microsoft.graph.downloadUrl": f"https://contoso.sharepoint.com/download?f={item}"})

    def get(url, timeout=None, **kwargs):
        assert "headers" not in kwargs  # the pre-authenticated link gets no Graph token
        state["downloads"].append(url)
        return _resp(200, state["files"][url.split("f=", 1)[1]], url=url)
    monkeypatch.setattr(entra_groups.requests, "request", request)
    monkeypatch.setattr(access_files.requests, "get", get)
    return state


def _expire():
    for key, (_, people) in list(access_files._lists.items()):
        access_files._lists[key] = (0.0, people)


def test_the_people_in_the_file_get_in_and_the_list_is_kept_5_minutes(sharepoint):
    sharepoint["files"][PATH] = xlsx(("Access", [HEADER, ["ann@example.com"], ["bob@example.com"]]))
    assert access_files.ready()
    assert access_files.is_listed("Ann@Example.com", PATH) is True
    assert access_files.is_listed("bob@example.com", PATH) is True
    assert access_files.is_listed("cy@example.com", PATH) is False
    assert len(sharepoint["downloads"]) == 1  # read once, then kept
    sharepoint["files"][PATH] = xlsx(("Access", [HEADER, ["bob@example.com"]]))  # the PM removes Ann
    assert access_files.is_listed("ann@example.com", PATH) is True  # until the 5 minutes are up
    _expire()
    assert access_files.is_listed("ann@example.com", PATH) is False
    assert access_files.is_listed("bob@example.com", PATH) is True
    assert len(sharepoint["downloads"]) == 2
    assert sharepoint["calls"].count("/sites/contoso.sharepoint.com:/sites/SAPCloudALMAccess") == 1  # site id kept


def test_a_file_that_cant_be_read_lets_nobody_in_and_says_why(sharepoint):
    sharepoint["status"] = 403
    assert access_files.is_listed("ann@example.com", PATH) is False
    assert "Sites.Selected" in access_files.problem(PATH)
    calls = len(sharepoint["calls"])
    assert access_files.is_listed("ann@example.com", PATH) is False
    assert len(sharepoint["calls"]) == calls  # not asked again for a minute
    sharepoint["status"] = None
    access_files._problems.clear()
    assert access_files.is_listed("ann@example.com", "centerra/CALM Access.xlsx") is False  # renamed / missing
    assert "was not found" in access_files.problem("centerra/CALM Access.xlsx")
    sharepoint["files"][PATH] = xlsx(("Access", [HEADER, ["ann@example.com"]]))
    assert access_files.is_listed("ann@example.com", PATH) is True and access_files.problem(PATH) == ""


def test_one_shared_file_is_read_once_for_every_client(sharepoint):
    sharepoint["files"]["CALM Access.xlsx"] = xlsx(("Access", [["Client", "Email"], ["lutron", "ann@example.com"],
                                                               ["Bauer AFS", "bob@example.com"]]))
    assert access_files.is_listed("ann@example.com", "CALM Access.xlsx", ("lutron", "lutron-cloudalm")) is True
    assert access_files.is_listed("ann@example.com", "CALM Access.xlsx", ("bauer_afs", "bauer-cloudalm")) is False
    assert access_files.is_listed("bob@example.com", "CALM Access.xlsx", ("bauer_afs", "bauer-cloudalm")) is True
    assert len(sharepoint["downloads"]) == 1


def test_nothing_is_asked_without_the_graph_app_or_the_site(sharepoint, monkeypatch):
    monkeypatch.setenv("CALM_ACCESS_SITE", "http://contoso.sharepoint.com/sites/x")  # not https
    assert not access_files.ready() and access_files.is_listed("ann@example.com", PATH) is False
    monkeypatch.setenv("CALM_ACCESS_SITE", SITE)
    monkeypatch.delenv("CALM_GRAPH_CLIENT_SECRET")
    assert not access_files.ready() and access_files.is_listed("ann@example.com", PATH) is False
    monkeypatch.setenv("CALM_GRAPH_CLIENT_SECRET", "test-value")
    for who in ("", "not-an-email", "a@b@example.com"):
        assert access_files.is_listed(who, PATH) is False
    assert access_files.is_listed("ann@example.com", "") is False
    assert sharepoint["calls"] == []
