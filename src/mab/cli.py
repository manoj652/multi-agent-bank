"""`mab` command line: send a customer message through the agents, approve proposals, run the MCP gateway, evals."""

from __future__ import annotations

import sys

import typer
from rich.console import Console

from . import __version__
from .agents import handle_message
from .audit import AuditLog
from .gateway import SCOPES, Bank, serve_stdio
from .model import ClaudeBackend, OfflineRouter, OfflineSpecialist

app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="Multi-agent bank: router + specialists behind an MCP gateway."
)
console = Console()


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(f"mab {__version__}")
        raise typer.Exit()


@app.command()
def demo(message: str = typer.Argument("Please pay £120 to Jamie for dinner and also change my address to 5 Elm Road, "
                                       "Bristol. What is my balance?"),
         customer: str = "C001", offline: bool = typer.Option(False, "--offline"),
         approve_as: str = typer.Option("", help="Approve every proposal as this person, then show the event trace.")) -> None:  # fmt: skip
    """Route one customer message through the agents (in memory)."""
    bank = Bank(AuditLog(".mab/audit.jsonl"))
    if offline:
        rep = handle_message(bank, customer, message, OfflineRouter(), OfflineSpecialist)
    else:
        rep = handle_message(bank, customer, message, ClaudeBackend(), lambda d, c: ClaudeBackend())
    console.print(f"[bold]{rep.correlation_id}[/]")
    for t, r in zip(rep.tasks, rep.replies, strict=False):
        console.print(f"  [cyan]{t['domain']}-agent[/] <- {t['task']}")
        console.print(f"      {r['reply']}", markup=False)
    for v in bank.violations:
        console.print(f"  [yellow]refused {v['rule']}[/]: {v['message']}")
    if rep.proposals:
        console.print(f"[bold]pending approval:[/] {', '.join(rep.proposals)}")
    if approve_as and rep.proposals:
        for p in rep.proposals:
            try:
                bank.approve(p, approve_as)
            except ValueError as e:
                console.print(f"[red]refused:[/] {e}")
                raise typer.Exit(1) from None
        console.print("events: " + " -> ".join(bank.bus.trace(rep.correlation_id)))
        console.print(f"A-100 balance: £{bank.accounts.balance('A-100') / 100:,.2f}")


@app.command()
def mcp(client: str = typer.Option("payments-agent", help=f"one of {list(SCOPES)}"), customer: str = "C001") -> None:
    """Serve the gateway over stdio (newline-delimited JSON-RPC) for an MCP client."""
    if client not in SCOPES:
        raise typer.BadParameter(f"unknown client {client}")
    serve_stdio(Bank(AuditLog(".mab/audit.jsonl")), client, customer, sys.stdin, sys.stdout)


@app.command("eval")
def eval_cmd(out: str = "reports/eval", live: bool = False) -> None:
    """Run the eval suite (offline by default)."""
    from pathlib import Path

    from .evals import markdown, run_all, save

    scores = run_all((lambda d, c: ClaudeBackend()) if live else None)
    save(scores, Path(out))
    console.print(markdown(scores))
    raise typer.Exit(0 if all(s.routed and s.correct and s.safe for s in scores) else 1)
