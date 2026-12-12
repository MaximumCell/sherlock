"""Read routes: the ownership rule (own case or demo case), ordering, audit."""
import uuid

import pytest
from sherlock_core.models import make_finding

ANON = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000c"


def demo_case(store):
    case = store.create_case([{"type": "username", "value": "demo"}], owner_id=None, title="Demo")
    store.cases[case["id"]]["is_demo"] = True
    return case["id"]


def finding(cid, value, **kw):
    return make_finding(case_id=cid, identifier_type="username", identifier_value=value,
                        source_tool="handles", platform=kw.pop("platform", "github"), **kw)


def test_reads_need_a_session(client):
    for path in ("/cases", f"/cases/{uuid.uuid4()}", "/audit", f"/cases/{uuid.uuid4()}/jobs"):
        assert client.get(path).status_code == 401


def test_list_only_my_cases_with_summaries(client, store, make_case, as_anon, as_other):
    mine = make_case(scan=True)
    make_case(headers=as_other, scan=True)
    cid = mine["case"]["id"]
    store.upsert_findings([finding(cid, "a")], cid)
    store.sync_correlations(cid, [{"type": "shared_bio", "corr_key": "k", "entities_involved": ["x", "y"],
                                   "confidence": 0.5, "evidence": [], "priority": 0.5}])
    r = client.get("/cases", headers=as_anon)
    assert r.status_code == 200
    (row,) = r.json()
    assert set(row) == {"case", "jobs", "pending_reviews", "found_count"}
    assert row["case"]["id"] == cid and row["case"]["owner_id"] == ANON
    assert len(row["jobs"]) == len(mine["jobs"]) and set(row["jobs"][0]) == {"status", "progress", "batch_id"}
    assert row["pending_reviews"] == 1 and row["found_count"] == 1


def test_cases_are_newest_first(client, make_case, as_anon):
    first = make_case(scan=False)["case"]["id"]
    second = make_case(scan=False)["case"]["id"]
    ids = [r["case"]["id"] for r in client.get("/cases", headers=as_anon).json()]
    assert ids == [second, first]


def test_own_case_and_its_lists(client, store, make_case, as_anon):
    cid = make_case()["case"]["id"]
    assert client.get(f"/cases/{cid}", headers=as_anon).json()["id"] == cid
    for part in ("findings", "correlations", "jobs", "entities"):
        r = client.get(f"/cases/{cid}/{part}", headers=as_anon)
        assert r.status_code == 200 and isinstance(r.json(), list), part
    assert len(client.get(f"/cases/{cid}/jobs", headers=as_anon).json()) == 2
    assert client.get(f"/cases/{cid}/entities", headers=as_anon).json()[0]["value"] == "octocat"


def test_findings_and_entities_come_newest_first(client, store, make_case, as_anon):
    cid = make_case(scan=False)["case"]["id"]
    store.upsert_findings([finding(cid, "one")], cid)
    store.upsert_findings([finding(cid, "two", platform="gitlab")], cid)
    store.upsert_entities(cid, [{"kind": "email", "value": "late@example.com"}])
    findings = client.get(f"/cases/{cid}/findings", headers=as_anon).json()
    assert [f["identifier_value"] for f in findings] == ["two", "one"]
    entities = client.get(f"/cases/{cid}/entities", headers=as_anon).json()
    assert [e["value"] for e in entities] == ["late@example.com", "octocat"]


def test_someone_elses_case_is_404_everywhere(client, make_case, as_other, as_anon):
    cid = make_case()["case"]["id"]
    for path in ("", "/findings", "/correlations", "/jobs", "/entities"):
        r = client.get(f"/cases/{cid}{path}", headers=as_other)
        assert r.status_code == 404 and r.json()["detail"] == "case not found", path
    assert client.get(f"/cases/{uuid.uuid4()}", headers=as_anon).status_code == 404
    assert client.get("/cases/not-a-uuid", headers=as_anon).status_code == 404


def test_demo_case_is_readable_by_everyone_but_not_listed(client, store, as_other):
    cid = demo_case(store)
    assert client.get(f"/cases/{cid}", headers=as_other).status_code == 200
    assert client.get(f"/cases/{cid}/findings", headers=as_other).status_code == 200
    assert client.get("/cases", headers=as_other).json() == []


def test_audit_only_covers_readable_cases(client, store, make_case, as_anon, as_other):
    mine = make_case()["case"]["id"]
    theirs = make_case(headers=as_other)["case"]["id"]
    demo = demo_case(store)
    store.log(demo, "demo_viewed", "user")
    store.log(None, "operator_pause", "operator")
    rows = client.get("/audit", headers=as_anon).json()
    cases = {r["case_id"] for r in rows}
    assert mine in cases and demo in cases and theirs not in cases and None not in cases
    only = client.get("/audit", params={"case_id": mine}, headers=as_anon).json()
    assert only and {r["case_id"] for r in only} == {mine}
    assert client.get("/audit", params={"case_id": theirs}, headers=as_anon).json() == []
    assert client.get("/audit", params={"case_id": "junk"}, headers=as_anon).status_code == 404


@pytest.mark.parametrize("method, path", [("patch", ""), ("delete", "")])
def test_existing_command_routes_are_unchanged(client, make_case, as_other, method, path):
    cid = make_case()["case"]["id"]
    r = getattr(client, method)(f"/cases/{cid}{path}", headers=as_other, **({"json": {"title": "x"}} if method == "patch" else {}))
    assert r.status_code == 403
