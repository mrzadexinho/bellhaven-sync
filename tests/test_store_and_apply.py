"""Safe re-runs, the write-time checks and the ledger, on made-up data and a fake CRM."""
import copy

from sync.apply import apply_proposal
from sync.match import build_plan
from sync.store import Store
from tests.test_match import OPERATOR, OTHER, PARENTS, account, location


class FakeCrm:
    def __init__(self, accounts):
        self.accounts = {a["account_id"]: copy.deepcopy(a) for a in accounts}
        self.next_id = 1

    def list_accounts(self):
        return [copy.deepcopy(a) for a in self.accounts.values()]

    def get_account(self, account_id):
        return copy.deepcopy(self.accounts[account_id])

    def update_account(self, account_id, fields):
        self.accounts[account_id].update(fields)
        return self.get_account(account_id)

    def create_account(self, fields):
        new_id = f"001NEW{self.next_id}"
        self.next_id += 1
        self.accounts[new_id] = account(new_id, fields["name"], fields["billing_street"], parent=fields["parent_id"])
        self.accounts[new_id].update(fields)
        return self.get_account(new_id)


def setup(accounts, locations=None):
    crm = FakeCrm(PARENTS + accounts)
    store = Store(":memory:")
    locations = [location()] if locations is None else locations
    plan = build_plan(locations, crm.list_accounts(), [], "2026-01-01")
    store.save_plan(plan)
    return crm, store, locations


def rerun(crm, store, locations):
    return store.save_plan(build_plan(locations, crm.list_accounts(), [], "2026-01-02", declined=store.declined_lines()))


def test_second_run_proposes_nothing_new():
    crm, store, locations = setup([account("001A", "Old Name", "3115 N Cole St")])
    counts = rerun(crm, store, locations)
    assert counts["new"] == 0 and counts["still_pending"] == 1
    assert len(store.proposals(("pending",))) == 1


def test_rejected_proposal_is_not_proposed_again():
    crm, store, locations = setup([account("001A", "Old Name", "3115 N Cole St")])
    [proposal] = store.proposals(("pending",))
    store.decide(proposal["fingerprint"], "rejected")
    counts = rerun(crm, store, locations)
    assert counts["new"] == 0 and counts["already_decided"] == 1
    assert store.proposals(("pending",)) == []


def test_approved_change_lands_and_the_next_run_is_quiet():
    crm, store, locations = setup([account("001A", "Old Name", "3115 N Cole St", parent=OTHER)])
    [proposal] = store.proposals(("pending",))
    status, _ = apply_proposal(proposal, crm, store)
    store.decide(proposal["fingerprint"], status)
    assert status == "applied"
    assert crm.accounts["001A"]["parent_id"] == OPERATOR
    assert crm.accounts["001A"]["name"] == "Bellhaven of Lima"
    counts = rerun(crm, store, locations)
    assert counts == {"new": 0, "already_decided": 0, "still_pending": 0, "superseded": 0}


def test_pending_proposal_is_withdrawn_when_the_facts_change():
    crm, store, locations = setup([account("001A", "Old Name", "3115 N Cole St")])
    crm.accounts["001A"]["name"] = "Bellhaven of Lima"
    counts = rerun(crm, store, locations)
    assert counts["superseded"] == 1
    assert store.proposals(("pending",)) == []


def test_move_is_blocked_when_ar_appears_after_the_proposal():
    crm, store, _ = setup([account("001A", "Bellhaven of Lima", "3115 N Cole St", parent=OTHER, revenue=47000, ar=0)])
    [proposal] = store.proposals(("pending",))
    crm.accounts["001A"]["outstanding_ar"] = 900
    status, message = apply_proposal(proposal, crm, store)
    assert status == "blocked" and "Billing rule" in message
    assert crm.accounts["001A"]["parent_id"] == OTHER
    assert store.ledger() == []


def test_write_is_blocked_when_the_field_changed_since_the_proposal():
    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    [proposal] = store.proposals(("pending",))
    crm.accounts["001A"]["name"] = "Edited By Someone Else"
    status, _ = apply_proposal(proposal, crm, store)
    assert status == "blocked"
    assert crm.accounts["001A"]["name"] == "Edited By Someone Else"


def test_change_of_ownership_creates_a_new_account_and_leaves_the_old_one_alone():
    old = account("001A", "Bellhaven of Lima", "3115 N Cole St", parent=OTHER, revenue=51250, ar=3800)
    crm, store, locations = setup([old])
    [proposal] = store.proposals(("pending",))
    status, _ = apply_proposal(proposal, crm, store)
    store.decide(proposal["fingerprint"], status)
    assert status == "applied"
    new_id = crm.accounts["001A"]["chow_current_account"]
    assert crm.accounts[new_id]["parent_id"] == OPERATOR
    unchanged = {k: v for k, v in crm.accounts["001A"].items() if k != "chow_current_account"}
    assert unchanged == {k: v for k, v in old.items() if k != "chow_current_account"}
    assert [entry["method"] for entry in store.ledger()] == ["POST", "PATCH"]
    assert rerun(crm, store, locations)["new"] == 0


def test_create_is_blocked_if_the_account_appeared_in_the_meantime():
    crm, store, _ = setup([])
    [proposal] = store.proposals(("pending",))
    crm.accounts["001X"] = account("001X", "Bellhaven of Lima", "3115 North Cole Street")
    status, _ = apply_proposal(proposal, crm, store)
    assert status == "blocked"
    assert len(crm.accounts) == len(PARENTS) + 1


def test_ledger_shows_when_an_old_entry_was_edited():
    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    [proposal] = store.proposals(("pending",))
    apply_proposal(proposal, crm, store)
    assert store.verify_ledger()[0] is True
    store.db.execute("UPDATE ledger SET after = '{}' WHERE id = 1")
    assert store.verify_ledger()[0] is False


def test_a_proposal_can_be_claimed_for_writing_only_once():
    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    [proposal] = store.proposals(("pending",))
    assert store.claim(proposal["fingerprint"]) is True
    assert store.claim(proposal["fingerprint"]) is False


def test_write_that_changes_other_fields_is_reported_and_never_retried():
    class OverwritingCrm(FakeCrm):
        def update_account(self, account_id, fields):
            self.accounts[account_id]["care_type"] = ""
            return super().update_account(account_id, fields)

    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    crm.__class__ = OverwritingCrm
    [proposal] = store.proposals(("pending",))
    status, message = apply_proposal(proposal, crm, store)
    assert status == "unconfirmed" and "care_type" in message
    assert len(store.ledger()) == 1


def test_an_unexpected_error_does_not_crash_the_review():
    class BrokenCrm(FakeCrm):
        def update_account(self, account_id, fields):
            raise TimeoutError("no answer")

    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    crm.__class__ = BrokenCrm
    [proposal] = store.proposals(("pending",))
    status, message = apply_proposal(proposal, crm, store)
    assert status == "failed" and "may have happened" in message


def test_blocked_proposal_returns_to_review_when_the_facts_support_it_again():
    crm, store, locations = setup([account("001A", "Bellhaven of Lima", "3115 N Cole St", parent=OTHER, revenue=47000, ar=0)])
    [proposal] = store.proposals(("pending",))
    crm.accounts["001A"]["outstanding_ar"] = 900
    status, message = apply_proposal(proposal, crm, store)
    store.decide(proposal["fingerprint"], status, message)
    crm.accounts["001A"]["outstanding_ar"] = 0
    rerun(crm, store, locations)
    assert [p["fingerprint"] for p in store.proposals(("pending",))] == [proposal["fingerprint"]]


def test_an_existing_note_is_kept():
    plan = build_plan([], PARENTS + [account("001A", "Bellhaven of Coldwater", "90 N Michigan Ave", note="Call before visiting")], [], "2026-01-01")
    assert plan.proposals[0].changes["note"][1].startswith("Call before visiting | ")


def test_a_different_phone_is_proposed_even_when_everything_else_is_right():
    crm, store, _ = setup([account("001A", "Bellhaven of Lima", "3115 N Cole St", phone="(222) 222-2222")])
    [proposal] = store.proposals(("pending",))
    assert proposal["changes"] == {"phone": ["(222) 222-2222", "(111) 111-1111"]}
    assert proposal["optional"] == {}


def test_applying_a_phone_keeps_the_old_number_in_the_note():
    crm, store, _ = setup([account("001A", "Bellhaven of Lima", "3115 N Cole St", phone="(222) 222-2222", note="Call before visiting")])
    [proposal] = store.proposals(("pending",))
    status, _ = apply_proposal(proposal, crm, store, only={"phone"})
    assert status == "applied"
    assert crm.accounts["001A"]["phone"] == "(111) 111-1111"
    assert crm.accounts["001A"]["note"].startswith("Call before visiting | Previous phone (222) 222-2222")


def test_only_ticked_lines_are_written_and_the_rest_is_not_asked_again():
    crm, store, locations = setup([account("001A", "Old Name", "3115 N Cole St", parent=OTHER, phone="(222) 222-2222")])
    [proposal] = store.proposals(("pending",))
    assert set(proposal["changes"]) == {"parent_id", "name", "phone"}
    status, message = apply_proposal(proposal, crm, store, only={"parent_id", "name"})
    store.record_left_out(proposal, ["phone"])
    store.decide(proposal["fingerprint"], status, message)
    assert status == "applied"
    assert crm.accounts["001A"]["parent_id"] == OPERATOR
    assert crm.accounts["001A"]["phone"] == "(222) 222-2222"
    counts = rerun(crm, store, locations)
    assert counts["new"] == 0
    assert store.proposals(("pending",)) == []


def test_nothing_ticked_writes_nothing():
    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    [proposal] = store.proposals(("pending",))
    status, _ = apply_proposal(proposal, crm, store, only=set())
    assert status == "blocked"
    assert crm.accounts["001A"]["name"] == "Old Name"
    assert store.ledger() == []


def test_po_box_street_is_shown_but_not_applied_by_default():
    crm, store, _ = setup([account("001A", "Bellhaven of Lima", "PO Box 517")])
    [proposal] = store.proposals(("pending",))
    assert proposal["changes"] == {"billing_street": ["PO Box 517", "3115 N Cole St"]}
    assert "billing_street" in proposal["optional"]


def test_edits_to_an_account_with_open_ar_are_not_applied_by_default():
    crm, store, _ = setup([account("001A", "Bellhaven of Lima", "3115 N Cole St", revenue=66000, ar=9500, phone="(222) 222-2222")])
    [proposal] = store.proposals(("pending",))
    assert proposal["action"] == "update"
    assert set(proposal["optional"]) == {"phone"}


def test_a_declined_line_stays_declined_when_another_field_changes_later():
    street_only = [account("001A", "Bellhaven of Lima", "PO Box 517")]
    crm, store, locations = setup(street_only)
    [proposal] = store.proposals(("pending",))
    store.decline_lines(proposal, ["billing_street"])
    store.decide(proposal["fingerprint"], "rejected")
    crm.accounts["001A"]["phone"] = "(222) 222-2222"
    rerun(crm, store, locations)
    [later] = store.proposals(("pending",))
    assert set(later["changes"]) == {"phone"}


def test_a_declined_line_is_proposed_again_when_the_website_value_changes():
    crm, store, _ = setup([account("001A", "Bellhaven of Lima", "3115 N Cole St", phone="(222) 222-2222")])
    [proposal] = store.proposals(("pending",))
    store.decline_lines(proposal, ["phone"])
    store.decide(proposal["fingerprint"], "rejected")
    rerun(crm, store, [location(phone="(333) 333-3333")])
    [later] = store.proposals(("pending",))
    assert later["changes"] == {"phone": ["(222) 222-2222", "(333) 333-3333"]}


def test_left_out_line_is_remembered_even_if_an_older_proposal_had_the_same_lines():
    crm, store, locations = setup([account("001A", "Bellhaven of Lima", "PO Box 517")])
    crm.accounts["001A"]["phone"] = "(222) 222-2222"
    rerun(crm, store, locations)                       # the street-only proposal is withdrawn
    [both] = store.proposals(("pending",))
    assert set(both["changes"]) == {"billing_street", "phone"}
    status, message = apply_proposal(both, crm, store, only={"phone"})
    store.record_left_out(both, ["billing_street"])
    store.decide(both["fingerprint"], status, message)
    rerun(crm, store, locations)
    assert store.proposals(("pending",)) == []


def test_a_missing_website_phone_never_erases_the_crm_phone():
    crm, store, _ = setup([account("001A", "Bellhaven of Lima", "3115 N Cole St")], locations=[location(phone="")])
    assert store.proposals(("pending",)) == []


def test_declining_the_parent_move_leaves_a_plain_field_fix_with_its_own_reasons():
    crm, store, locations = setup([account("001A", "Old Name", "3115 N Cole St", parent=OTHER)])
    [proposal] = store.proposals(("pending",))
    assert proposal["risk"] == 2 and proposal["title"].startswith("Move")
    apply_proposal(proposal, crm, store, only=set())            # nothing written
    store.decline_lines(proposal, ["parent_id"])
    rerun(crm, store, locations)
    [later] = store.proposals(("pending",))
    assert set(later["changes"]) == {"name"}
    assert later["risk"] == 6 and later["title"].startswith("Fix")
    assert not any("is under" in reason for reason in later["reasons"])


def test_a_decision_is_logged_with_who_decided_and_which_lines_they_chose():
    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St", parent=OTHER, phone="(222) 222-2222")])
    [proposal] = store.proposals(("pending",))
    store.record_decision(proposal, "Dana Reviewer", "approve", ticked=["parent_id", "name"], left_out=["phone"], note="Phone is a direct line")
    status, _ = apply_proposal(proposal, crm, store, only={"parent_id", "name"}, reviewer="Dana Reviewer")
    assert status == "applied"
    decision, write = store.ledger()
    assert (decision["kind"], decision["reviewer"], decision["method"]) == ("decision", "Dana Reviewer", "approve")
    assert '"left_out": ["phone"]' in decision["sent"] and "Phone is a direct line" in decision["sent"]
    assert (write["kind"], write["reviewer"]) == ("write", "Dana Reviewer")
    saved = store.proposal(proposal["fingerprint"])
    assert saved["reviewer"] == "Dana Reviewer" and saved["decision"]["ticked"] == ["parent_id", "name"]
    assert store.verify_ledger()[0] is True


def test_changing_the_reviewer_name_afterwards_breaks_the_chain():
    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    [proposal] = store.proposals(("pending",))
    store.record_decision(proposal, "Dana Reviewer", "reject", note="Not now")
    assert store.verify_ledger()[0] is True
    store.db.execute("UPDATE ledger SET reviewer = 'Someone Else' WHERE id = 1")
    assert store.verify_ledger()[0] is False


def test_a_write_is_recorded_even_when_the_account_cannot_be_read_back():
    from sync.crm import CrmError

    class GoesQuietAfterWriting(FakeCrm):
        wrote = False

        def update_account(self, account_id, fields):
            written = super().update_account(account_id, fields)
            self.wrote = True
            return written

        def get_account(self, account_id):
            if self.wrote:
                raise CrmError("the CRM did not answer")
            return super().get_account(account_id)

    crm, store, _ = setup([account("001A", "Old Name", "3115 N Cole St")])
    crm.__class__ = GoesQuietAfterWriting
    [proposal] = store.proposals(("pending",))
    status, message = apply_proposal(proposal, crm, store, reviewer="Reviewer Name")
    assert status == "unconfirmed" and "could not be read back" in message
    [entry] = store.ledger()
    assert entry["kind"] == "write" and entry["account_id"] == "001A" and "read_back_failed" in entry["after"]
