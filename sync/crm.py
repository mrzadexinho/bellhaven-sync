"""The only place that talks to the CRM API."""
from __future__ import annotations

import requests

from . import config


class CrmError(Exception):
    """The CRM refused a request. The message carries its answer."""


class Crm:
    def __init__(self, base: str | None = None, token: str | None = None):
        self.base = base or config.CRM_BASE
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token or config.CRM_TOKEN}"

    def _call(self, method: str, path: str, **kwargs) -> dict:
        response = self.session.request(method, self.base + path, timeout=30, **kwargs)
        if not response.ok:
            raise CrmError(f"{method} {path} -> HTTP {response.status_code}: {response.text[:500]}")
        return response.json()

    def _list(self, path: str) -> list[dict]:
        rows, page = [], 1
        while True:
            body = self._call("GET", path, params={"page": page, "page_size": 50})
            rows += body["data"]
            if len(rows) >= body["total"] or not body["data"]:
                return rows
            page += 1

    def list_accounts(self) -> list[dict]:
        return self._list("/accounts")

    def list_contacts(self) -> list[dict]:
        return self._list("/contacts")

    def get_account(self, account_id: str) -> dict:
        body = self._call("GET", f"/accounts/{account_id}")
        return body.get("data", body)

    def update_account(self, account_id: str, fields: dict) -> dict:
        body = self._call("PATCH", f"/accounts/{account_id}", json=fields)
        return body.get("data", body)

    def create_account(self, fields: dict) -> dict:
        body = self._call("POST", "/accounts", json=fields)
        return body.get("data", body)
