"""Write one approved proposal to the CRM.

Time passes between a proposal and its approval. So before any write, the live
account is read again and the proposal is checked against it:

  - every field the proposal changes must still hold the value it was proposed on
  - the billing rule is applied again to the live revenue and AR

If either check fails, nothing is written and the proposal is marked blocked.
After a write, the account is read back: the fields sent must be stored, and no
other field may have changed.

Outcomes:
  applied      written and confirmed
  blocked      nothing written; the live CRM no longer supports the proposal
  failed       the CRM refused or could not be reached; safe to approve again
  unconfirmed  a write happened but the account does not look as expected;
               a person must check it, and it is never retried automatically
"""
from __future__ import annotations

from datetime import date

from .crm import Crm, CrmError
from .match import add_note, same_building
from .sop import must_preserve
from .store import Store

# Fields the CRM maintains itself; they are allowed to differ after a write.
DERIVED_FIELDS = {"updated_at", "parent_name"}


class Blocked(Exception):
    """The live CRM no longer supports this proposal. Nothing was written."""


class Unconfirmed(Exception):
    """A write went through, but reading the account back shows something unexpected."""


def apply_proposal(proposal: dict, crm: Crm, store: Store, only: set[str] | None = None,
                   reviewer: str = "") -> tuple[str, str]:
    """Returns (status, message). `only` limits a field update to the lines the reviewer ticked.
    `reviewer` is recorded with every write."""
    try:
        return "applied", _apply(proposal, crm, store, only, reviewer)
    except Blocked as stop:
        return "blocked", str(stop)
    except Unconfirmed as doubt:
        return "unconfirmed", str(doubt)
    except CrmError as error:
        return "failed", str(error)
    except Exception as error:  # a timeout or an unreadable answer, possibly after the write
        return "failed", f"Unexpected error, and the write may have happened: {error!r}. Check the account before approving again."


def _apply(proposal: dict, crm: Crm, store: Store, only: set[str] | None = None, reviewer: str = "") -> str:
    action, changes = proposal["action"], dict(proposal["changes"])
    if action == "update" and only is not None:
        # Lines of a field update are independent, so the reviewer may apply some and leave others.
        changes = {name: pair for name, pair in changes.items() if name in only}
        if not changes:
            raise Blocked("No change was ticked, so nothing was written.")

    if action == "create":
        existing = _open_account_at(proposal["new_account"], crm)
        if existing:
            raise Blocked(f"Account {existing['account_id']} ({existing['name']}) now exists at this address. Run the pipeline again.")
        created = _create(proposal, crm, store, reviewer)
        return f"Created account {created['account_id']}."

    live = crm.get_account(proposal["account_id"])
    for name, (was, _) in changes.items():
        if live.get(name) != was:
            raise Blocked(f"{name} was {was!r} when proposed and is {live.get(name)!r} now. Run the pipeline again.")

    if "parent_id" in changes and must_preserve(live):
        raise Blocked(
            f"Billing rule: the account now has lifetime revenue ${live['lifetime_revenue']:,} and outstanding AR "
            f"${live['outstanding_ar']:,}. Its parent must not change. Run the pipeline again."
        )
    if action == "duplicate" and must_preserve(live):
        raise Blocked("Billing rule: the account now has revenue history and outstanding AR. It must be preserved, not closed.")
    if action == "chow" and not must_preserve(live):
        raise Blocked("The billing rule no longer applies to this account. Run the pipeline again for a direct move.")

    created_id = None
    if action == "chow" and proposal["new_account"]:
        existing = _open_account_at(proposal["new_account"], crm)
        new_id = existing["account_id"] if existing else _create(proposal, crm, store, reviewer)["account_id"]
        created_id = None if existing else new_id
        changes["chow_current_account"] = [changes["chow_current_account"][0], new_id]

    fields = {name: new for name, (_, new) in changes.items()}
    if "phone" in fields and live.get("phone"):
        # A replaced number is moved to the note, never thrown away.
        fields["note"] = add_note(
            live.get("note") or "",
            f"Previous phone {live['phone']} replaced with the website number on {date.today().isoformat()}.",
        )
    crm.update_account(live["account_id"], fields)
    after = _read_back(live["account_id"], crm, store, proposal, "PATCH", fields, live, reviewer)
    store.record_write(proposal["fingerprint"], "PATCH", live["account_id"], fields, live, after, reviewer)
    _confirm(fields, after, before=live)
    if action == "chow":
        made = f"Created account {created_id}. " if created_id else ""
        return f"{made}Account {live['account_id']} was left as it is, apart from its pointer to {fields['chow_current_account']}."
    return f"Updated account {live['account_id']}: {', '.join(fields)}."


def _create(proposal: dict, crm: Crm, store: Store, reviewer: str = "") -> dict:
    fields = proposal["new_account"]
    created = crm.create_account(fields)
    after = _read_back(created["account_id"], crm, store, proposal, "POST", fields, None, reviewer)
    store.record_write(proposal["fingerprint"], "POST", after["account_id"], fields, None, after, reviewer)
    _confirm(fields, after)
    return after


def _read_back(account_id: str, crm: Crm, store: Store, proposal: dict, method: str, sent: dict,
               before: dict | None, reviewer: str) -> dict:
    """Read the account after a write. If that read fails, the write is still recorded, so the
    ledger never misses a change that reached the CRM, and the result is left for a person to check."""
    try:
        return crm.get_account(account_id)
    except CrmError as error:
        store.record_write(proposal["fingerprint"], method, account_id, sent, before, {"read_back_failed": str(error)}, reviewer)
        raise Unconfirmed(f"The write was sent, but account {account_id} could not be read back: {error}") from error


def _confirm(sent: dict, after: dict, before: dict | None = None) -> None:
    not_stored = [name for name, value in sent.items() if after.get(name) != value]
    if not_stored:
        raise Unconfirmed(f"Account {after['account_id']} was written, but the CRM did not store: {', '.join(not_stored)}.")
    if before is not None:
        moved = [
            name for name in before
            if name not in sent and name not in DERIVED_FIELDS and after.get(name) != before[name]
        ]
        if moved:
            raise Unconfirmed(f"Account {after['account_id']} was written, and fields that were not sent also changed: {', '.join(moved)}.")


def _open_account_at(new_account: dict, crm: Crm) -> dict | None:
    """An account that is already at this address under the same parent, not closed out."""
    for account in crm.list_accounts():
        if (
            account["parent_id"] == new_account["parent_id"]
            and not account["duplicate_of_account"]
            and not account["chow_current_account"]
            and same_building(
                account, new_account["billing_street"], new_account["billing_city"],
                new_account["billing_state"], new_account["billing_zip"],
            )
        ):
            return account
    return None
