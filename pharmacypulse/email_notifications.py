"""Newsletter / email-notification opt-in ⇄ EffyMobile CRM.

- Signup with the newsletter checkbox ticked ("Send me weekly pharmacy
  reviews and updates for my area."), or re-subscribing from the account
  page: create the person as a contact on EffyMobile (POST /api/contacts/)
  and add the contact to the segment in EFFYMOBILE_EMAIL_SEGMENT_ID. If the
  email is already a contact, that existing contact is used instead.
- Newsletter unsubscribe (account page or email link): find the contact(s)
  by email (GET /api/contacts/?search=) and remove them from that segment
  (DELETE /api/contacts/{id}/segments/{segment_id}). The contact is kept.
- Account deletion: find the contact(s) by email and delete them
  (DELETE /api/contacts/{id}).
- Becoming a pharmacist (claim approved, admin role change, team invite
  accepted): move their contact from the user segment to
  EFFYMOBILE_PHARMACIST_SEGMENT_ID (POST the new segment, then DELETE the
  old one; EffyMobile adds segments, it doesn't reassign them). Only
  contacts currently in the user segment are moved; people with no contact
  never opted in, and ones outside it unsubscribed. Pharmacists who
  (re)subscribe to the newsletter go straight to the pharmacist segment.

Auth reuses effymobile.py's login (EFFYMOBILE_EMAIL / EFFYMOBILE_PASSWORD →
cached JWT, re-login on 401).

Best-effort, like resend_audience.py: nothing here raises into the caller,
and requests never wait on EffyMobile. The HTTP calls run on a single
background worker thread per process, so an EffyMobile outage can't pile up
threads or DB connections, and queued work still finishes when a worker
shuts down gracefully (deploys, restarts). Failures are logged at ERROR so
they reach Sentry.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from django.conf import settings
from django.db import connections, transaction

from . import effymobile

log = logging.getLogger(__name__)

# One worker thread per process. ThreadPoolExecutor threads are joined at
# interpreter exit, so work already queued runs before the process exits.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="effymobile-contact-sync")

# Plain or URL-encoded (%40) email addresses.
_EMAIL_RE = re.compile(r"[\w.%+-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+")

# Every field of EffyMobile's create-contact schema (POST /api/contacts/).
# Fields we don't collect at signup are sent as null.
_CONTACT_FIELDS = (
    "first_name", "last_name", "phone_number", "email", "organization",
    "status", "custom_fields", "job_title", "preferred_channel", "city",
    "country", "timezone", "industry", "employee_count",
    "annual_revenue_tier", "website", "tax_id", "lifecycle_stage",
    "lead_source", "budget_confirmed", "is_decision_maker", "next_step",
    "next_step_due_at", "next_step_owner",
)

_API_ERRORS = (effymobile.EffyDisabledError, effymobile.EffyApiError)


def _redact(exc: Exception) -> str:
    """Error text for logs/Sentry. API errors often echo contacts (and URLs
    carry the searched email), so email addresses are masked."""
    return _EMAIL_RE.sub("<email>", str(exc))


def _configured() -> bool:
    try:
        effymobile.base_url()
        effymobile.credentials()
    except effymobile.EffyDisabledError as exc:
        log.warning("EffyMobile sync skipped (not configured): %s", exc)
        return False
    return True


_USER_SEGMENT = "EFFYMOBILE_EMAIL_SEGMENT_ID"
_PHARMACIST_SEGMENT = "EFFYMOBILE_PHARMACIST_SEGMENT_ID"


def _segment_setting(role: str = "user") -> str:
    """Name of the env setting holding the segment id for this role."""
    return _PHARMACIST_SEGMENT if role == "pharmacist" else _USER_SEGMENT


def _segment_id(role: str = "user") -> str:
    return (getattr(settings, _segment_setting(role), "") or "").strip()


def subscribe(email: str, first_name: str = "", last_name: str = "",
              role: str = "user") -> Optional[str]:
    """Create the contact (or reuse an existing one with this email) and add
    it to the segment for `role` (pharmacists get the pharmacist segment,
    everyone else the user segment).

    Returns the EffyMobile contact id, or None when the sync was skipped
    (EffyMobile or the segment id not configured) or no contact could be
    created or found. A failed segment add is logged and the contact id is
    still returned, because the contact exists."""
    email = (email or "").strip().lower()
    if not email or not _configured():
        return None
    segment_id = _segment_id(role)
    if not segment_id:
        # Creating the contact anyway would leave it outside the segment.
        log.error("EffyMobile sync skipped: %s is not set.", _segment_setting(role))
        return None

    # All schema fields go out; unknown ones (and a blank last name, e.g. a
    # mononym's) are null. first_name is the one required, non-nullable
    # field in EffyMobile's ContactCreate schema, so it's never null.
    payload = dict.fromkeys(_CONTACT_FIELDS)
    payload.update(
        email=email,
        first_name=(first_name or "").strip(),
        last_name=(last_name or "").strip() or None,
        preferred_channel="email",
    )

    try:
        contact_id = effymobile.create_contact(payload)
    except _API_ERRORS as exc:
        # Usually the email is already a contact (e.g. re-subscribing after
        # an unsubscribe, which keeps the contact): look it up and use it.
        existing = _find_one(email)
        if existing is None:
            log.error("EffyMobile create_contact failed: %s", _redact(exc))
            return None
        contact_id = effymobile.contact_id_of(existing)
        log.info("EffyMobile create_contact failed (%s); using existing contact %s.",
                 _redact(exc), contact_id)
        if _in_segment(existing, segment_id):
            return contact_id

    try:
        effymobile.add_contact_to_segment(contact_id, segment_id)
    except _API_ERRORS as exc:
        log.error(
            "EffyMobile add_contact_to_segment(%s, %s) failed: %s",
            contact_id, segment_id, _redact(exc),
        )
    return contact_id


def unsubscribe(email: str) -> bool:
    """Remove every EffyMobile contact with exactly this email from our
    segments, user and pharmacist (newsletter unsubscribe). The contacts
    themselves are kept. Returns True when none of them is left in either."""
    email = (email or "").strip().lower()
    if not email or not _configured():
        return False
    segment_ids = [s for s in (_segment_id("user"), _segment_id("pharmacist")) if s]
    if not segment_ids:
        log.error("EffyMobile unsubscribe skipped: %s is not set.", _USER_SEGMENT)
        return False
    try:
        for contact in effymobile.find_contacts(email):
            for segment_id in segment_ids:
                # Search results list each contact's segments; if that's ever
                # missing, try the removal anyway (404 = not in the segment).
                if "segments" not in contact or _in_segment(contact, segment_id):
                    effymobile.remove_contact_from_segment(
                        effymobile.contact_id_of(contact), segment_id)
    except _API_ERRORS as exc:
        log.error("EffyMobile remove from segment failed: %s", _redact(exc))
        return False
    return True


def attach_pharmacist(email: str) -> Optional[str]:
    """Move a new pharmacist's contact from the user segment to the
    pharmacist segment. EffyMobile's add-segment call adds rather than
    reassigns, so the user segment is removed explicitly afterwards.

    Only a contact in one of our segments is touched: no contact means they
    never opted in, and a contact outside both means they unsubscribed.
    Returns the contact id when it's in the pharmacist segment afterwards
    (moved now or already there), else None."""
    email = (email or "").strip().lower()
    if not email or not _configured():
        return None
    pharmacist_segment = _segment_id("pharmacist")
    if not pharmacist_segment:
        log.error("EffyMobile pharmacist sync skipped: %s is not set.", _PHARMACIST_SEGMENT)
        return None
    user_segment = _segment_id("user")
    try:
        for contact in effymobile.find_contacts(email):
            contact_id = effymobile.contact_id_of(contact)
            in_pharmacist = _in_segment(contact, pharmacist_segment)
            in_user = bool(user_segment) and _in_segment(contact, user_segment)
            if not (in_pharmacist or in_user):
                continue
            if not in_pharmacist:
                effymobile.add_contact_to_segment(contact_id, pharmacist_segment)
            if in_user:
                effymobile.remove_contact_from_segment(contact_id, user_segment)
            return contact_id
    except _API_ERRORS as exc:
        log.error("EffyMobile move to pharmacist segment failed: %s", _redact(exc))
        return None
    log.info("New pharmacist has no opted-in EffyMobile contact; not attached.")
    return None


def role_changed(email: str, old_role: str, new_role: str) -> None:
    """Call after a user's role changes. Becoming a pharmacist moves their
    EffyMobile contact to the pharmacist segment (in the background); other
    changes, including leaving the pharmacist role, change nothing."""
    if new_role == "pharmacist" and old_role != "pharmacist":
        attach_pharmacist_async(email)


def delete(email: str) -> bool:
    """Delete every EffyMobile contact with exactly this email (account
    deletion). Returns True when none is left."""
    email = (email or "").strip().lower()
    if not email or not _configured():
        return False
    try:
        for contact in effymobile.find_contacts(email):
            effymobile.delete_contact(effymobile.contact_id_of(contact))
    except _API_ERRORS as exc:
        log.error("EffyMobile contact delete failed: %s", _redact(exc))
        return False
    return True


def _find_one(email: str) -> Optional[dict]:
    try:
        matches = effymobile.find_contacts(email)
    except _API_ERRORS as exc:
        log.error("EffyMobile contact search failed: %s", _redact(exc))
        return None
    return matches[0] if matches else None


def _in_segment(contact: dict, segment_id: str) -> bool:
    return any(
        isinstance(s, dict) and str(s.get("id", "")).lower() == segment_id.lower()
        for s in contact.get("segments") or []
    )


def _run(label: str, fn, *args) -> None:
    try:
        fn(*args)
    except Exception:  # noqa: BLE001 — background work must never crash the worker
        log.exception("EffyMobile %s crashed", label)
    finally:
        # The token cache is DB-backed in production, so this thread may have
        # opened its own DB connection. Close it rather than hold it idle.
        connections.close_all()


def _queue_after_commit(label: str, fn, *args) -> None:
    """Queue fn(*args) on the background worker once the current DB
    transaction commits (immediately when not inside one). Never raises: a
    failure to queue is logged and the request still succeeds."""
    def _queue() -> None:
        try:
            _executor.submit(_run, label, fn, *args)
        except Exception:  # noqa: BLE001 — e.g. the interpreter is shutting down
            log.exception("Could not queue EffyMobile %s", label)

    transaction.on_commit(_queue)


def subscribe_async(email: str, first_name: str = "", last_name: str = "",
                    role: str = "user") -> None:
    """subscribe() in the background (see _queue_after_commit)."""
    _queue_after_commit("subscribe", subscribe, email, first_name, last_name, role)


def unsubscribe_async(email: str) -> None:
    """unsubscribe() in the background (see _queue_after_commit)."""
    _queue_after_commit("unsubscribe", unsubscribe, email)


def delete_async(email: str) -> None:
    """delete() in the background (see _queue_after_commit)."""
    _queue_after_commit("delete", delete, email)


def attach_pharmacist_async(email: str) -> None:
    """attach_pharmacist() in the background (see _queue_after_commit)."""
    _queue_after_commit("attach_pharmacist", attach_pharmacist, email)
