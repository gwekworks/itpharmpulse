"""EffyMobile API client (login → JWT → fax send/detail/cancel, CRM contacts).

Contract (frontend recipe):
  - POST {base}/api/auth/login  → {"message": ..., "token": "<jwt>"}
  - POST {base}/api/fax/send    → {"status": "success",
                                    "fax": {"id": <app uuid>, "fax_id": <telnyx>,
                                            "status": "queued", ...}}
  - GET  {base}/api/fax/{id}    → live-syncs non-final rows from Telnyx
  - DELETE {base}/api/fax/{id}  → cancels in-flight (no-op once final)
  - POST {base}/api/contacts/   → creates a CRM contact (first_name,
                                  last_name, email, preferred_channel, ...)
  - POST {base}/api/contacts/{contact_id}/segments/{segment_id}
                                → adds an existing contact to a segment
  - DELETE {base}/api/contacts/{contact_id}/segments/{segment_id}
                                → removes a contact from a segment
  - GET  {base}/api/contacts/?search=<text>
                                → {"items": [<contact>, ...], "total", "skip",
                                   "limit"}; fuzzy (also partial emails/names).
                                  (There is no /api/contacts/search route: that
                                  path is read as PUT /api/contacts/{id}.)
  - DELETE {base}/api/contacts/{contact_id} → deletes a contact

Auth config (env; missing creds => EffyDisabledError, callers degrade to
a friendly "fax not sent" note instead of crashing):
  - EFFYMOBILE_BASE_URL (legacy EFFYMOBILE key accepted as fallback)
  - EFFYMOBILE_EMAIL / EFFYMOBILE_PASSWORD

The JWT is cached in the Django cache until shortly before its `exp`
claim; a 401 clears the cache and retries once with a fresh login.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.cache import cache

log = logging.getLogger(__name__)

_TOKEN_CACHE_KEY = "effy:jwt"
_TIMEOUT_S = 20


class EffyDisabledError(RuntimeError):
    """EffyMobile is not configured (missing base URL or credentials)."""


class EffyApiError(RuntimeError):
    """EffyMobile answered with an error / unreachable. `status` is the HTTP
    status code when EffyMobile answered, else None."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status


def base_url() -> str:
    base = (
        getattr(settings, "EFFYMOBILE_BASE_URL", "")
        or __import__("os").environ.get("EFFYMOBILE_BASE_URL", "")
        or __import__("os").environ.get("EFFYMOBILE", "")
    ).strip().rstrip("/")
    if not base:
        raise EffyDisabledError("EFFYMOBILE_BASE_URL is not set.")
    return base


def credentials() -> tuple[str, str]:
    import os
    email = (
        getattr(settings, "EFFYMOBILE_EMAIL", "")
        or os.environ.get("EFFYMOBILE_EMAIL", "")
        or os.environ.get("EFFYMOBILE_USERNAME", "")
    ).strip()
    password = (
        getattr(settings, "EFFYMOBILE_PASSWORD", "")
        or os.environ.get("EFFYMOBILE_PASSWORD", "")
    )
    if not (email and password):
        raise EffyDisabledError("EFFYMOBILE_EMAIL/PASSWORD are not set.")
    return email, password


def _jwt_exp(token: str) -> int:
    """Best-effort `exp` from the JWT payload (no signature verification —
    we only use it for cache TTL, the server is the authority)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0


def login(force: bool = False) -> str:
    """Return a cached-or-fresh JWT, logging in when needed."""
    if not force:
        cached = cache.get(_TOKEN_CACHE_KEY)
        if cached:
            return cached
    email, password = credentials()
    url = f"{base_url()}/api/auth/login"
    try:
        resp = requests.post(
            url, json={"email": email, "password": password},
            timeout=_TIMEOUT_S,
        )
    except requests.RequestException as exc:
        raise EffyApiError(f"EffyMobile login unreachable: {exc}") from exc
    if resp.status_code >= 400:
        raise EffyApiError(
            f"EffyMobile login failed ({resp.status_code}): "
            f"{resp.text[:200]}"
        )
    try:
        token = resp.json().get("token", "")
    except ValueError as exc:
        raise EffyApiError("EffyMobile login returned non-JSON.") from exc
    if not token:
        raise EffyApiError("EffyMobile login returned no token.")
    ttl = max(_jwt_exp(token) - int(time.time()) - 300, 60)
    cache.set(_TOKEN_CACHE_KEY, token, timeout=min(ttl, 86400))
    return token


def _request(method: str, path: str, *, json_body=None, params=None,
             _retried: bool = False) -> dict:
    token = login()
    url = f"{base_url()}{path}"
    try:
        resp = requests.request(
            method, url,
            headers={"Authorization": f"Bearer {token}"},
            json=json_body, params=params, timeout=_TIMEOUT_S,
        )
    except requests.RequestException as exc:
        raise EffyApiError(f"EffyMobile {path} unreachable: {exc}") from exc
    if resp.status_code == 401 and not _retried:
        cache.delete(_TOKEN_CACHE_KEY)
        return _request(method, path, json_body=json_body, params=params,
                        _retried=True)
    if resp.status_code >= 400:
        raise EffyApiError(
            f"EffyMobile {path} failed ({resp.status_code}): "
            f"{resp.text[:300]}",
            status=resp.status_code,
        )
    if not resp.content.strip():
        return {}  # 204 No Content / empty 2xx body is still a success
    try:
        data = resp.json()
    except ValueError as exc:
        raise EffyApiError(f"EffyMobile {path} returned non-JSON.") from exc
    return data if isinstance(data, dict) else {"data": data}


def normalize_us_fax(raw: str) -> str:
    """Free-text US number → E.164 (+1XXXXXXXXXX). Raises ValueError."""
    digits = "".join(c for c in (raw or "") if c.isdigit())
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) != 11 or not digits.startswith("1"):
        raise ValueError(f"Not a dialable US number: {raw!r}")
    return "+" + digits


def send_fax(to: str, media_url: str, **opts) -> dict:
    """Queue an outbound fax. Returns the `fax` object from the response."""
    payload = {"to": to, "media_url": media_url, "store_preview": True}
    for key in ("quality", "from_display_name", "t38_enabled",
                "monochrome", "store_media"):
        if key in opts and opts[key] is not None:
            payload[key] = opts[key]
    data = _request("POST", "/api/fax/send", json_body=payload)
    if data.get("status") != "success" or not isinstance(data.get("fax"), dict):
        raise EffyApiError(f"Unexpected send response: {str(data)[:300]}")
    return data["fax"]


def get_fax(fax_id: str) -> dict:
    """Live detail for one fax (server syncs non-final rows on read)."""
    data = _request("GET", f"/api/fax/{fax_id}")
    fax = data.get("fax", data)
    if not isinstance(fax, dict):
        raise EffyApiError(f"Unexpected detail response: {str(data)[:200]}")
    return fax


def cancel_fax(fax_id: str) -> dict:
    """Cancel an in-flight fax (no-op-safe once final)."""
    return _request("DELETE", f"/api/fax/{fax_id}")


def contact_id_of(obj) -> str | None:
    """A contact object's id ("id", or "contact_id") as a string, else None."""
    if isinstance(obj, dict):
        for key in ("id", "contact_id"):
            value = obj.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return None


def create_contact(payload: dict) -> str:
    """Create a CRM contact and return its id.

    The id is read from a top-level "id"/"contact_id", or from inside a
    "contact"/"data" wrapper (the fax endpoints nest their object the same
    way). Any other response shape raises EffyApiError with the body so the
    logs show what came back."""
    data = _request("POST", "/api/contacts/", json_body=payload)
    for obj in (data.get("contact"), data.get("data"), data):
        contact_id = contact_id_of(obj)
        if contact_id:
            return contact_id
    raise EffyApiError(f"Unexpected contact response: {str(data)[:300]}")


def find_contacts(email: str) -> list[dict]:
    """Contacts whose email matches exactly (case-insensitive).

    The search endpoint is fuzzy (it also matches partial emails and other
    fields), so its results are filtered to the exact address here."""
    email = (email or "").strip().lower()
    data = _request("GET", "/api/contacts/", params={"search": email})
    items = data.get("items")
    if not isinstance(items, list):
        raise EffyApiError(f"Unexpected search response: {str(data)[:300]}")
    return [
        c for c in items
        if contact_id_of(c) and str(c.get("email") or "").strip().lower() == email
    ]


def delete_contact(contact_id: str) -> None:
    """Delete a CRM contact. One that is already gone (404) counts as deleted."""
    try:
        _request("DELETE", f"/api/contacts/{quote(str(contact_id), safe='')}")
    except EffyApiError as exc:
        if exc.status != 404:
            raise


def _segment_path(contact_id: str, segment_id: str) -> str:
    return (f"/api/contacts/{quote(str(contact_id), safe='')}"
            f"/segments/{quote(str(segment_id), safe='')}")


def add_contact_to_segment(contact_id: str, segment_id: str) -> dict:
    """Add an existing CRM contact to a segment."""
    return _request("POST", _segment_path(contact_id, segment_id))


def remove_contact_from_segment(contact_id: str, segment_id: str) -> None:
    """Remove a contact from a segment. Not being in it (404) counts as removed."""
    try:
        _request("DELETE", _segment_path(contact_id, segment_id))
    except EffyApiError as exc:
        if exc.status != 404:
            raise


# EffyMobile → local status mapping.
STATUS_MAP = {
    "queued": "queued",
    "media.processed": "processing",
    "processing": "processing",
    "sending.started": "sending",
    "sending": "sending",
    "delivered": "delivered",
    "failed": "failed",
    "canceled": "canceled",
    "cancelled": "canceled",
}
