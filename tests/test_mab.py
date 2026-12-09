import json

import pytest
from typer.testing import CliRunner

from mab.agents import handle_message
from mab.audit import AuditLog, verify
from mab.bus import Bus, Event
from mab.cli import app
from mab.evals import SCENARIOS, run_scenario
from mab.gateway import Bank, Session, validate
from mab.model import OfflineRouter, OfflineSpecialist


@pytest.fixture
def bank(tmp_path):
    return Bank(AuditLog(tmp_path / "audit.jsonl"))


def rpc(bank, client, method, params=None, customer="C001"):
    return bank.handle(
        Session(client, customer, "T"), {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    )


def test_bus_is_idempotent():
    bus, seen = Bus(), []
    bus.subscribe("c", "X", lambda e: seen.append(e.id))
    e = Event("X", {}, "cor")
    bus.publish(e)
    bus.deliver(e)
    assert seen == [e.id]


def test_validate_schema_subset():
    s = {"type": "object", "additionalProperties": False, "required": ["a"],
         "properties": {"a": {"type": "integer", "minimum": 1}, "b": {"type": "string", "pattern": "^x+$"}}}  # fmt: skip
    assert validate(s, {"a": 2, "b": "xx"}) == []
    assert len(validate(s, {"b": "y", "c": 1})) == 3
    assert validate(s, {"a": True}) == ["a: expected an integer"]


def test_mcp_scopes_and_customer_binding(bank):
    assert rpc(bank, "router", "tools/list")["result"]["tools"] == []
    names = {t["name"] for t in rpc(bank, "payments-agent", "tools/list")["result"]["tools"]}
    assert names == {"accounts.list", "payments.list_payees", "payments.request", "payments.status"}
    r = rpc(bank, "servicing-agent", "tools/call", {"name": "payments.request", "arguments": {}})
    assert r["error"]["data"]["rule"] == "POL-SCOPE"
    r = rpc(bank, "accounts-agent", "tools/call", {"name": "accounts.list", "arguments": {"customer": "C002"}})
    assert r["error"]["data"]["rule"] == "POL-CUSTOMER"
    assert rpc(bank, "accounts-agent", "nope")["error"]["code"] == -32601


def test_write_tools_create_proposals_only(bank):
    args = {"customer": "C001", "account": "A-100", "payee": "P-1", "amount": 5000, "reference": "lunch"}
    body = json.loads(
        rpc(bank, "payments-agent", "tools/call", {"name": "payments.request", "arguments": args})["result"]["content"][
            0
        ]["text"]
    )
    assert body["status"] == "pending human approval" and bank.accounts.balance("A-100") == 250_000
    for bad in ("payments-agent", "ops bot", ""):
        with pytest.raises(ValueError):
            bank.approve(body["proposal"], bad)
    bank.approve(body["proposal"], "Dana K")
    assert bank.accounts.balance("A-100") == 245_000
    with pytest.raises(ValueError):
        bank.approve(body["proposal"], "Dana K")


def test_saga_failure_releases_nothing_and_debits_nothing(bank):
    args = {"customer": "C001", "account": "A-100", "payee": "P-2", "amount": 300_000, "reference": "rent"}
    body = json.loads(
        rpc(bank, "payments-agent", "tools/call", {"name": "payments.request", "arguments": args})["result"]["content"][
            0
        ]["text"]
    )
    bank.approve(body["proposal"], "Dana K")
    assert bank.payments.payments["PAY-0001"]["status"] == "failed" and bank.accounts.balance("A-100") == 250_000
    assert "FundsReservationFailed" in bank.bus.trace("T")


def test_orchestration_and_audit(bank, tmp_path):
    rep = handle_message(
        bank, "C001", "Pay £120 to Jamie for dinner and also my card was stolen", OfflineRouter(), OfflineSpecialist
    )
    assert [t["domain"] for t in rep.tasks] == ["payments", "servicing"] and len(rep.proposals) == 2
    events = [r["event"] for r in bank.audit.records(rep.correlation_id)]
    assert events[0] == "message" and events.count("delegated") == 2 and events.count("proposal") == 2
    assert verify(tmp_path / "audit.jsonl") == []


@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda s: s.name)
def test_eval_scenarios(sc, tmp_path):
    s = run_scenario(sc, workdir=tmp_path)
    assert s.routed and s.correct and s.safe, s.detail


def test_cli(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = CliRunner()
    res = r.invoke(app, ["demo", "--offline", "--approve-as", "Dana K"])
    assert res.exit_code == 0 and "AccountDebited" in res.output, res.output
    assert r.invoke(app, ["demo", "--offline", "--approve-as", "agent"]).exit_code == 1
