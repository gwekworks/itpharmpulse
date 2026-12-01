"""Operational endpoints + rate-limit helper."""
from __future__ import annotations

import hashlib

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from .geo import client_ip


def is_rate_limited(request, action: str, *, limit: int = 20, window_s: int = 3600) -> bool:
    """Return True if the (IP, action) bucket has exceeded `limit` calls in
    the window. Increments the counter on each call. Same backing-cache
    pattern as the login throttle.

    Defaults: 20 per hour per IP — well above human use, blocks basic spam bots.
    """
    ip_hash = hashlib.sha256(client_ip(request).encode()).hexdigest()[:16]
    key = f"rl:{action}:{ip_hash}"
    current = cache.get(key)
    if current is None:
        cache.set(key, 1, timeout=window_s)
        return False
    if current >= limit:
        return True
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=window_s)
    return False


@csrf_exempt
@require_GET
def healthcheck(request):
    """JSON ping that confirms DB connectivity. Heroku / uptime monitors poll
    this; failure → 503, lets Heroku auto-restart the dyno."""
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return JsonResponse({"status": "ok", "db": "ok"}, status=200)
    except Exception as e:  # noqa: BLE001
        return JsonResponse({"status": "error", "db": str(e)[:200]}, status=503)


@require_GET
def transfer_doc(request, transfer_id: int):
    """Serve a transfer authorization PDF. Login-free so the fax provider can
    fetch it — access is gated by the signed `?s=` token (90-day validity),
    same pattern as the public newsletter-unsubscribe link."""
    from django.http import FileResponse, HttpResponseForbidden
    from .models import PrescriptionTransfer
    from .transfer_doc import build_transfer_pdf, unsign_doc_token

    try:
        if unsign_doc_token(request.GET.get("s", "")) != transfer_id:
            raise ValueError("token mismatch")
    except Exception:
        return HttpResponseForbidden("Invalid or expired document link.")
    t = (PrescriptionTransfer.objects
         .select_related("from_pharmacy", "to_pharmacy")
         .filter(id=transfer_id).first())
    if not t:
        return HttpResponseForbidden("Not found.")
    import io
    pdf = build_transfer_pdf(t)
    resp = FileResponse(io.BytesIO(pdf), content_type="application/pdf")
    resp["Content-Disposition"] = (
        f'inline; filename="transfer-authorization-{t.id}.pdf"')
    return resp


@login_required
@require_GET
def pharmacy_qr_svg(request, pharmacy_id: int):
    """Download the "Leave us a review" QR poster (SVG) for a pharmacy the
    user manages. The dashboard converts it to PNG in the browser."""
    from django.http import Http404, HttpResponse
    from django.urls import reverse

    from .models import Pharmacy, PharmacyClaim
    from .qr_poster import build_review_poster_svg
    from .text_utils import pharmacy_slug

    pharmacy = Pharmacy.objects.filter(id=pharmacy_id).first()
    if not pharmacy:
        raise Http404

    has_approved_claim = PharmacyClaim.objects.filter(
        pharmacy=pharmacy,
        user=request.user,
        status="approved",
    ).exists()
    is_accepted_team_member = Pharmacy.objects.filter(
        id=pharmacy_id,
        org__team_members__user=request.user,
        org__team_members__accepted_at__isnull=False,
    ).exists()
    if not (has_approved_claim or is_accepted_team_member):
        raise Http404

    public_url = request.build_absolute_uri(reverse(
        "pharmacy_slug",
        kwargs={
            "pharmacy_id": pharmacy.id,
            "slug": pharmacy_slug(pharmacy.name),
        },
    ))
    svg = build_review_poster_svg(pharmacy.name, public_url)
    response = HttpResponse(svg, content_type="image/svg+xml")
    response["Content-Disposition"] = (
        f'attachment; filename="pharmacy-{pharmacy.id}-qr-code.svg"')
    return response
