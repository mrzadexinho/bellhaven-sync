"""The review app: who may decide, and how the Ledger page groups its entries."""
from sync import config
from sync.app import app, ledger_groups

HERE = "http://127.0.0.1:5050"


def post(client, path, sender=HERE, **form):
    """A post as a browser sends it from one of the app's own pages, unless another sender is named."""
    return client.post(path, base_url=HERE, headers={"Origin": sender} if sender else {}, data=form)


def test_no_decision_is_taken_without_a_reviewer_name(monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_REVIEWER", "")
    client = app.test_client()
    for action in ("approve", "reject"):
        response = post(client, f"/proposals/anything/{action}")
        assert response.status_code == 302
        with client.session_transaction(base_url=HERE) as session:
            [(category, message)] = session.pop("_flashes")
        assert category == "stop" and "No decision is recorded without a name" in message


def entry(entry_id, kind, fingerprint, method, account_id="001A"):
    return {"id": entry_id, "kind": kind, "fingerprint": fingerprint, "method": method, "account_id": account_id,
            "name": f"Facility {fingerprint}", "at": f"t{entry_id}", "reviewer": "Reviewer Name"}


def test_a_decision_is_shown_with_its_writes_and_a_retry_starts_a_new_item():
    newest_first = [
        entry(6, "write", "aaa", "PATCH"),          # the retry wrote
        entry(5, "decision", "aaa", "approve"),     # approved again
        entry(4, "decision", "ccc", "reject"),      # a rejection writes nothing
        entry(3, "write", "bbb", "PATCH"),          # change of ownership: pointer
        entry(2, "write", "bbb", "POST", "001B"),   # change of ownership: new account
        entry(1, "decision", "bbb", "approve"),
        entry(0, "decision", "aaa", "approve"),     # first approval, write failed: nothing recorded
    ]
    groups = ledger_groups(newest_first)
    assert [(g["ids"], g["outcome"], len(g["writes"])) for g in groups] == [
        ([5, 6], "Approved", 1), ([4], "Rejected", 0), ([1, 2, 3], "Approved", 2), ([0], "Approved", 0),
    ]
    assert groups[2]["summary"] == "Approved by Reviewer Name · 2 writes"
    assert groups[3]["summary"] == "Approved by Reviewer Name · nothing written"
    assert groups[2]["span"] == "1–3" and groups[1]["span"] == "4"


def test_the_mcp_server_offers_read_tools_only():
    import asyncio

    from sync.mcp_server import server

    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == {"list_proposals", "get_proposal", "list_decisions", "ledger_status"}


def test_a_read_only_store_refuses_every_write(tmp_path):
    import sqlite3

    import pytest

    from sync.store import Store

    Store(tmp_path / "sync.db")
    reader = Store(tmp_path / "sync.db", read_only=True)
    assert reader.proposals(("pending",)) == []
    with pytest.raises(sqlite3.OperationalError):
        reader.decide("anything", "applied")
    with pytest.raises(sqlite3.OperationalError):
        reader.record_write("anything", "PATCH", "001A", {}, {}, {}, "someone")


def test_a_write_from_an_earlier_ledger_is_carried_over_and_marked(tmp_path):
    from sync.app import ledger_entries
    from sync.store import Store

    earlier = Store(tmp_path / "earlier.db")
    earlier.record_write("abc", "PATCH", "001A", {"billing_zip": "45662"}, {"billing_zip": "45626", "name": "Facility"},
                         {"billing_zip": "45662", "name": "Facility"}, "someone")
    [original] = earlier.ledger()

    store = Store(tmp_path / "sync.db")
    store.carry_over(original, "earlier.db", "Reviewer Name")
    assert store.verify_ledger()[0]

    [entry] = ledger_entries(store, {}, {})
    assert entry["summary"] == "Carried over · written: Zip"
    assert entry["carried"] == {"written_at": original["at"], "recorded_then_as": "someone",
                                "source": "earlier.db", "original_hash": original["hash"]}
    assert entry["rows"] == [{"label": "Zip", "before": "45626", "after": "45662", "outcome": ""}]
    [group] = ledger_groups([entry])
    assert group["outcome"] == "Carried over" and group["decision"] is None and len(group["writes"]) == 1


def test_result_links_name_the_new_and_the_old_account_new_first():
    from sync.app import result_links

    done = {"fingerprint": "abc", "action": "chow", "account_id": "001OLD"}
    newest_first = [
        {"kind": "write", "fingerprint": "abc", "account_id": "001OLD", "created": False},
        {"kind": "write", "fingerprint": "abc", "account_id": "001NEW", "created": True},
        {"kind": "decision", "fingerprint": "abc", "account_id": "001OLD", "created": False},
    ]
    assert result_links(done, newest_first) == [
        {"account_id": "001NEW", "label": "the new account"}, {"account_id": "001OLD", "label": "the old account"},
    ]
    rejected = {"fingerprint": "xyz", "action": "update", "account_id": "001A"}
    assert result_links(rejected, newest_first) == [{"account_id": "001A", "label": "the unchanged account"}]
    assert result_links(None, newest_first) == []


def test_a_second_click_on_reject_records_one_decision(tmp_path, monkeypatch):
    from sync.match import build_plan
    from sync.store import Store
    from tests.test_match import PARENTS, account, location

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "sync.db")
    monkeypatch.setattr(config, "DEFAULT_REVIEWER", "Reviewer Name")
    store = Store()
    store.save_plan(build_plan([location()], PARENTS + [account("001A", "Old Name", "3115 N Cole St")], [], "2026-01-01"))
    [proposal] = store.proposals(("pending",))
    client = app.test_client()
    for _ in range(2):
        assert post(client, f"/proposals/{proposal['fingerprint']}/reject", note="no").status_code == 302
    assert [entry["method"] for entry in Store().ledger()] == ["reject"]
    assert Store().proposal(proposal["fingerprint"])["status"] == "rejected"


def test_a_form_on_another_website_cannot_post_here(monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_REVIEWER", "Reviewer Name")
    client = app.test_client()
    for path in ("/proposals/anything/approve", "/proposals/anything/reject", "/run", "/reviewer"):
        assert post(client, path, sender="https://elsewhere.example").status_code == 403
        assert client.post(path, base_url=HERE, headers={"Referer": "https://elsewhere.example/page"}).status_code == 403
        assert post(client, path, sender=None).status_code == 403
    assert post(client, "/reviewer", name="Reviewer Name").status_code == 302


def test_the_app_answers_only_under_its_own_local_address():
    client = app.test_client()
    assert client.get("/crm/001ABC", base_url="http://attacker.example:5050").status_code == 403
    assert post(app.test_client(), "/reviewer", sender="http://attacker.example:5050", name="x").status_code == 403
    assert client.post("/reviewer", base_url="http://attacker.example:5050", headers={"Origin": "http://attacker.example:5050"}).status_code == 403


def test_pages_link_to_the_crm_without_showing_the_token(monkeypatch):
    monkeypatch.setattr(config, "SITE_BASE", "https://crm.example")
    monkeypatch.setattr(config, "CRM_TOKEN", "secret-token")
    client = app.test_client()
    response = client.get("/crm/001ABC", base_url=HERE)
    assert response.status_code == 302 and response.headers["Location"] == "https://crm.example/crm/secret-token/accounts/001ABC"
    assert client.get("/crm/..%2Fadmin", base_url=HERE).status_code == 404
    with app.test_request_context():
        from flask import url_for

        assert url_for("open_in_crm", account_id="001ABC") == "/crm/001ABC"
