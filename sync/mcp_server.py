"""A read-only MCP server, so a reviewer's own agent can read the proposals and the record.

    uv run python -m sync.mcp_server        (stdio; see mcp.example.json)

The agent can read. It cannot approve, reject, change a proposal or write to the CRM:
no such tool exists here, the database is opened read-only, and this module never calls
the CRM. A person decides each proposal in the review app.
"""
from __future__ import annotations

import sqlite3

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .app import DECIDED, FIELD_LABELS, RISK_LABELS, describe, plain, story
from .sop import must_preserve
from .store import OPEN, Store

server = MCPServer(
    "bellhaven-sync",
    instructions=(
        "Proposals to correct a CRM against the Bellhaven Senior Living website, and the record of what "
        "was decided. Everything here is read-only: you can help the human reviewer understand a proposal, "
        "but a person decides each one in the review app."
    ),
)


def _store() -> Store:
    try:
        return Store(read_only=True)
    except sqlite3.OperationalError:
        raise ToolError("No data yet. Run the pipeline first: uv run python -m sync.pipeline") from None


def _names(proposals: list[dict]) -> dict[str, str]:
    """Account names as stored with the evidence, so nothing here needs the CRM."""
    names = {}
    for proposal in proposals:
        evidence = proposal["evidence"]
        for account in [evidence.get("crm")] + list(evidence.get("related") or []):
            if not account:
                continue
            names[account["account_id"]] = account["name"]
            if account.get("parent_id") and account.get("parent_name"):
                names[account["parent_id"]] = account["parent_name"]
    return names


@server.tool()
def list_proposals() -> dict:
    """Every proposal that still waits for a reviewer's decision: its id, type, facility and a one-line summary."""
    proposals = _store().proposals(OPEN)
    names = _names(proposals)
    rows, by_type = [], {}
    for proposal in proposals:
        facility, summary = describe(proposal, names)
        kind = RISK_LABELS[proposal["risk"]]
        by_type[kind] = by_type.get(kind, 0) + 1
        rows.append({"fingerprint": proposal["fingerprint"], "type": kind, "facility": facility, "summary": summary})
    return {"waiting": len(rows), "by_type": by_type, "proposals": rows}


@server.tool()
def get_proposal(fingerprint: str) -> dict:
    """One proposal in full: what would change, why, the website and CRM facts side by side, and the billing rule."""
    store = _store()
    proposal = store.proposal(fingerprint)
    if not proposal:
        raise ToolError(f"No proposal {fingerprint}. Use list_proposals for the ids.")
    names = _names(store.proposals(OPEN) + [proposal])
    facility, summary = describe(proposal, names)
    crm = proposal["evidence"].get("crm")
    return {
        "fingerprint": fingerprint, "status": proposal["status"], "type": RISK_LABELS[proposal["risk"]],
        "facility": facility, "summary": summary, "in_words": story(proposal, names),
        "changes": [
            {"field": FIELD_LABELS.get(field, field), "now": was, "proposed": new,
             "starts_unticked_because": (proposal.get("optional") or {}).get(field)}
            for field, (was, new) in proposal["changes"].items()
        ],
        "new_account": proposal["new_account"],
        "reasons": [plain(reason) for reason in proposal["reasons"]],
        "billing_rule": crm and {
            "lifetime_revenue": crm.get("lifetime_revenue"), "outstanding_ar": crm.get("outstanding_ar"),
            "applies": must_preserve(crm),
            "rule": "An account with revenue history and outstanding AR is never re-parented or closed.",
        },
        "website": proposal["evidence"].get("website"),
        "crm_account": crm,
        "other_accounts_looked_at": proposal["evidence"].get("related") or [],
    }


@server.tool()
def list_decisions() -> dict:
    """What reviewers have decided so far: the proposal, the outcome, who decided, when, and their note."""
    rows = [
        {"fingerprint": p["fingerprint"], "proposal": plain(p["title"]), "outcome": p["status"], "decided_by": p["reviewer"],
         "decided_at": p["decided_at"], "result": plain(p["message"]), "note": (p["decision"] or {}).get("note", "")}
        for p in _store().proposals(DECIDED)
    ]
    return {"decided": len(rows), "decisions": rows}


@server.tool()
def ledger_status() -> dict:
    """Whether the hash chain is intact, and how many decisions, writes and carried-over writes it holds."""
    store = _store()
    intact, message = store.verify_ledger()
    kinds = [entry["kind"] for entry in store.ledger()]
    return {"intact": intact, "message": message, "decisions": kinds.count("decision"), "writes": kinds.count("write"),
            "carried_over": kinds.count("carried")}


if __name__ == "__main__":
    server.run()
