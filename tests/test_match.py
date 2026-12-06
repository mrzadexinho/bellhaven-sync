"""The matching rules, checked on small made-up data."""
from sync import config
from sync.match import build_plan
from sync.scrape import Location

OPERATOR = "001OPERATOR"
OTHER = "001OTHER"
TODAY = "2026-01-01"


def account(account_id, name, street, city="Lima", state="OH", zip_code="45801", parent=OPERATOR,
            revenue=0, ar=0, phone="(111) 111-1111", status="Active", care="Assisted Living", **extra):
    row = {
        "account_id": account_id, "name": name, "parent_id": parent,
        "parent_name": {OPERATOR: config.OPERATOR_PARENT_NAME, OTHER: "Other Group (Parent Account)", "": ""}[parent],
        "billing_street": street, "billing_city": city, "billing_state": state, "billing_zip": zip_code,
        "care_type": care, "status": status, "phone": phone,
        "lifetime_revenue": revenue, "outstanding_ar": ar,
        "chow_current_account": "", "duplicate_of_account": "", "note": "",
    }
    row.update(extra)
    return row


PARENTS = [
    account(OPERATOR, config.OPERATOR_PARENT_NAME, "", city="", state="", zip_code="", parent="", care=""),
    account(OTHER, "Other Group (Parent Account)", "", city="", state="", zip_code="", parent="", care=""),
]


def location(name="Bellhaven of Lima", street="3115 N Cole St", city="Lima", state="OH", zip_code="45801",
             care=("Assisted Living",), phone="(111) 111-1111"):
    return Location(url=f"https://site/{name}", name=name, street=street, city=city, state=state,
                    zip=zip_code, care_offerings=list(care), administrator="", phone=phone)


def plan_for(locations, accounts):
    return build_plan(locations, PARENTS + accounts, [], TODAY)


def test_same_address_different_spelling_is_a_confident_match():
    plan = plan_for([location(street="3115 North Cole Street")], [account("001A", "Bellhaven of Lima", "3115 N Cole St")])
    assert plan.proposals == []
    assert plan.locations[0].classification == "confident match"


def test_wrong_parent_without_open_ar_moves_directly():
    plan = plan_for([location()], [account("001A", "Bellhaven of Lima", "3115 N Cole St", parent=OTHER, revenue=47000, ar=0)])
    [proposal] = plan.proposals
    assert proposal.action == "update"
    assert proposal.changes["parent_id"] == [OTHER, OPERATOR]


def test_wrong_parent_with_revenue_and_open_ar_is_never_moved():
    plan = plan_for([location()], [account("001A", "Bellhaven of Lima", "3115 N Cole St", parent=OTHER, revenue=51250, ar=3800)])
    [proposal] = plan.proposals
    assert proposal.action == "chow"
    assert "parent_id" not in proposal.changes
    assert list(proposal.changes) == ["chow_current_account"]
    assert proposal.new_account["parent_id"] == OPERATOR
    assert proposal.new_account["name"] == "Bellhaven of Lima"


def test_same_name_in_another_state_is_a_different_facility():
    plan = plan_for(
        [location(name="Amberly Manor", street="4390 Darrow Rd", city="Hudson", zip_code="44236")],
        [account("001A", "Amberly Manor", "918 S Nevada Ave", city="Colorado Springs", state="CO", zip_code="80903", parent=OTHER)],
    )
    [proposal] = plan.proposals
    assert proposal.action == "create"
    assert proposal.evidence["related"][0]["account_id"] == "001A"


def test_two_accounts_at_one_address_keeps_one_and_closes_the_other():
    plan = plan_for([location()], [
        account("001A", "Bellhaven of Lima", "3115 N Cole St"),
        account("001B", "Other Group of Lima", "3115 North Cole Street", parent=OTHER),
    ])
    [proposal] = plan.proposals
    assert proposal.action == "duplicate"
    assert proposal.account_id == "001B"
    assert proposal.changes["duplicate_of_account"] == ["", "001A"]
    assert proposal.changes["status"] == ["Active", "Inactive"]


def test_mistyped_zip_still_matches_and_is_fixed():
    plan = plan_for([location(zip_code="45662")], [account("001A", "Bellhaven of Lima", "3115 N Cole St", zip_code="45626")])
    [proposal] = plan.proposals
    assert proposal.changes == {"billing_zip": ["45626", "45662"]}


def test_operator_account_missing_from_website_is_flagged_not_moved():
    plan = plan_for([], [account("001A", "Bellhaven of Coldwater", "90 N Michigan Ave")])
    [proposal] = plan.proposals
    assert proposal.action == "flag_gone"
    assert proposal.changes["status"] == ["Active", "Needs Review"]
    assert "parent_id" not in proposal.changes


def test_missing_from_website_with_new_owner_and_open_ar_gets_a_pointer_only():
    plan = plan_for([], [
        account("001A", "Bellhaven of Sandusky", "2715 Columbus Ave", revenue=130000, ar=5200),
        account("001B", "Millstone Care of Sandusky", "2715 Columbus Ave", parent=OTHER),
    ])
    [proposal] = plan.proposals
    assert proposal.action == "chow"
    assert proposal.changes == {"chow_current_account": ["", "001B"]}
    assert proposal.new_account is None


def test_same_facts_give_the_same_fingerprint_on_another_day():
    accounts = [account("001A", "Old Name", "3115 N Cole St")]
    first = build_plan([location()], PARENTS + accounts, [], "2026-01-01").proposals[0]
    second = build_plan([location()], PARENTS + accounts, [], "2026-01-02").proposals[0]
    assert first.fingerprint == second.fingerprint


def test_accounts_already_closed_out_are_not_proposed_again():
    plan = plan_for([location()], [
        account("001A", "Bellhaven of Lima", "3115 N Cole St"),
        account("001B", "Other Group of Lima", "3115 N Cole St", parent=OTHER, status="Inactive", duplicate_of_account="001A"),
        account("001C", "Bellhaven of Coldwater", "90 N Michigan Ave", status="Needs Review"),
    ])
    assert plan.proposals == []
