"""The billing rule for changes of ownership (CHOW).

An account with revenue history AND outstanding AR must not change parent.
Billing needs it preserved. The facility gets a new account under the correct
parent, and the old account points to it through chow_current_account.

This one function is used twice: when a change is proposed, and again on the
live account right before anything is written.
"""


def must_preserve(account: dict) -> bool:
    return (account.get("lifetime_revenue") or 0) > 0 and (account.get("outstanding_ar") or 0) > 0
