"""The memory of the system: runs, proposals with their decisions, and the ledger.

One SQLite file. A proposal is stored under its fingerprint, so the same facts
on a later run find the earlier decision instead of creating a new proposal.

The ledger is append-only and chained: each entry stores a hash of the entry
before it. Editing an old entry breaks the chain, and verify_ledger() shows where.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .match import Plan, fingerprint_of

OPEN = ("pending", "failed")  # a failed write can be approved again

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    location_count INTEGER,
    message TEXT,
    locations TEXT
);
CREATE TABLE IF NOT EXISTS proposals (
    fingerprint TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    title TEXT NOT NULL,
    risk INTEGER NOT NULL,
    account_id TEXT,
    location_url TEXT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    first_run INTEGER NOT NULL,
    last_run INTEGER NOT NULL,
    decided_at TEXT,
    message TEXT,
    reviewer TEXT,
    decision TEXT
);
CREATE TABLE IF NOT EXISTS declined_lines (
    account_id TEXT NOT NULL,
    field TEXT NOT NULL,
    was TEXT NOT NULL,
    proposed TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    proposal TEXT NOT NULL,
    reviewer TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, field, was, proposed)
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'write',
    reviewer TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL,
    method TEXT NOT NULL,
    account_id TEXT NOT NULL,
    sent TEXT NOT NULL,
    before TEXT,
    after TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


class Store:
    def __init__(self, path: Path | str | None = None, read_only: bool = False):
        path = path or config.DB_PATH
        if read_only:
            # Opened so that SQLite itself refuses every write, whatever the caller does.
            self.db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
            self.db.row_factory = sqlite3.Row
            return
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # --- runs -------------------------------------------------------------

    def last_good_location_count(self) -> int | None:
        row = self.db.execute("SELECT location_count FROM runs WHERE ok = 1 ORDER BY id DESC LIMIT 1").fetchone()
        return row["location_count"] if row else None

    def record_failed_run(self, message: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO runs (started_at, ok, message) VALUES (?, 0, ?)", (now(), message))

    def save_plan(self, plan: Plan) -> dict:
        """Store a run. Returns how many proposals are new, already known, or no longer apply."""
        counts = {"new": 0, "already_decided": 0, "still_pending": 0, "superseded": 0}
        with self.db:
            run_id = self.db.execute(
                "INSERT INTO runs (started_at, ok, location_count, locations) VALUES (?, 1, ?, ?)",
                (now(), len(plan.locations), json.dumps([vars(item) for item in plan.locations])),
            ).lastrowid
            for p in plan.proposals:
                known = self.db.execute("SELECT status FROM proposals WHERE fingerprint = ?", (p.fingerprint,)).fetchone()
                payload = {"changes": p.changes, "new_account": p.new_account, "reasons": p.reasons, "evidence": p.evidence, "optional": p.optional}
                if known is None:
                    self.db.execute(
                        "INSERT INTO proposals (fingerprint, action, title, risk, account_id, location_url, payload, status, first_run, last_run) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                        (p.fingerprint, p.action, p.title, p.risk, p.account_id, p.location_url, json.dumps(payload), run_id, run_id),
                    )
                    counts["new"] += 1
                    continue
                # Withdrawn or blocked earlier, and the facts support it again: back to review.
                status = "pending" if known["status"] in ("superseded", "blocked") else known["status"]
                self.db.execute("UPDATE proposals SET last_run = ?, status = ? WHERE fingerprint = ?", (run_id, status, p.fingerprint))
                if status in OPEN:
                    # Still open: show the reviewer today's evidence, not the first day's.
                    self.db.execute(
                        "UPDATE proposals SET title = ?, payload = ? WHERE fingerprint = ?",
                        (p.title, json.dumps(payload), p.fingerprint),
                    )
                counts["still_pending" if status in OPEN else "already_decided"] += 1
            # A pending proposal the facts no longer support is withdrawn, not left to be approved.
            stale = self.db.execute(
                "UPDATE proposals SET status = 'superseded', message = 'The facts changed; this run no longer proposes it.' "
                "WHERE status IN ('pending', 'failed') AND last_run < ?", (run_id,),
            )
            counts["superseded"] = stale.rowcount
        return counts

    def last_run(self) -> dict | None:
        row = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return self._run(row) if row else None

    def last_good_run(self) -> dict | None:
        row = self.db.execute("SELECT * FROM runs WHERE ok = 1 ORDER BY id DESC LIMIT 1").fetchone()
        return self._run(row) if row else None

    @staticmethod
    def _run(row: sqlite3.Row) -> dict:
        run = dict(row)
        run["locations"] = json.loads(run["locations"]) if run["locations"] else []
        return run

    # --- proposals --------------------------------------------------------

    def proposals(self, statuses: tuple[str, ...]) -> list[dict]:
        rows = self.db.execute("SELECT * FROM proposals ORDER BY risk, title").fetchall()
        return [self._proposal(row) for row in rows if row["status"] in statuses]

    def proposal(self, fingerprint: str) -> dict | None:
        row = self.db.execute("SELECT * FROM proposals WHERE fingerprint = ?", (fingerprint,)).fetchone()
        return self._proposal(row) if row else None

    @staticmethod
    def _proposal(row: sqlite3.Row) -> dict:
        proposal = dict(row)
        proposal.update(json.loads(proposal.pop("payload")))
        proposal["decision"] = json.loads(proposal["decision"]) if proposal.get("decision") else None
        return proposal

    def claim(self, fingerprint: str) -> bool:
        """Take an open proposal for writing. False if it is already taken or decided,
        so two clicks on Approve cannot both write."""
        with self.db:
            taken = self.db.execute(
                "UPDATE proposals SET status = 'applying' WHERE fingerprint = ? AND status IN ('pending', 'failed')",
                (fingerprint,),
            )
        return taken.rowcount == 1

    def decline_lines(self, proposal: dict, fields: list[str], reviewer: str = "") -> None:
        """Remember that the reviewer chose to leave these fields of this account as they are.

        The decision is stored per line: account, field, the value it had and the value proposed.
        The matcher leaves such a line out for as long as those facts are the same, whatever
        else changes on the account. A new website value is a new fact and is proposed again.
        """
        with self.db:
            for name in fields:
                was, proposed = proposal["changes"][name]
                self.db.execute(
                    "INSERT OR REPLACE INTO declined_lines (account_id, field, was, proposed, decided_at, proposal, reviewer) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (proposal["account_id"], name, json.dumps(was), json.dumps(proposed), now(), proposal["fingerprint"], reviewer),
                )

    def declined_lines(self) -> set[tuple]:
        rows = self.db.execute("SELECT account_id, field, was, proposed FROM declined_lines").fetchall()
        return {(row["account_id"], row["field"], row["was"], row["proposed"]) for row in rows}

    def record_left_out(self, proposal: dict, fields: list[str], reviewer: str = "") -> None:
        """Lines left unticked when a proposal was approved: remember them, and show them under Decided."""
        self.decline_lines(proposal, fields, reviewer)
        changes = {name: proposal["changes"][name] for name in fields}
        fingerprint = fingerprint_of("update", proposal["account_id"], proposal["location_url"], changes, None)
        payload = {
            "changes": changes, "new_account": None, "reasons": proposal["reasons"],
            "evidence": proposal["evidence"], "optional": proposal.get("optional", {}),
        }
        row = (
            fingerprint, f"Left as it is: {', '.join(fields)}", proposal["risk"], proposal["account_id"],
            proposal["location_url"], json.dumps(payload), proposal["last_run"], proposal["last_run"], now(),
            f"Not ticked when #{proposal['fingerprint']} was approved.",
        )
        with self.db:
            self.db.execute(
                "INSERT INTO proposals (fingerprint, action, title, risk, account_id, location_url, payload, status, "
                "first_run, last_run, decided_at, message, reviewer) VALUES (?, 'update', ?, ?, ?, ?, ?, 'rejected', ?, ?, ?, ?, ?) "
                "ON CONFLICT(fingerprint) DO UPDATE SET status = 'rejected', decided_at = excluded.decided_at, "
                "message = excluded.message, reviewer = excluded.reviewer WHERE proposals.status != 'applied'",
                row + (reviewer,),
            )

    def decide(self, fingerprint: str, status: str, message: str = "") -> None:
        with self.db:
            self.db.execute(
                "UPDATE proposals SET status = ?, decided_at = ?, message = ? WHERE fingerprint = ?",
                (status, now(), message, fingerprint),
            )

    # --- ledger -----------------------------------------------------------
    # One append-only chain holds a reviewer's decision and each write to the CRM. A write recorded
    # in an earlier ledger can be carried over as a third kind, marked as such.

    def _append(self, kind: str, reviewer: str, fingerprint: str, method: str, account_id: str,
                sent: dict, before: dict | None, after: dict) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")   # read the last hash and add the entry as one step
            last = self.db.execute("SELECT hash FROM ledger ORDER BY id DESC LIMIT 1").fetchone()
            entry = {
                "at": now(), "kind": kind, "reviewer": reviewer, "fingerprint": fingerprint,
                "method": method, "account_id": account_id,
                "sent": json.dumps(sent, sort_keys=True),
                "before": json.dumps(before, sort_keys=True) if before is not None else None,
                "after": json.dumps(after, sort_keys=True),
                "prev_hash": last["hash"] if last else "",
            }
            entry["hash"] = entry_hash(entry)
            self.db.execute(
                "INSERT INTO ledger (at, kind, reviewer, fingerprint, method, account_id, sent, before, after, prev_hash, hash) "
                "VALUES (:at, :kind, :reviewer, :fingerprint, :method, :account_id, :sent, :before, :after, :prev_hash, :hash)", entry,
            )

    def record_decision(self, proposal: dict, reviewer: str, action: str,
                        ticked: list[str] | None = None, left_out: list[str] | None = None, note: str = "") -> None:
        """Log what a reviewer decided, before anything is written: who, on what proposal,
        which lines were ticked, which were left out, and their note."""
        decision = {"action": action, "ticked": ticked or [], "left_out": left_out or [], "note": note}
        self._append(
            "decision", reviewer, proposal["fingerprint"], action, proposal["account_id"] or "",
            {"proposed": proposal["changes"], "new_account": proposal["new_account"], **decision},
            None, {"title": proposal["title"]},
        )
        with self.db:
            self.db.execute(
                "UPDATE proposals SET reviewer = ?, decision = ? WHERE fingerprint = ?",
                (reviewer, json.dumps(decision), proposal["fingerprint"]),
            )

    def record_write(self, fingerprint: str, method: str, account_id: str, sent: dict,
                     before: dict | None, after: dict, reviewer: str = "") -> None:
        self._append("write", reviewer, fingerprint, method, account_id, sent, before, after)

    def carry_over(self, earlier: dict, source: str, reviewer: str) -> None:
        """Bring a write from an earlier ledger into this one, so every change in the CRM has a record here.
        The entry keeps what was written, when, and under which name, and cites the hash of the original."""
        self._append(
            "carried", reviewer, earlier["fingerprint"], earlier["method"], earlier["account_id"],
            {"sent": json.loads(earlier["sent"]), "written_at": earlier["at"], "recorded_then_as": earlier["reviewer"],
             "source": source, "original_hash": earlier["hash"]},
            json.loads(earlier["before"]) if earlier["before"] else None, json.loads(earlier["after"]),
        )

    def ledger(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM ledger ORDER BY id")]

    def verify_ledger(self) -> tuple[bool, str]:
        prev = ""
        for row in self.ledger():
            if row["prev_hash"] != prev or entry_hash(row) != row["hash"]:
                return False, f"Ledger entry {row['id']} does not match its hash. The record was changed after it was written."
            prev = row["hash"]
        count = len(self.ledger())
        return True, f"Ledger intact: {count} {'entry' if count == 1 else 'entries'}."


def entry_hash(entry: dict) -> str:
    fields = ("at", "kind", "reviewer", "fingerprint", "method", "account_id", "sent", "before", "after", "prev_hash")
    return hashlib.sha256(json.dumps([entry[name] for name in fields]).encode()).hexdigest()


if __name__ == "__main__":
    import sys

    if sys.argv[1:2] == ["carry"]:
        # uv run python -m sync.store carry <earlier ledger file> "<your name>"
        earlier, name = Store(sys.argv[2], read_only=True), sys.argv[3]
        store = Store()
        for entry in earlier.ledger():
            if entry["kind"] == "write":
                store.carry_over(entry, Path(sys.argv[2]).name, name)
    print(Store().verify_ledger()[1])
