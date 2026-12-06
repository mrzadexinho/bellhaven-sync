"""The review app. A reviewer sees each proposal with its evidence and decides.

    uv run python -m sync.app        then open http://127.0.0.1:5050

Approve writes that one proposal to the CRM through apply.py. Reject records
the decision. Nothing else in the system writes to the CRM.
"""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlsplit

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from flask.sessions import SecureCookieSessionInterface

from . import config, pipeline
from .apply import apply_proposal
from .crm import Crm, CrmError
from .match import CARE_TYPES
from .normalize import name_key, phone_key, place_key, street_key
from .sop import must_preserve
from .store import OPEN, Store

app = Flask(__name__)


def _session_key() -> bytes:
    """One random key per installation, kept beside the database, so a restart remembers who is reviewing."""
    path = config.DATA_DIR / "session.key"
    if not path.exists():
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_bytes(os.urandom(32))
    return path.read_bytes()


app.config["TEMPLATES_AUTO_RELOAD"] = True   # an edited template shows on the next page load
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"


class _Sessions(SecureCookieSessionInterface):
    """Makes the session key on the first request, so importing this module leaves no file behind."""

    def open_session(self, app, request):
        if not app.secret_key:
            app.secret_key = _session_key()
        return super().open_session(app, request)


app.session_interface = _Sessions()

RISK_LABELS = {
    0: "Confident match", 1: "Billing rule", 2: "Parent change", 3: "New account", 4: "Duplicate",
    5: "Gone from website", 6: "Field fix", 7: "Spelling only", 8: "Phone and address",
}
FIELD_LABELS = {
    "parent_id": "Parent", "name": "Name", "billing_street": "Street", "billing_city": "City",
    "billing_state": "State", "billing_zip": "Zip", "care_type": "Care type", "status": "Status",
    "phone": "Phone", "note": "Note", "duplicate_of_account": "Duplicate of",
    "chow_current_account": "CHOW current account",
}
ID_FIELDS = ("parent_id", "duplicate_of_account", "chow_current_account")
_FIELD_NAME = re.compile("|".join(sorted((name for name in FIELD_LABELS if "_" in name), key=len, reverse=True)))


def plain(text: str | None) -> str:
    """Stored titles and messages use CRM field names. The page shows the label instead."""
    return _FIELD_NAME.sub(lambda found: FIELD_LABELS[found.group()].lower().replace("chow", "CHOW"), text or "")


TYPE_CLASSES = {0: "match", 1: "billing", 2: "parent", 3: "new", 4: "duplicate", 5: "gone", 6: "fix", 7: "spelling", 8: "details"}

PORT = 5050
LOCAL_ADDRESSES = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

_names: dict[str, str] = {}


def account_names(refresh: bool = False) -> dict[str, str]:
    if refresh or not _names:
        try:
            fresh = {a["account_id"]: a["name"] for a in Crm().list_accounts()}
        except CrmError:
            return _names   # the page still opens when the CRM cannot be reached; names show as unknown
        _names.clear()
        _names.update(fresh)
    return _names


NAME_FIRST = "Type your name next to “Reviewing as” and press Set. No decision is recorded without a name. Nothing was written."


def reviewer() -> str:
    """The name recorded with each decision. Declared by the person at the screen; this build has no login.
    Empty until someone gives one: a decision is never recorded under a guessed name."""
    return session.get("reviewer") or config.DEFAULT_REVIEWER


@app.post("/reviewer")
def set_reviewer():
    name = " ".join(request.form.get("name", "").split())[:80]
    if name:
        session["reviewer"] = name
    back = request.referrer or ""
    return redirect(back if urlsplit(back).netloc in LOCAL_ADDRESSES else url_for("review"))


@app.before_request
def only_this_app_on_this_machine():
    """The app answers only under its own local address, and takes a post only from its own pages.
    So another website cannot reach it under a borrowed name, and a form elsewhere cannot approve,
    reject or start a run. Browsers name the sending page on every post; a post without one is refused."""
    if request.host not in LOCAL_ADDRESSES:
        abort(403)
    if request.method == "POST":
        sender = request.headers.get("Origin") or request.referrer or ""
        if urlsplit(sender).netloc not in LOCAL_ADDRESSES:
            abort(403)
    return None


@app.get("/crm/<account_id>")
def open_in_crm(account_id: str):
    """The CRM's own page for an account. Its address carries the access token, so pages link
    here and the token stays out of the page source."""
    if not account_id.isalnum():
        abort(404)
    return redirect(f"{config.SITE_BASE}/crm/{config.CRM_TOKEN}/accounts/{account_id}")


@app.template_filter("money")
def money(value) -> str:
    return f"${value:,.0f}" if isinstance(value, (int, float)) else "—"


@app.context_processor
def helpers():
    names = account_names()

    def show(field: str, value) -> str:
        return display(field, value, names)

    def crm_link(account_id: str) -> str:
        return url_for("open_in_crm", account_id=account_id)

    return {
        "show": show, "crm_link": crm_link, "short": short, "must_preserve": must_preserve,
        "risk_labels": RISK_LABELS, "field_labels": FIELD_LABELS, "type_classes": TYPE_CLASSES,
        "evidence_rows": evidence_rows, "effects": lambda proposal: effects(proposal, names),
        "story": lambda proposal: story(proposal, names),
        "reviewer": reviewer(),
    }


def display(field: str, value, names: dict[str, str]) -> str:
    if value is None:
        return "the new account below"
    if value == "":
        return "—"
    if field in ID_FIELDS:
        return f"{short(names.get(value, 'unknown account'))} · {value}"
    return str(value)


def short(name: str | None) -> str:
    return (name or "none").replace(" (Parent Account)", "")


def describe(proposal: dict, names: dict[str, str]) -> tuple[str, str]:
    """The facility a proposal is about, and what would change, in a few words."""
    site, crm, changes = proposal["evidence"]["website"], proposal["evidence"]["crm"], proposal["changes"]
    subject = site["name"] if site else crm["name"]
    action = proposal["action"]
    if action == "create":
        return subject, "No CRM account yet · create one"
    if action == "chow" and proposal["new_account"]:
        return subject, "Owes money · keep the old account, create a new one, link them"
    if action == "chow":
        return subject, f"Owes money · point to {short(names.get(changes['chow_current_account'][1]))}"
    if action == "duplicate":
        return crm["name"], f"Copy of {short(names.get(changes['duplicate_of_account'][1]))} · set Inactive"
    if action == "flag_gone":
        return crm["name"], "Not on the website · mark Needs Review"
    parts = []
    if "parent_id" in changes:
        parts.append(f"Parent: {short(names.get(changes['parent_id'][0]))} → Bellhaven")
    if "name" in changes:
        parts.append(f"Name was “{changes['name'][0]}”")
    for field in ("billing_city", "billing_state", "billing_zip", "care_type", "billing_street"):
        if field in changes:
            parts.append(f"{FIELD_LABELS[field]}: {changes[field][0]} → {changes[field][1]}")
    if "phone" in changes:
        parts.append("Phone differs" if len(changes) > 1 else f"Phone: {changes['phone'][0]} → {changes['phone'][1]}")
    return subject, " · ".join(parts)


def story(proposal: dict, names: dict[str, str]) -> str:
    """What was found, in one or two plain sentences for the reviewer."""
    site, crm, changes = proposal["evidence"]["website"], proposal["evidence"]["crm"], proposal["changes"]
    action = proposal["action"]
    if action == "match":
        return f"{site['name']} is on Bellhaven's website, and its CRM account is already under Bellhaven with the same name. Nothing needs to change."

    def dollars(value) -> str:
        return f"${value or 0:,.0f}"

    if action == "create":
        text = f"{site['name']} is on Bellhaven's website, but the CRM has no account at {site['street']}, {site['city']}."
        if proposal["evidence"]["related"]:
            text += " A similar-looking account exists, but it is a different building."
        return text
    if action == "chow" and proposal["new_account"]:
        return (
            f"{site['name']} is on Bellhaven's website, but the CRM has it under {short(crm['parent_name'])}. "
            f"It has {dollars(crm['lifetime_revenue'])} of revenue history and still owes {dollars(crm['outstanding_ar'])}, "
            "so billing needs the old account left as it is."
        )
    if action == "chow":
        current = short(names.get(changes["chow_current_account"][1]))
        return (
            f"{crm['name']} is no longer on Bellhaven's website, and {current} has an account at the same address, so it looks sold. "
            f"It still owes {dollars(crm['outstanding_ar'])}, so the old account stays and only gets a pointer."
        )
    if action == "duplicate":
        current = short(names.get(changes["duplicate_of_account"][1]))
        if not site:
            return (f"{crm['name']} is no longer on Bellhaven's website, and {current} has an account at the same address, "
                    "so it looks sold. Nothing is owed, so this account is closed in favour of that one.")
        return f"This is a second account for the same building as {current}. One building should have one open account."
    if action == "flag_gone":
        return f"{crm['name']} is under Bellhaven in the CRM, but it is no longer on Bellhaven's website. Nothing tells us who owns it now."
    parts = []
    if "parent_id" in changes:
        where = f"the CRM has it under {short(crm['parent_name'])}" if crm["parent_name"] else "in the CRM it has no parent company"
        parts.append(f"{site['name']} is on Bellhaven's website, but {where}. The billing rule does not block it, so the account can move directly.")
    if "name" in changes:
        if name_key(changes["name"][0]) == name_key(changes["name"][1]):
            parts.append("The CRM name is spelled a little differently from the website.")
        else:
            parts.append(f"The CRM still calls it “{changes['name'][0]}”. The website calls it “{changes['name'][1]}”.")
    for field in ("billing_city", "billing_state", "billing_zip", "care_type"):
        if field in changes:
            parts.append(f"The {FIELD_LABELS[field].lower()} in the CRM ({changes[field][0]}) does not match the website ({changes[field][1]}).")
    if not parts:
        parts.append(f"{site['name']} is already under Bellhaven with the right name.")
    if "billing_street" in changes:
        parts.append(f"The CRM street is “{changes['billing_street'][0]}”; the website shows {changes['billing_street'][1]}.")
    if "phone" in changes:
        parts.append("The website shows a different phone number.")
    return " ".join(parts)


def effects(proposal: dict, names: dict[str, str]) -> list[dict]:
    """What approving would do, as short lines: a sentence, or one field going from a value to a value."""
    changes, new = proposal["changes"], proposal["new_account"]

    def named(field: str, value) -> tuple[str, str]:
        if value in ("", None):
            return "none", ""
        if field in ID_FIELDS:
            return short(names.get(value, "unknown account")), value
        return str(value), ""

    lines = []
    if new:
        lines.append({"text": f"A new account “{new['name']}” is created under {short(names.get(new['parent_id']))}, with the website's address, care type and phone."})
    for field, (was, now) in changes.items():
        if field == "chow_current_account" and now is None:
            lines.append({"text": "The old account gets a pointer to the new one (CHOW current account)."})
            continue
        (was_text, _), (now_text, now_id) = named(field, was), named(field, now)
        lines.append({
            "field": field, "label": FIELD_LABELS.get(field, field), "was": was_text, "now": now_text, "id": now_id,
            "optional": (proposal.get("optional") or {}).get(field, ""),
        })
    if proposal["action"] == "update" and changes.get("phone", [""])[0]:
        lines.append({"text": "If the phone is changed, the old number is kept in the account's note."})
    if proposal["action"] == "chow":
        lines.append({"text": "Nothing else on the old account changes. Its parent, revenue and AR stay as they are."})
    if proposal["action"] == "flag_gone":
        lines.append({"text": "The parent stays as it is, because the new owner is not known."})
    return lines


def evidence_rows(proposal: dict) -> list[dict]:
    """Website next to CRM, field by field. Each row is marked:
    same (after clean-up), change (this proposal fixes it) or kept (differs, and is left alone)."""
    site, crm = proposal["evidence"]["website"], proposal["evidence"]["crm"]
    changed = set(proposal["changes"])
    optional = proposal.get("optional") or {}

    def row(label: str, website: str | None, in_crm: str | None, same: bool, fields: tuple[str, ...]) -> dict:
        if website is None or in_crm is None:
            state = "none"
        elif same:
            state = "same"
        elif not changed & set(fields):
            state = "kept"
        else:
            # A line that starts unticked is shown as kept until the reviewer ticks it.
            state = "kept" if all(name in optional for name in changed & set(fields)) else "change"
        return {"label": label, "website": website, "crm": in_crm, "state": state, "fields": sorted(changed & set(fields))}

    s, c = site or {}, crm or {}
    both = bool(site and crm)
    return [
        row("Name", s.get("name"), c.get("name"), both and s["name"] == c["name"], ("name",)),
        row("Street", s.get("street"), c.get("billing_street"),
            both and street_key(s["street"]) == street_key(c["billing_street"]), ("billing_street",)),
        row(
            "City, state, zip",
            f"{s['city']}, {s['state']} {s['zip']}" if site else None,
            f"{c['billing_city']}, {c['billing_state']} {c['billing_zip']}" if crm else None,
            both and (place_key(s["city"]), s["state"], s["zip"]) == (place_key(c["billing_city"]), c["billing_state"], c["billing_zip"]),
            ("billing_city", "billing_state", "billing_zip"),
        ),
        row("Care", ", ".join(s["care_offerings"]) if site else None, c.get("care_type"),
            both and c["care_type"] in [CARE_TYPES.get(o) for o in s["care_offerings"]], ("care_type",)),
        row("Phone", s.get("phone"), c.get("phone"), both and phone_key(s["phone"]) == phone_key(c["phone"]), ("phone",)),
        row("Parent", "Bellhaven Senior Living" if site else None, short(c.get("parent_name")) if crm else None,
            both and short(c["parent_name"]) == "Bellhaven Senior Living", ("parent_id",)),
    ]


def ledger_entries(store: Store, names: dict[str, str], subjects: dict[str, str]) -> list[dict]:
    """Ledger rows, newest first. A decision shows its lines as ticked or left out;
    a write shows the fields that were sent, before and after."""
    order = list(FIELD_LABELS)

    def by_label(keys):
        return sorted(keys, key=lambda k: order.index(k) if k in order else 99)

    entries = []
    for entry in reversed(store.ledger()):
        sent = json.loads(entry["sent"])
        before = json.loads(entry["before"]) if entry["before"] else None
        after = json.loads(entry["after"])
        carried = entry["kind"] == "carried"
        if carried:
            # Shown like the write it records; the details of the carrying sit beside it.
            entry = {**entry, "carried": {key: sent[key] for key in ("written_at", "recorded_then_as", "source", "original_hash")}}
            sent = sent["sent"]
            entry["sent"] = json.dumps(sent, sort_keys=True)
        if entry["kind"] == "decision":
            proposed, ticked = sent.get("proposed") or {}, set(sent.get("ticked") or [])
            approved = entry["method"] == "approve"
            rows = []
            for key in by_label(proposed):
                was, now_value = proposed[key]
                if not approved:
                    outcome = "rejected"
                elif sent.get("ticked") or sent.get("left_out"):
                    outcome = "ticked" if key in ticked else "left as it is"
                else:
                    outcome = "approved"
                rows.append({"label": FIELD_LABELS.get(key, key), "before": display(key, was, names),
                             "after": display(key, now_value, names), "outcome": outcome})
            entries.append({
                **entry, "name": subjects.get(entry["fingerprint"]) or plain(after.get("title", "")),
                "created": False, "rows": rows, "note": sent.get("note", ""),
                "new_account": {key: sent["new_account"][key] for key in by_label(sent["new_account"])} if sent.get("new_account") else None,
                "summary": ("Approved" if approved else "Rejected") + f" by {entry['reviewer'] or 'unknown'}",
            })
            continue
        what = "new account created" if before is None else "written: " + ", ".join(FIELD_LABELS.get(k, k) for k in by_label(sent))
        entries.append({
            **entry,
            "name": after.get("name") or names.get(entry["account_id"], entry["account_id"]),
            "created": before is None, "note": "", "new_account": None,
            "summary": ("Carried over · " + what) if carried else what[0].upper() + what[1:],
            "rows": [
                {
                    "label": FIELD_LABELS.get(key, key),
                    "before": "—" if before is None else display(key, before.get(key, ""), names),
                    "after": display(key, after.get(key, ""), names),
                    "outcome": "",
                }
                for key in by_label(sent)
            ],
        })
    return entries


def ledger_groups(entries: list[dict], types: dict[str, int] | None = None) -> list[dict]:
    """One item per decision, with the writes it caused, newest first.

    The ledger keeps a decision and each write as separate entries, because a decision can lead
    to no write (a rejection, a blocked proposal) or to two (a new account, then the pointer to it).
    A reviewer thinks of them as one event, so the page shows them together.

    `types` gives the kind of change behind each proposal. It is looked up for display and is not
    part of the record: the ledger itself is never edited.
    """
    groups, latest = [], {}
    for entry in reversed(entries):
        group = latest.get(entry["fingerprint"])
        if entry["kind"] in ("decision", "carried") or group is None:
            group = {"decision": entry if entry["kind"] == "decision" else None, "writes": [], "entries": []}
            latest[entry["fingerprint"]] = group if entry["kind"] != "carried" else None
            groups.append(group)
        if entry["kind"] in ("write", "carried"):
            group["writes"].append(entry)
        group["entries"].append(entry)
    for group in groups:
        first, decision, writes = group["entries"][0], group["decision"], len(group["writes"])
        written = "nothing written" if not writes else "1 write" if writes == 1 else f"{writes} writes"
        if first["kind"] == "carried":
            outcome, summary = "Carried over", first["summary"]
        elif decision is None:
            outcome, summary = "Written", f"{written} to the CRM"
        elif decision["method"] == "approve":
            outcome, summary = "Approved", f"Approved by {decision['reviewer'] or 'unknown'} · {written}"
        else:
            outcome, summary = "Rejected", f"Rejected by {decision['reviewer'] or 'unknown'}"
        ids = [entry["id"] for entry in group["entries"]]
        group.update({
            "id": first["id"], "ids": ids,
            "span": f"{ids[0]}–{ids[-1]}" if ids == list(range(ids[0], ids[-1] + 1)) and len(ids) > 1 else ", ".join(map(str, ids)),
            "name": first["name"], "at": first["at"], "fingerprint": first["fingerprint"],
            "reviewer": first["reviewer"], "outcome": outcome, "summary": summary,
            # One short line for the list; who decided is on the detail page.
            "brief": summary if decision is None else outcome + (f" · {written}" if decision["method"] == "approve" else ""),
            "type": RISK_LABELS.get((types or {}).get(first["fingerprint"])),
            "type_class": TYPE_CLASSES.get((types or {}).get(first["fingerprint"])),
            "accounts": " ".join(sorted({entry["account_id"] for entry in group["entries"] if entry["account_id"]})),
        })
    return groups[::-1]


def result_links(done: dict | None, entries: list[dict]) -> list[dict]:
    """The accounts a decision touched, named by their part in it, a new account first."""
    if not done:
        return []
    writes = [e for e in reversed(entries) if e["kind"] == "write" and e["fingerprint"] == done["fingerprint"]]
    touched = {"chow": "the old account", "duplicate": "the closed account"}.get(done["action"], "the account")
    links = [{"account_id": e["account_id"], "label": "the new account" if e["created"] else touched} for e in writes]
    if not links and done["account_id"]:
        links = [{"account_id": done["account_id"], "label": "the unchanged account"}]
    return sorted(links, key=lambda link: link["label"] != "the new account")


def match_items(run: dict | None) -> list[dict]:
    """Locations that needed nothing, shaped like proposals so one page layout shows both."""
    items = []
    for item in (run["locations"] if run else []):
        if item["classification"] != "confident match" or not item.get("evidence"):
            continue
        items.append({
            "fingerprint": item["account_id"], "action": "match", "status": "match", "risk": 0,
            "title": item["location"], "subject": item["location"], "summary": "Matches the website · nothing to change",
            "account_id": item["account_id"], "changes": {}, "new_account": None,
            "reasons": item["reasons"], "evidence": item["evidence"], "message": "", "decided_at": "",
        })
    return items


DECIDED = ("applied", "rejected", "blocked", "unconfirmed", "applying")


@app.get("/")
def review():
    store = Store()
    view = request.args.get("view", "review")
    names = account_names()
    pending = store.proposals(OPEN)
    decided = store.proposals(DECIDED)
    decided.sort(key=lambda p: p["decided_at"] or "", reverse=True)
    done = store.proposal(request.args.get("done", ""))
    for proposal in pending + decided + ([done] if done else []):
        proposal["subject"], proposal["summary"] = describe(proposal, names)
        proposal["title"], proposal["message"] = plain(proposal["title"]), plain(proposal["message"])
        proposal["reasons"] = [plain(reason) for reason in proposal["reasons"]]
    matches = match_items(store.last_good_run())
    entries = ledger_entries(store, names, {p["fingerprint"]: p["subject"] for p in pending + decided})
    groups = ledger_groups(entries, {p["fingerprint"]: p["risk"] for p in pending + decided})

    items = {"review": pending, "decided": decided, "noaction": matches}.get(view, [])
    wanted = request.args.get("p")
    selected = next((p for p in items if p["fingerprint"] == wanted), items[0] if items else None)
    position = items.index(selected) if selected else 0
    after_this = items[position + 1 : position + 2] or items[position - 1 : position] if len(items) > 1 else []

    return render_template(
        "review.html",
        view=view,
        pending=pending,
        decided=decided,
        matches=matches,
        items=items,
        selected=selected,
        next_fingerprint=after_this[0]["fingerprint"] if after_this else "",
        done=done,
        done_links=result_links(done, entries),
        groups=groups,
        group=next((g for g in groups if request.args.get("e") in map(str, g["ids"])), groups[0] if groups else None),
        ledger_check=store.verify_ledger(),
        last_run=store.last_run(),
    )


@app.post("/run")
def run_pipeline():
    try:
        summary = pipeline.run()
        flash(
            f"Run finished: {summary['locations']} locations read, {summary['new']} new proposals, "
            f"{summary['still_pending']} still waiting, {summary['already_decided']} already decided, "
            f"{summary['superseded']} withdrawn.", "ok",
        )
    except Exception as error:
        flash(f"Run stopped, nothing proposed: {error}", "stop")
    account_names(refresh=True)
    return redirect(url_for("review"))


@app.post("/proposals/<fingerprint>/approve")
def approve(fingerprint: str):
    if not reviewer():
        flash(NAME_FIRST, "stop")
        return redirect(url_for("review", p=fingerprint))
    store = Store()
    proposal = store.proposal(fingerprint)
    ticked = None
    if proposal and proposal["action"] == "update":
        ticked = [name for name in request.form.getlist("field") if name in proposal["changes"]]
        if not ticked:
            flash("Tick at least one change to approve, or reject the proposal.", "stop")
            return redirect(url_for("review", p=fingerprint))
    if not proposal or not store.claim(fingerprint):
        flash("That proposal was already decided.", "stop")
        return redirect(url_for("review"))
    who, note = reviewer(), request.form.get("note", "").strip()
    left_out = [name for name in proposal["changes"] if ticked is not None and name not in ticked]
    status, message = "failed", "The decision could not be recorded. Nothing was written."
    try:
        # The decision is logged before anything is sent, so the record exists even if the write fails.
        store.record_decision(proposal, who, "approve", ticked, left_out, note)
        status, message = "unconfirmed", "The review app stopped while this was being written. Check the account in the CRM."
        status, message = apply_proposal(
            proposal, Crm(), store, only=set(ticked) if ticked is not None else None, reviewer=who,
        )
        if status in ("applied", "unconfirmed") and left_out:
            # The ticked lines went to the CRM, so the unticked ones are a decision too.
            store.record_left_out(proposal, left_out, who)
            message += " Left as it is: " + ", ".join(FIELD_LABELS.get(name, name) for name in left_out) + "."
    finally:
        # Whatever happened, the proposal never stays in the "applying" state.
        store.decide(fingerprint, status, message)
    account_names(refresh=True)
    return redirect(url_for("review", p=request.form.get("next") or None, done=fingerprint))


@app.post("/proposals/<fingerprint>/reject")
def reject(fingerprint: str):
    if not reviewer():
        flash(NAME_FIRST, "stop")
        return redirect(url_for("review", p=fingerprint))
    store = Store()
    proposal = store.proposal(fingerprint)
    if not proposal or not store.claim(fingerprint):
        flash("That proposal was already decided.", "stop")
        return redirect(url_for("review"))
    who, note = reviewer(), request.form.get("note", "").strip()
    status, message = "failed", "The decision could not be recorded."
    try:
        store.record_decision(proposal, who, "reject", note=note)
        if proposal["action"] == "update":
            store.decline_lines(proposal, list(proposal["changes"]), who)
        status, message = "rejected", note or "Rejected by the reviewer."
    finally:
        store.decide(fingerprint, status, message)
    return redirect(url_for("review", p=request.form.get("next") or None, done=fingerprint))


@app.errorhandler(CrmError)
def crm_down(error):
    return f"The CRM could not be reached: {error}", 502


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=PORT, debug=False)
