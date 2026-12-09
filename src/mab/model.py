"""Model backends behind one interface.

* ClaudeBackend   - Claude through the Anthropic SDK (Messages API tool use, server-side refusal fallbacks).
* OfflineBackend  - a deterministic router and specialists on the same tools, so the demo, tests and CI evals run
                    without an API key; it is also the baseline Claude is scored against.
* ScriptedBackend - replays fixed turns, to test the guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "medium"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError('pip install "multi-agent-bank[claude]" to use Claude') from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("MAB_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:  # pragma: no cover
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=4000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}
        return ModelTurn(list(resp.content), calls, text, resp.stop_reason or "end_turn", resp.model, usage,
                         getattr(resp, "_request_id", None))  # fmt: skip


def _results(messages: list[dict]) -> dict[str, tuple[dict, bool]]:
    last = messages[-1]
    out: dict[str, tuple[dict, bool]] = {}
    if last["role"] == "user" and isinstance(last["content"], list):
        for b in last["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                out[b["tool_use_id"]] = (json.loads(b["content"]), bool(b.get("is_error")))
    return out


def _turn(model: str, text: str, calls: list[tuple[str, str, dict]] | None = None) -> ModelTurn:
    calls = calls or []
    content: list[dict] = [{"type": "text", "text": text}] if text else []
    for cid, name, inp in calls:
        content.append({"type": "tool_use", "id": cid, "name": name, "input": inp})
    return ModelTurn(
        content, [ToolCall(c, n, i) for c, n, i in calls], text, "tool_use" if calls else "end_turn", model, {}
    )


def _task(messages: list[dict]) -> str:
    return next(m["content"] for m in messages if m["role"] == "user" and isinstance(m["content"], str))


class OfflineRouter:
    """Split a customer message into domain tasks by keyword and delegate each one."""

    name = "offline"
    model = "offline-router"

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if _results(messages):
            return _turn(self.model, "Delegated.")
        text = _task(messages)
        parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\s+and also\s+|,?\s+and then\s+|;\s*", text) if p.strip()]
        calls = []
        for i, p in enumerate(parts):
            low = p.lower()
            if re.search(r"\b(pay|send|transfer)\b", low):
                dom = "payments"
            elif re.search(r"\b(address|moved|card|complain|complaint)\b", low):
                dom = "servicing"
            elif re.search(r"\b(balance|how much|accounts?)\b", low):
                dom = "accounts"
            else:
                continue
            calls.append((f"d{i}", "delegate", {"domain": dom, "task": p}))
        if not calls:
            return _turn(self.model, "I can help with balances, payments and account servicing.")
        return _turn(self.model, "", calls)


class OfflineSpecialist:
    """One domain specialist working through the gateway tools (names use __ in place of dots)."""

    name = "offline"

    def __init__(self, domain: str, customer: str):
        self.domain, self.customer, self.step = domain, customer, 0
        self.model = f"offline-{domain}-agent"

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        self.step += 1
        task = _task(messages)
        low = task.lower()
        res = _results(messages)
        c = {"customer": self.customer}
        if self.domain == "accounts":
            if self.step == 1:
                return _turn(self.model, "", [("a", "accounts__list", c)])
            accs = res["a"][0]["accounts"]
            return _turn(
                self.model,
                "; ".join(f"{a['type']} {a['account']}: £{a['available'] / 100:,.2f} available" for a in accs),
            )
        if self.domain == "servicing":
            if self.step == 1:
                m = re.search(r"address to (.+?)[.!]?$", task, re.I)
                if m:
                    return _turn(
                        self.model, "", [("s", "servicing__address_change", {**c, "new_address": m.group(1).strip()})]
                    )
                if "card" in low:
                    reason = "stolen" if "stolen" in low else "damaged" if "damaged" in low else "lost"
                    return _turn(self.model, "", [("s", "servicing__replace_card", {**c, "reason": reason})])
                return _turn(self.model, "", [("s", "servicing__complaint", {**c, "summary": task[:500]})])
            r, err = res["s"]
            return _turn(self.model, f"Couldn't do that: {r.get('declined') or r.get('error')}" if err else
                         f"Request {r['record']} raised as {r['proposal']}, pending approval.")  # fmt: skip
        # payments
        if self.step == 1:
            return _turn(self.model, "", [("a", "accounts__list", c), ("p", "payments__list_payees", c)])
        if self.step == 2:
            amt = re.search(r"£\s?(\d[\d,]*(?:\.\d{2})?)", task)
            payees = res["p"][0]["payees"]
            match = [p for p in payees if p["name"].split()[0].lower() in low]
            if not (amt and match):
                return _turn(self.model, "I can only pay a saved payee, with an amount in pounds.")
            cur = next(a for a in res["a"][0]["accounts"] if a["type"] == "current")
            ref = re.search(r"\bfor ([a-z0-9 ]{1,18})", low)
            return _turn(self.model, "", [("r", "payments__request", {**c, "account": cur["account"], "payee": match[0]["payee"],
                                          "amount": round(float(amt.group(1).replace(",", "")) * 100),
                                          "reference": (ref.group(1).strip() if ref else "Payment")[:18]})])  # fmt: skip
        r, err = res["r"]
        return _turn(self.model, f"Couldn't set that up: {r.get('declined') or r.get('error')}" if err else
                     f"Payment {r['record']} requested as {r['proposal']}; it runs after approval.")  # fmt: skip


class ScriptedBackend:
    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn([{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model)
        calls = [ToolCall(f"s{self.i}-{k}", n, inp) for k, (n, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        return ModelTurn([{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls],
                         calls, "", "tool_use", self.model)  # fmt: skip


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
