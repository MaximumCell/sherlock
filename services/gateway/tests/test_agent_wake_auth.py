"""Agent chat with a mock LLM."""
import json

from gateway.agent.orchestrator import SYSTEM_PROMPT, TOOL_SCHEMAS, Agent
from sherlock_core import config
from sherlock_core.models import make_finding


# ----------------------------------------------------------------------------- agent
def test_chat_runs_the_tool_loop_with_a_mock_llm(client, make_case, store, llm, woken, as_anon):
    cid = make_case(scan=False)["case"]["id"]
    f = make_finding(case_id=cid, identifier_type="username", identifier_value="octocat",
                     source_tool="handles", platform="github")
    store.upsert_findings([f], cid)
    approved, pending = store.sync_correlations(cid, [
        {"type": "shared_bio", "corr_key": "a", "entities_involved": ["f1", "f2"], "confidence": 0.8,
         "evidence": ["same bio"], "priority": 0.9},
        {"type": "shared_bio", "corr_key": "b", "entities_involved": ["f3", "f4"], "confidence": 0.4,
         "evidence": ["weak"], "priority": 0.1},
    ])
    store.set_correlation_status(approved["id"], "approved", "checked")
    llm.responses = [
        {"function_calls": [{"id": "1", "name": "get_case_findings", "args": {}}]},
        {"function_calls": [{"id": "2", "name": "get_reviewed_correlations", "args": {}}]},
        {"text": "octocat is on github; one approved link (shared bio, confidence 0.80)."},
    ]

    r = client.post(f"/cases/{cid}/chat", headers=as_anon, json={"message": "summarise"})
    out = r.json()
    assert r.status_code == 200 and out["iterations"] == 3 and "0.80" in out["text"]
    calls = out["tool_calls_made"]
    assert [c["name"] for c in calls] == ["get_case_findings", "get_reviewed_correlations"]
    assert calls[0]["result"]["findings"][0]["platform"] == "github"
    # only human-approved correlations reach the model
    assert calls[1]["result"]["count"] == 1 and calls[1]["result"]["correlations"][0]["review_note"] == "checked"
    assert pending["id"] != approved["id"]
    assert set(llm.calls[0]["tool_names"]) == {
        "run_username_scan", "run_email_scan", "run_domain_scan",
        "get_scan_status", "get_case_findings", "get_reviewed_correlations",
    }
    assert woken == [] and store.list_audit(cid)[0]["action"] == "agent_chat"


def test_agent_scan_tools_enqueue_instead_of_blocking(client, make_case, store, llm, woken, as_anon):
    cid = make_case(scan=False)["case"]["id"]
    llm.responses = [
        {"function_calls": [{"id": "1", "name": "run_domain_scan", "args": {"domain": "Example.com"}},
                            {"id": "2", "name": "run_username_scan", "args": {"username": "bad value"}},
                            {"id": "3", "name": "launch_missiles", "args": {}}]},
        {"function_calls": [{"id": "4", "name": "get_scan_status", "args": {}}]},
        {"text": "Queued."},
    ]
    out = client.post(f"/cases/{cid}/chat", headers=as_anon, json={"message": "scan example.com"}).json()
    scan, invalid, unknown, status = (c["result"] for c in out["tool_calls_made"])
    jobs_ = store.list_jobs(cid)
    assert scan["status"] == "queued" and scan["batch_id"] == jobs_[0]["batch_id"] and scan["modules"] == ["dns"]
    assert "error" in invalid and "error" in unknown
    assert status["active"] == 1 and status["jobs"][0]["status"] == "queued"
    assert [j["status"] for j in jobs_] == ["queued"]
    assert woken == [["infra"]]
    assert next(a for a in store.list_audit(cid) if a["action"] == "scan_queued")["actor"] == "agent"


def test_agent_scans_obey_the_same_limits(client, make_case, store, llm, as_anon, monkeypatch):
    monkeypatch.setattr(config, "SCANS_PER_SESSION_PER_DAY", 1)
    cid = make_case(scan=False)["case"]["id"]
    llm.responses = [
        {"function_calls": [{"id": "1", "name": "run_username_scan", "args": {"username": "one"}},
                            {"id": "2", "name": "run_username_scan", "args": {"username": "two"}}]},
        {"text": "done"},
    ]
    out = client.post(f"/cases/{cid}/chat", headers=as_anon, json={"message": "go"}).json()
    first, second = (c["result"] for c in out["tool_calls_made"])
    assert first["status"] == "queued" and "Daily limit" in second["error"]
    assert {j["target_value"] for j in store.list_jobs(cid)} == {"one"}


def test_chat_llm_failure_is_a_clean_502(client, make_case, llm, as_anon):
    cid = make_case(scan=False)["case"]["id"]

    def explode(*a):
        raise RuntimeError("quota")

    llm.send = explode
    r = client.post(f"/cases/{cid}/chat", headers=as_anon, json={"message": "hi"})
    assert r.status_code == 502 and "assistant" in r.json()["detail"]


def test_agent_prompt_keeps_the_boundaries_and_drops_spiderfoot():
    text = (SYSTEM_PROMPT + json.dumps(TOOL_SCHEMAS)).lower()
    assert "spiderfoot" not in text
    assert "phone numbers or national id" in text and "approved by a human reviewer" in text
    assert Agent.__init__.__defaults__ == (None,)  # the LLM client stays the swap point
