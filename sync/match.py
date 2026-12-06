"""Link each website location to a CRM account and decide what to propose.

A facility is identified by its building. Names and owners change; the address
stays. So the match is made on the cleaned street plus zip (or city and state,
to survive a mistyped zip). Name, phone and contacts support a match as
evidence. A name alone only matches when the place is the same too.

Nothing here reads or writes anything. It takes lists and returns a plan.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

from . import config
from .normalize import distinctive_words, is_po_box, name_key, phone_key, place_key, street_key
from .scrape import Location
from .sop import must_preserve

CARE_TYPES = {
    "Assisted Living": "Assisted Living",
    "Memory Support": "Memory Care",
    "Short-Term Rehabilitation & Nursing": "Skilled Nursing",
    "Independent Living": "Independent Living",
}

# Review order. Lower number is shown first.
RISK_BILLING_RULE = 1
RISK_PARENT_CHANGE = 2
RISK_NEW_ACCOUNT = 3
RISK_DUPLICATE = 4
RISK_GONE_FROM_SITE = 5
RISK_FIELD_FIX = 6
RISK_SPELLING_ONLY = 7
RISK_DETAILS = 8          # phone or street only; ownership and name are already right

SNAPSHOT_FIELDS = (
    "account_id", "name", "parent_id", "parent_name", "billing_street", "billing_city",
    "billing_state", "billing_zip", "care_type", "status", "phone",
    "lifetime_revenue", "outstanding_ar",
)


@dataclass
class Proposal:
    action: str                    # update | create | chow | duplicate | flag_gone
    title: str
    risk: int
    account_id: str | None         # the existing account the write targets
    location_url: str | None
    changes: dict                  # field -> [value now, value proposed] on account_id
    new_account: dict | None       # fields of an account this proposal creates
    reasons: list[str]
    evidence: dict
    optional: dict = field(default_factory=dict)   # field -> why it is not applied unless the reviewer ticks it
    fingerprint: str = ""

    def __post_init__(self):
        self.fingerprint = fingerprint_of(self.action, self.account_id, self.location_url, self.changes, self.new_account)


def fingerprint_of(action: str, account_id: str | None, location_url: str | None, changes: dict, new_account: dict | None) -> str:
    """The identity of a proposal is what it would do, not when it was made.
    The same facts give the same fingerprint on every run."""
    facts = {
        "action": action,
        "account_id": account_id,
        "location_url": location_url,
        "changes": {k: v for k, v in sorted(changes.items()) if k != "note"},
        "new_account": {k: v for k, v in sorted((new_account or {}).items()) if k != "note"},
    }
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()[:16]


@dataclass
class LocationResult:
    location: str
    location_url: str
    classification: str            # confident match | match, needs a fix | no CRM account | ...
    account_id: str | None
    reasons: list[str]
    evidence: dict = field(default_factory=dict)


@dataclass
class Plan:
    proposals: list[Proposal] = field(default_factory=list)
    locations: list[LocationResult] = field(default_factory=list)


def snapshot(account: dict) -> dict:
    return {key: account.get(key) for key in SNAPSHOT_FIELDS}


def same_building(account: dict, street: str, city: str, state: str, zip_code: str) -> bool:
    """Same cleaned street, and either the same zip or the same city and state."""
    if street_key(account["billing_street"]) != street_key(street):
        return False
    same_zip = account["billing_zip"] == zip_code
    same_town = place_key(account["billing_city"]) == place_key(city) and account["billing_state"] == state
    return same_zip or same_town


def build_plan(locations: list[Location], accounts: list[dict], contacts: list[dict], today: str,
               declined: frozenset | set = frozenset()) -> Plan:
    """`declined` holds lines a reviewer chose to leave as they are: (account id, field, value now, value proposed),
    the two values as JSON text. Such a line is not proposed again while those facts are the same."""
    operators = [a for a in accounts if a["name"] == config.OPERATOR_PARENT_NAME]
    if len(operators) != 1:
        raise ValueError(f"Expected one account named {config.OPERATOR_PARENT_NAME!r}, found {len(operators)}")
    operator = operators[0]

    parent_ids = {a["parent_id"] for a in accounts if a["parent_id"]}
    contact_names: dict[str, set[str]] = {}
    people: dict[str, list[str]] = {}
    for contact in contacts:
        contact_names.setdefault(contact["account_id"], set()).add(place_key(contact["name"]))
        people.setdefault(contact["account_id"], []).append(contact["name"])

    def is_open_facility(account: dict) -> bool:
        """A facility account that an earlier decision has not already closed out."""
        if account["account_id"] in parent_ids or not account["billing_street"]:
            return False
        return not account["duplicate_of_account"] and not account["chow_current_account"]

    facilities = [a for a in accounts if is_open_facility(a)]

    def same_name_same_town(account: dict, loc: Location) -> bool:
        return (
            name_key(account["name"]) == name_key(loc.name)
            and account["billing_state"] == loc.state
            and place_key(account["billing_city"]) == place_key(loc.city)
        )

    def support(account: dict, loc: Location) -> list[str]:
        """Facts beyond the address that say this is the same facility."""
        found = []
        if phone_key(account["phone"]) and phone_key(account["phone"]) == phone_key(loc.phone):
            found.append(f"Phone matches the website: {loc.phone}")
        if loc.administrator and place_key(loc.administrator) in contact_names.get(account["account_id"], set()):
            found.append(f"Website administrator {loc.administrator} is a contact on this account")
        if account["name"] == loc.name:
            found.append("Name matches the website exactly")
        return found

    def rank(account: dict, loc: Location) -> tuple:
        """When several accounts sit at one address, the highest rank is kept."""
        return (
            account["parent_id"] == operator["account_id"],
            (account["lifetime_revenue"] or 0) > 0 or (account["outstanding_ar"] or 0) > 0,
            phone_key(account["phone"]) == phone_key(loc.phone),
            name_key(account["name"]) == name_key(loc.name),
            len(contact_names.get(account["account_id"], ())),
            account["billing_street"] == loc.street,
        )

    def close_out(old: dict, current: dict, location_url: str | None, why: str,
                  current_name: str | None = None, website: dict | None = None, sold: bool = False) -> Proposal:
        """An older account for a facility that already has a current account."""
        current_name = current_name or current["name"]
        evidence = {"website": website, "crm": snapshot(old), "related": [{"why": "Current account for this address", **snapshot(current)}]}
        if must_preserve(old):
            return Proposal(
                action="chow",
                title=f"Point {old['name']} to its current account {current_name}",
                risk=RISK_BILLING_RULE,
                account_id=old["account_id"],
                location_url=location_url,
                changes={"chow_current_account": [old["chow_current_account"], current["account_id"]]},
                new_account=None,
                reasons=[
                    why,
                    f"Billing rule applies: lifetime revenue ${old['lifetime_revenue']:,} and outstanding AR ${old['outstanding_ar']:,}.",
                    "The account is left as it is. Only the change-of-ownership pointer is set.",
                ],
                evidence=evidence,
            )
        changes = {"duplicate_of_account": [old["duplicate_of_account"], current["account_id"]]}
        if old["status"] != "Inactive":
            changes["status"] = [old["status"], "Inactive"]
        changes["note"] = [old["note"], add_note(old["note"], f"{'Now operated as' if sold else 'Duplicate of'} {current['account_id']} ({current_name}): same address. Found {today}.")]
        on_it = sorted(people.get(old["account_id"], []))
        stays = [f"{len(on_it)} contact{'s' if len(on_it) > 1 else ''} on this account will stay on it: {', '.join(on_it)}. Contacts are not moved."] if on_it else []
        return Proposal(
            action="duplicate",
            title=f"Mark {old['name']} as a duplicate of {current_name}",
            risk=RISK_DUPLICATE,
            account_id=old["account_id"],
            location_url=location_url,
            changes=changes,
            new_account=None,
            reasons=[why, "No revenue history with outstanding AR, so the billing rule does not block closing it."] + stays,
            evidence=evidence,
        )

    plan = Plan()
    matched_ids: set[str] = set()

    for loc in locations:
        website = asdict(loc)
        candidates = [a for a in facilities if same_building(a, loc.street, loc.city, loc.state, loc.zip)]
        matched_by = "address"
        if not candidates:
            candidates = [a for a in facilities if same_name_same_town(a, loc)]
            matched_by = "name and town"

        if not candidates:
            lookalikes = []
            for a in facilities:
                if name_key(a["name"]) == name_key(loc.name):
                    lookalikes.append({"why": "Same name, different address", **snapshot(a)})
                elif (place_key(a["billing_city"]) == place_key(loc.city) and a["billing_state"] == loc.state
                      and distinctive_words(a["name"]) & distinctive_words(loc.name)):
                    lookalikes.append({"why": "Similar name in the same town, different street", **snapshot(a)})
            reasons = [f"No CRM account at {loc.street}, {loc.city}, {loc.state} {loc.zip}."]
            if lookalikes:
                reasons.append("Similar accounts were checked and are a different building. They are listed below and left untouched.")
            plan.proposals.append(Proposal(
                action="create",
                title=f"Create {loc.name} under {operator['name']}",
                risk=RISK_NEW_ACCOUNT,
                account_id=None,
                location_url=loc.url,
                changes={},
                new_account=new_account_fields(loc, operator, note=f"Created from {loc.url}, as read on {today}. No existing account at this address."),
                reasons=reasons,
                evidence={"website": website, "crm": None, "related": lookalikes},
            ))
            plan.locations.append(LocationResult(loc.name, loc.url, "no CRM account", None, reasons, {"website": website, "crm": None, "related": lookalikes}))
            continue

        candidates.sort(key=lambda a: a["account_id"])
        candidates.sort(key=lambda a: rank(a, loc), reverse=True)
        keep, others = candidates[0], candidates[1:]
        matched_ids.update(a["account_id"] for a in candidates)

        reasons = []
        if matched_by == "address":
            reasons.append(f"Same building: {keep['billing_street']}, {keep['billing_city']} {keep['billing_zip']} is the website address after clean-up.")
        else:
            reasons.append(f"Same name in the same town. The CRM street is {keep['billing_street']!r}.")
        reasons += support(keep, loc)
        if others:
            reasons.append(f"{len(candidates)} accounts share this address. This one is kept: " + kept_because(keep, operator, loc))

        needs_parent = keep["parent_id"] != operator["account_id"]
        evidence = {"website": website, "crm": snapshot(keep), "related": [{"why": "Also at this address", **snapshot(a)} for a in others]}

        if needs_parent and must_preserve(keep):
            reasons += [
                f"The account is under {keep['parent_name'] or 'no parent'}; the website lists it under Bellhaven.",
                f"Billing rule applies: lifetime revenue ${keep['lifetime_revenue']:,} and outstanding AR ${keep['outstanding_ar']:,}.",
                "The existing account is left as it is. A new account is created under the correct parent, and the old one points to it.",
            ]
            plan.proposals.append(Proposal(
                action="chow",
                title=f"Change of ownership: new account for {loc.name}, old account kept for billing",
                risk=RISK_BILLING_RULE,
                account_id=keep["account_id"],
                location_url=loc.url,
                changes={"chow_current_account": [keep["chow_current_account"], None]},
                new_account=new_account_fields(loc, operator, note=f"Change of ownership, per the Bellhaven website as read on {today}. Prior account {keep['account_id']} is kept for billing."),
                reasons=reasons,
                evidence=evidence,
            ))
            plan.locations.append(LocationResult(loc.name, loc.url, "match, needs a fix", keep["account_id"], reasons, evidence))
            # Other accounts at this address are closed out on the run after the new account exists.
            continue

        changes: dict = {}
        optional: dict = {}
        why: dict[str, list[str]] = {}     # the reasons that belong to each proposed line

        if needs_parent:
            changes["parent_id"] = [keep["parent_id"], operator["account_id"]]
            why["parent_id"] = [
                f"The account is under {keep['parent_name'] or 'no parent'}; the website lists it under Bellhaven.",
                f"Billing rule checked: lifetime revenue ${keep['lifetime_revenue']:,}, outstanding AR ${keep['outstanding_ar']:,}. "
                "It does not block a direct move.",
            ]
        if keep["name"] != loc.name:
            changes["name"] = [keep["name"], loc.name]
            spelling = name_key(keep["name"]) == name_key(loc.name)
            why["name"] = ["The name differs from the website only in spelling." if spelling else "The CRM name is not the name on the website."]
        if matched_by == "address":
            for crm_field, site_value in (("billing_city", loc.city), ("billing_state", loc.state), ("billing_zip", loc.zip)):
                if place_key(keep[crm_field]) != place_key(site_value):
                    changes[crm_field] = [keep[crm_field], site_value]
                    why[crm_field] = [f"{crm_field} is {keep[crm_field]!r} in the CRM and {site_value!r} on the website; street, city and state agree."]
        expected_care = [CARE_TYPES[o] for o in loc.care_offerings if o in CARE_TYPES]
        if expected_care and keep["care_type"] not in expected_care:
            changes["care_type"] = [keep["care_type"], expected_care[0]]
            why["care_type"] = [f"Care type {keep['care_type']!r} does not fit the website offerings: {', '.join(loc.care_offerings)}."]
        if street_key(keep["billing_street"]) != street_key(loc.street):
            changes["billing_street"] = [keep["billing_street"], loc.street]
            why["billing_street"] = [f"The street is {keep['billing_street']!r} in the CRM and {loc.street!r} on the website."]
            if is_po_box(keep["billing_street"]):
                optional["billing_street"] = "The CRM holds a PO box, which is a billing address. Replace it only if you know the street address should be on file."
        if loc.phone and phone_key(keep["phone"]) != phone_key(loc.phone):
            changes["phone"] = [keep["phone"], loc.phone]
            why["phone"] = [f"The phone is {keep['phone'] or 'empty'} in the CRM and {loc.phone} on the website."]

        # A line a reviewer already chose to leave alone is not proposed again while its facts are the same.
        left_alone = [
            name for name, (was, proposed) in changes.items()
            if (keep["account_id"], name, json.dumps(was), json.dumps(proposed)) in declined
        ]
        changes = {name: pair for name, pair in changes.items() if name not in left_alone}
        optional = {name: reason for name, reason in optional.items() if name in changes}
        for name in changes:
            reasons += why[name]
        if left_alone:
            reasons.append(f"Left as it is by an earlier review decision: {', '.join(left_alone)}.")
        if must_preserve(keep):
            # Not a parent move, so the billing rule does not forbid an edit. It still calls for care.
            for name in changes:
                optional[name] = (
                    f"This account has revenue history and ${keep['outstanding_ar']:,} outstanding AR. "
                    "Billing may rely on its current details, so this is not applied unless you tick it."
                )

        if changes:
            if "parent_id" in changes:
                risk, verb = RISK_PARENT_CHANGE, "Move"
            elif set(changes) == {"name"} and name_key(keep["name"]) == name_key(loc.name):
                risk, verb = RISK_SPELLING_ONLY, "Align the name of"
            elif set(changes) <= {"phone", "billing_street"}:
                risk, verb = RISK_DETAILS, "Update"
            else:
                risk, verb = RISK_FIELD_FIX, "Fix"
            plan.proposals.append(Proposal(
                action="update",
                title=f"{verb} {keep['name']}: " + ", ".join(changes),
                risk=risk,
                account_id=keep["account_id"],
                location_url=loc.url,
                changes=changes,
                new_account=None,
                reasons=reasons,
                evidence=evidence,
                optional=optional,
            ))
        plan.locations.append(LocationResult(
            loc.name, loc.url, "match, needs a fix" if changes else "confident match", keep["account_id"], reasons, evidence,
        ))
        for other in others:
            plan.proposals.append(close_out(
                other, keep, loc.url,
                f"Same address as {keep['name']} ({keep['account_id']}), which is the account kept for {loc.name}.",
                current_name=loc.name, website=website,
            ))

    # Accounts under the operator that no website location matched.
    for account in facilities:
        if account["parent_id"] != operator["account_id"] or account["account_id"] in matched_ids:
            continue
        successors = [
            a for a in facilities
            if a["account_id"] != account["account_id"]
            and a["parent_id"] not in ("", operator["account_id"])
            and same_building(a, account["billing_street"], account["billing_city"], account["billing_state"], account["billing_zip"])
        ]
        if successors:
            successor = sorted(successors, key=lambda a: a["account_id"])[0]
            plan.proposals.append(close_out(
                account, successor, None,
                f"Not on the Bellhaven website. {successor['name']} under {successor['parent_name']} is at the same address, so the facility has a new owner.",
                sold=True,
            ))
        elif account["status"] != "Needs Review":
            plan.proposals.append(Proposal(
                action="flag_gone",
                title=f"Flag {account['name']}: under Bellhaven but not on the website",
                risk=RISK_GONE_FROM_SITE,
                account_id=account["account_id"],
                location_url=None,
                changes={
                    "status": [account["status"], "Needs Review"],
                    "note": [account["note"], add_note(account["note"], f"Not listed on the Bellhaven website as of {today}. New owner unknown; parent left unchanged.")],
                },
                new_account=None,
                reasons=[
                    "Under the Bellhaven parent, and no website location matches its address or name.",
                    "No other account exists at this address, so the new owner is not known. The parent is left unchanged.",
                ],
                evidence={"website": None, "crm": snapshot(account), "related": []},
            ))

    plan.proposals.sort(key=lambda p: (p.risk, p.title))
    return plan


def add_note(existing: str, text: str) -> str:
    """A note is added to what is there, never written over it."""
    return f"{existing} | {text}" if existing else text


def new_account_fields(loc: Location, operator: dict, note: str) -> dict:
    care = [CARE_TYPES[o] for o in loc.care_offerings if o in CARE_TYPES]
    return {
        "name": loc.name,
        "parent_id": operator["account_id"],
        "billing_street": loc.street,
        "billing_city": loc.city,
        "billing_state": loc.state,
        "billing_zip": loc.zip,
        "care_type": care[0] if care else "",
        "status": "Active",
        "phone": loc.phone,
        "note": note,
    }


def kept_because(keep: dict, operator: dict, loc: Location) -> str:
    if keep["parent_id"] == operator["account_id"]:
        return "it is already under Bellhaven."
    if (keep["lifetime_revenue"] or 0) > 0 or (keep["outstanding_ar"] or 0) > 0:
        return "it carries the billing history."
    if phone_key(keep["phone"]) == phone_key(loc.phone):
        return "its phone matches the website."
    return ("ownership, billing history and phone do not separate them, so name, contacts and exact street are compared; "
            "a full tie goes to the lowest account id, so the choice is the same on every run.")


if __name__ == "__main__":
    from datetime import date

    from .crm import Crm
    from .scrape import scrape

    crm = Crm()
    result = build_plan(scrape(), crm.list_accounts(), crm.list_contacts(), date.today().isoformat())
    for item in result.locations:
        print(f"{item.classification:<20} {item.location}")
    print(f"\n{len(result.proposals)} proposals")
    for p in result.proposals:
        print(f"\n[{p.risk}] {p.action:<10} {p.title}   #{p.fingerprint}")
        for fld, (old, new) in p.changes.items():
            print(f"      {fld}: {old!r} -> {new!r}")
        for reason in p.reasons:
            print(f"      - {reason}")
