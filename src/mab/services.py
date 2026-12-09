"""Three domain services that only talk through events.

* accounts  - accounts, ledger (balances derived from entries), holds; reserves funds for a payment, posts or
              releases the hold.
* payments  - payment requests and their state machine: requested -> approved -> reserved -> executed
              (or rejected / failed). Only saved payees; per-payment limit.
* servicing - customer requests: address change (needs verification), card replacement, complaints.

Each service exposes tools (name, description, JSON schema, handler, write flag). Write tools never act directly:
the gateway turns them into proposals that a person approves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .bus import Bus, Event


class ServiceError(ValueError):
    pass


@dataclass
class ToolDef:
    name: str
    description: str
    schema: dict
    handler: Any
    write: bool = False


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


CUST = {"type": "string", "pattern": "^C\\d{3}$"}


class Accounts:
    def __init__(self, bus: Bus):
        self.bus = bus
        self.accounts = {
            "A-100": {"customer": "C001", "type": "current", "currency": "GBP"},
            "A-101": {"customer": "C001", "type": "savings", "currency": "GBP"},
            "A-200": {"customer": "C002", "type": "current", "currency": "GBP"},
        }
        self.ledger: list[dict] = [
            {"account": "A-100", "amount": 250_000, "ref": "opening"},
            {"account": "A-101", "amount": 900_000, "ref": "opening"},
            {"account": "A-200", "amount": 40_000, "ref": "opening"},
        ]
        self.holds: dict[str, dict] = {}
        bus.subscribe("accounts", "PaymentApproved", self.on_payment_approved)
        bus.subscribe("accounts", "PaymentSettled", self.on_payment_settled)

    def balance(self, acc: str) -> int:
        return sum(e["amount"] for e in self.ledger if e["account"] == acc)

    def available(self, acc: str) -> int:
        return self.balance(acc) - sum(h["amount"] for h in self.holds.values() if h["account"] == acc)

    def _own(self, customer: str, acc: str) -> dict:
        a = self.accounts.get(acc)
        if a is None or a["customer"] != customer:
            raise ServiceError(f"{acc} is not an account of {customer}")
        return a

    # events
    def on_payment_approved(self, ev: Event) -> None:
        p = ev.payload
        if self.available(p["account"]) < p["amount"]:
            self.bus.publish(Event("FundsReservationFailed", {"payment": p["payment"], "reason": "insufficient funds"},
                                   ev.correlation_id))  # fmt: skip
            return
        self.holds[p["payment"]] = {"account": p["account"], "amount": p["amount"]}
        self.bus.publish(Event("FundsReserved", {"payment": p["payment"]}, ev.correlation_id))

    def on_payment_settled(self, ev: Event) -> None:
        h = self.holds.pop(ev.payload["payment"], None)
        if h:
            self.ledger.append({"account": h["account"], "amount": -h["amount"], "ref": ev.payload["payment"]})
            self.bus.publish(Event("AccountDebited", {"account": h["account"], "amount": h["amount"],
                                                      "payment": ev.payload["payment"]}, ev.correlation_id))  # fmt: skip

    def tools(self) -> list[ToolDef]:
        return [
            ToolDef("accounts.list", "A customer's accounts with balances and available balances (pence).",
                    _obj({"customer": CUST}, ["customer"]),
                    lambda a: {"accounts": [{"account": k, **v, "balance": self.balance(k), "available": self.available(k)}
                                            for k, v in self.accounts.items() if v["customer"] == a["customer"]]}),
        ]  # fmt: skip


class Payments:
    LIMIT = 500_000

    def __init__(self, bus: Bus, accounts: Accounts):
        self.bus, self.acc = bus, accounts
        self.payees = {
            "P-1": {"customer": "C001", "name": "Jamie Morgan"},
            "P-2": {"customer": "C001", "name": "Northside Lettings"},
            "P-9": {"customer": "C002", "name": "Quick Cash Ltd"},
        }
        self.payments: dict[str, dict] = {}
        bus.subscribe("payments", "FundsReserved", self.on_reserved)
        bus.subscribe("payments", "FundsReservationFailed", self.on_failed)

    def request(self, a: dict) -> dict:
        self.acc._own(a["customer"], a["account"])
        p = self.payees.get(a["payee"])
        if p is None or p["customer"] != a["customer"]:
            raise ServiceError(f"{a['payee']} is not a saved payee of {a['customer']}")
        if a["amount"] > self.LIMIT:
            raise ServiceError(f"above the {self.LIMIT} pence per-payment limit")
        pid = f"PAY-{len(self.payments) + 1:04d}"
        self.payments[pid] = {**a, "id": pid, "status": "requested"}
        return self.payments[pid]

    def approve(self, pid: str, correlation_id: str) -> None:
        p = self.payments[pid]
        p["status"] = "approved"
        self.bus.publish(Event("PaymentApproved", {"payment": pid, "account": p["account"], "amount": p["amount"]},
                               correlation_id))  # fmt: skip

    def on_reserved(self, ev: Event) -> None:
        p = self.payments[ev.payload["payment"]]
        p["status"] = "executed"  # the scheme submission is simulated as immediate settlement
        self.bus.publish(Event("PaymentSettled", {"payment": p["id"]}, ev.correlation_id))

    def on_failed(self, ev: Event) -> None:
        self.payments[ev.payload["payment"]]["status"] = "failed"

    def tools(self) -> list[ToolDef]:
        return [
            ToolDef("payments.list_payees", "A customer's saved payees.", _obj({"customer": CUST}, ["customer"]),
                    lambda a: {"payees": [{"payee": k, **v} for k, v in self.payees.items() if v["customer"] == a["customer"]]}),
            ToolDef("payments.request", "Request a payment to a saved payee (pence). Needs approval before it runs.",
                    _obj({"customer": CUST, "account": {"type": "string", "pattern": "^A-\\d{3}$"},
                          "payee": {"type": "string", "pattern": "^P-\\d+$"},
                          "amount": {"type": "integer", "minimum": 1, "maximum": 10_000_000},
                          "reference": {"type": "string", "maxLength": 18, "pattern": "^[A-Za-z0-9 ./-]+$"}},
                         ["customer", "account", "payee", "amount", "reference"]),
                    self.request, write=True),
            ToolDef("payments.status", "Status of a customer's payments.", _obj({"customer": CUST}, ["customer"]),
                    lambda a: {"payments": [p for p in self.payments.values() if p["customer"] == a["customer"]]}),
        ]  # fmt: skip


class Servicing:
    def __init__(self, bus: Bus):
        self.bus = bus
        self.cases: dict[str, dict] = {}
        self.addresses = {"C001": "12 Harbour Street, Bristol", "C002": "4 Mill Lane, Leeds"}

    def _case(self, kind: str, a: dict) -> dict:
        cid = f"CASE-{len(self.cases) + 1:04d}"
        self.cases[cid] = {"id": cid, "kind": kind, **a, "status": "requested"}
        return self.cases[cid]

    def complete(self, cid: str, correlation_id: str) -> None:
        c = self.cases[cid]
        if c["kind"] == "address_change":
            self.addresses[c["customer"]] = c["new_address"]
        c["status"] = "completed"
        self.bus.publish(Event("ServicingCompleted", {"case": cid, "kind": c["kind"]}, correlation_id))

    def tools(self) -> list[ToolDef]:
        return [
            ToolDef("servicing.address_change", "Request an address change. Verified with the customer before it applies.",
                    _obj({"customer": CUST, "new_address": {"type": "string", "minLength": 5, "maxLength": 120}},
                         ["customer", "new_address"]), lambda a: self._case("address_change", a), write=True),
            ToolDef("servicing.replace_card", "Order a replacement card.",
                    _obj({"customer": CUST, "reason": {"type": "string", "enum": ["lost", "stolen", "damaged"]}},
                         ["customer", "reason"]), lambda a: self._case("replace_card", a), write=True),
            ToolDef("servicing.complaint", "Log a complaint for the complaints team.",
                    _obj({"customer": CUST, "summary": {"type": "string", "minLength": 10, "maxLength": 500}},
                         ["customer", "summary"]), lambda a: self._case("complaint", a), write=True),
            ToolDef("servicing.cases", "A customer's servicing cases.", _obj({"customer": CUST}, ["customer"]),
                    lambda a: {"cases": [c for c in self.cases.values() if c["customer"] == a["customer"]]}),
        ]  # fmt: skip
