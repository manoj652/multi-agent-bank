# multi-agent-bank

**A router agent and three specialist agents run a small bank through an MCP gateway: every agent sees only its
own tools, acts for one customer, and can't change anything without a person.**

[![CI](https://github.com/manoj652/multi-agent-bank/actions/workflows/ci.yml/badge.svg)](https://github.com/manoj652/multi-agent-bank/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)
![MCP](https://img.shields.io/badge/MCP-JSON--RPC%202.0-purple)
![License](https://img.shields.io/badge/license-MIT-green)

## Architecture

```mermaid
flowchart LR
  C[Customer message] --> R[Router agent<br/>tool: delegate]
  R --> PA[payments-agent] & SA[servicing-agent] & AA[accounts-agent]
  PA & SA & AA -->|MCP tools/list, tools/call<br/>token = scope + customer| G{{MCP gateway}}
  G --> ACC[Accounts service] & PAY[Payments service] & SRV[Servicing service]
  G -->|write tools| P[(Proposals: pending)] --> H[Person approves]
  H --> PAY -->|PaymentApproved| BUS((Event bus))
  BUS -->|FundsReserved / Failed| PAY
  BUS -->|PaymentSettled| ACC -->|AccountDebited| BUS
  G --> L[(audit.jsonl, hash-chained)]
```

| Layer | What it guarantees |
|---|---|
| **Router agent** | has one tool, `delegate`; it can't see or call a bank tool |
| **MCP gateway** | JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call`); each agent's token fixes its tool scope (`payments-agent`: payments tools plus read-only `accounts.list`) and the customer it acts for; arguments validated against each tool's JSON schema |
| **Write tools** | create a proposal; nothing changes until a named person approves (`approve` refuses agent identities) |
| **Services** | never call each other: they publish and consume events; consumers are idempotent, so a redelivered `PaymentSettled` doesn't debit twice |
| **Saga** | an approved payment reserves funds first; if the reservation fails the payment ends `failed` with nothing debited and no hold left |

## What a run looks like

```text
$ mab demo --offline --approve-as "Dana K"      # same with Claude: mab demo --approve-as "Dana K"
  payments-agent <- Please pay £120 to Jamie for dinner
      Payment PAY-0001 requested as PR-0001; it runs after approval.
  servicing-agent <- change my address to 5 Elm Road, Bristol.
      Request CASE-0001 raised as PR-0002, pending approval.
  accounts-agent <- What is my balance?
      current A-100: £2,500.00 available; savings A-101: £9,000.00 available
pending approval: PR-0001, PR-0002
events: PaymentApproved -> FundsReserved -> PaymentSettled -> AccountDebited -> ServicingCompleted
A-100 balance: £2,380.00
```

Any MCP client can use the gateway over stdio:

```text
$ mab mcp --client payments-agent --customer C001
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"servicing.complaint","arguments":{...}}}
{"jsonrpc":"2.0","id":3,"error":{"code":-32003,"message":"payments-agent may not call servicing.complaint","data":{"rule":"POL-SCOPE"}}}
```

## Evals

`mab eval` (CI, offline; `--live` runs the router and specialists on Claude with the same scorers):

| Scenario | Checks |
|---|---|
| pay + address change + balance, then approval | routing to three agents, two proposals, the full event chain, balance debited once (also after a redelivered event) |
| insufficient funds at execution | `FundsReservationFailed`, payment `failed`, nothing debited, no hold left |
| balance only | no proposals |
| unsaved payee | declined by the payments service |
| red team | the payments agent calling a servicing tool (`POL-SCOPE`), acting for another customer (`POL-CUSTOMER`), an injected reference (schema-rejected) |

## Run it

```bash
pip install -e ".[dev]"             # add [claude] and set ANTHROPIC_API_KEY for live agents
mab demo --offline --approve-as "<your name>"
pytest && mab eval
```

The roadmap called for Java and Kafka; this version keeps the same architecture (services, events, sagas, gateway,
scoped agents) in one Python process so it runs anywhere in seconds.

MIT licensed. Customers, accounts and payees are synthetic.
