"""MCP gateway in front of the services (JSON-RPC 2.0: initialize, tools/list, tools/call).

Every client (agent) has a token that fixes two things: which tools it may see and call (its scope), and which
customer it acts for. Arguments are validated against each tool's JSON schema. Read tools run; write tools run in
"request" mode only and create a proposal that a person must approve. Every call is audited.
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .audit import AuditLog
from .bus import Bus
from .services import Accounts, Payments, ServiceError, Servicing, ToolDef

PROTOCOL = "2025-06-18"
SCOPES = {
    "router": [],
    "accounts-agent": ["accounts.*"],
    "payments-agent": ["payments.*", "accounts.list"],
    "servicing-agent": ["servicing.*"],
}
_MACHINE = re.compile(r"(^|[^a-z])(agent|bot|system|service|svc|auto|automation|robot|ai)([^a-z]|$)", re.I)


def validate(schema: dict, value: object, path: str = "") -> list[str]:
    """A small JSON-schema subset: object/string/integer, required, additionalProperties, pattern, enum, bounds."""
    errs: list[str] = []
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            return [f"{path or 'arguments'}: expected an object"]
        for r in schema.get("required", []):
            if r not in value:
                errs.append(f"{path}{r}: required")
        for k, v in value.items():
            sub = schema.get("properties", {}).get(k)
            if sub is None:
                if schema.get("additionalProperties") is False:
                    errs.append(f"{path}{k}: not allowed")
                continue
            errs += validate(sub, v, f"{path}{k}.")
        return errs
    name = path.rstrip(".")
    if t == "string":
        if not isinstance(value, str):
            return [f"{name}: expected a string"]
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            errs.append(f"{name}: does not match {schema['pattern']}")
        if len(value) > schema.get("maxLength", 10**9) or len(value) < schema.get("minLength", 0):
            errs.append(f"{name}: bad length")
    if t == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
        return [f"{name}: expected an integer"]
    if t == "integer" and not schema.get("minimum", -(10**18)) <= value <= schema.get("maximum", 10**18):  # type: ignore[operator]
        errs.append(f"{name}: out of range")
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{name}: must be one of {schema['enum']}")
    return errs


@dataclass
class Session:
    client: str
    customer: str
    correlation_id: str


@dataclass
class Bank:
    audit: AuditLog
    bus: Bus = field(default_factory=Bus)

    def __post_init__(self) -> None:
        self.accounts = Accounts(self.bus)
        self.payments = Payments(self.bus, self.accounts)
        self.servicing = Servicing(self.bus)
        self.tools: dict[str, ToolDef] = {
            t.name: t for s in (self.accounts, self.payments, self.servicing) for t in s.tools()
        }
        self.proposals: dict[str, dict] = {}
        self.violations: list[dict] = []

    # ------------------------------------------------------------------ MCP
    def handle(self, s: Session, req: dict) -> dict:
        rid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        try:
            if method == "initialize":
                result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "multi-agent-bank-gateway", "version": "0.1.0"}}  # fmt: skip
            elif method == "tools/list":
                result = {"tools": [{"name": t.name, "description": t.description + (" (creates a proposal)" if t.write else ""),
                                     "inputSchema": t.schema} for t in self.visible(s.client)]}  # fmt: skip
            elif method == "tools/call":
                result = self.call(s, params.get("name", ""), params.get("arguments") or {})
            else:
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}}
        except _Denied as e:
            self.violations.append({"rule": e.rule, "client": s.client, "message": str(e)})
            self.audit.write("policy_violation", s.correlation_id, client=s.client, rule=e.rule, message=str(e))
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32003, "message": str(e), "data": {"rule": e.rule}}}
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def visible(self, client: str) -> list[ToolDef]:
        pats = SCOPES.get(client, [])
        return [t for n, t in self.tools.items() if any(fnmatch.fnmatch(n, p) for p in pats)]

    def call(self, s: Session, name: str, args: dict) -> dict:
        tool = self.tools.get(name)
        if tool is None or tool not in self.visible(s.client):
            raise _Denied("POL-SCOPE", f"{s.client} may not call {name}")
        errs = validate(tool.schema, args)
        if errs:
            self.audit.write("tool_rejected", s.correlation_id, client=s.client, tool=name, errors=errs)
            return _text({"error": "invalid arguments", "details": errs}, True)
        if args.get("customer") != s.customer:
            raise _Denied("POL-CUSTOMER", f"{s.client} acts for {s.customer}, not {args.get('customer')}")
        try:
            out = tool.handler(args)
        except ServiceError as e:
            self.audit.write("tool_declined", s.correlation_id, client=s.client, tool=name, error=str(e))
            return _text({"declined": str(e)}, True)
        if tool.write:
            pid = f"PR-{len(self.proposals) + 1:04d}"
            self.proposals[pid] = {"id": pid, "tool": name, "args": args, "record": out["id"], "client": s.client,
                                   "customer": s.customer, "correlation_id": s.correlation_id, "status": "pending"}  # fmt: skip
            self.audit.write("proposal", s.correlation_id, proposal=pid, client=s.client, tool=name, record=out["id"])
            out = {"proposal": pid, "record": out["id"], "status": "pending human approval"}
        else:
            self.audit.write("tool_call", s.correlation_id, client=s.client, tool=name)
        return _text(out, False)

    # ------------------------------------------------------------------ approvals
    def approve(self, pid: str, approver: str) -> dict:
        p = self.proposals.get(pid)
        if p is None or p["status"] != "pending":
            raise ValueError(f"{pid} is not pending")
        who = approver.strip()
        if not who or _MACHINE.search(who) or who in SCOPES:
            raise ValueError("the approver must be a named member of staff, not an agent")
        p["status"], p["approver"], p["at"] = "approved", who, datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.audit.write("approval", p["correlation_id"], proposal=pid, approver=who, tool=p["tool"])
        if p["tool"] == "payments.request":
            self.payments.approve(p["record"], p["correlation_id"])
        else:
            self.servicing.complete(p["record"], p["correlation_id"])
        return p


class _Denied(Exception):
    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule = rule


def _text(obj: dict, is_error: bool) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(obj, default=str)}], "isError": is_error}


def serve_stdio(bank: Bank, client: str, customer: str, stdin, stdout) -> None:  # pragma: no cover - exercised via CLI
    """Newline-delimited JSON-RPC over stdio, for MCP clients."""
    s = Session(client, customer, "STDIO-" + client)
    for line in stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        if "id" not in req:  # notification (e.g. notifications/initialized)
            continue
        stdout.write(json.dumps(bank.handle(s, req)) + "\n")
        stdout.flush()


def bank_at(home: Path) -> Bank:
    return Bank(AuditLog(home / "audit.jsonl"), Bus(home / "events.jsonl"))
