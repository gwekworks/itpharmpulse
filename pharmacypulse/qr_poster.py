"""Printable "Leave us a review" poster built around a pharmacy's QR code.

The pharmacist dashboard downloads this from /pharmacy-qr/<id>.svg (the
browser converts it to PNG). Layout, top to bottom: the pharmacy's name,
"Love Our Service?", a "Leave Us a Review!" pill, the QR code (PharmacyPulse
logo in the middle) with rays either side, a "Scan to Leave a Review" pill,
and a thank-you line.

Fonts: the PNG is drawn from this SVG inside the browser, where web fonts
can't load, so text uses a system font stack. Fixed phrases are pinned to a
set width (textLength) so the layout holds whatever font renders them; the
pharmacy name is sized from an estimate of its width instead.
"""
from __future__ import annotations

import base64
from xml.sax.saxutils import escape

from django.conf import settings
from reportlab.graphics.barcode.qr import QrCodeWidget

WIDTH, HEIGHT = 1200, 1260
CENTER = WIDTH // 2
NAVY = "#0E2A5E"
YELLOW = "#FBBF24"
FONT = "'Plus Jakarta Sans','Segoe UI','Helvetica Neue',Arial,sans-serif"

_QR_BOX = 1024           # the QR artwork is drawn in a 1024 box ...
_QR_X, _QR_Y, _QR_SIZE = 360, 477, 480   # ... and scaled into this spot
_SIDE_MARGIN = 70        # inner margin used by the rules and pills


def build_review_poster_svg(pharmacy_name: str, url: str) -> str:
    """The full poster as an SVG document; the QR code links to `url`."""
    name = (pharmacy_name or "").strip() or "Our Pharmacy"
    scale = _QR_SIZE / _QR_BOX
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'role="img" font-family="{FONT}">'
        f'<title>Review QR code for {escape(name)}</title>'
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="white"/>'
        f'<rect x="14" y="14" width="{WIDTH - 28}" height="{HEIGHT - 28}" rx="60" '
        f'fill="white" stroke="{NAVY}" stroke-width="6"/>'
        # Pharmacy name between two rules.
        + _ruled_text(name, y=112, size=52, min_size=30, weight=600)
        # Headline + "Leave Us a Review!" pill.
        + f'<text x="{CENTER}" y="258" text-anchor="middle" font-size="116" '
          f'font-weight="800" fill="{NAVY}" textLength="1010" '
          f'lengthAdjust="spacingAndGlyphs">Love Our Service?</text>'
        + f'<rect x="{_SIDE_MARGIN}" y="292" width="{WIDTH - 2 * _SIDE_MARGIN}" '
          f'height="136" rx="68" fill="{NAVY}"/>'
        + f'<text x="{CENTER}" y="393" text-anchor="middle" font-size="96" '
          f'font-weight="800" textLength="900" lengthAdjust="spacingAndGlyphs">'
          f'<tspan fill="white">Leave Us a </tspan>'
          f'<tspan fill="{YELLOW}">Review!</tspan></text>'
        # QR code in a rounded frame, with rays either side.
        + f'<rect x="345" y="462" width="510" height="510" rx="40" fill="white" '
          f'stroke="{NAVY}" stroke-width="8"/>'
        + f'<g transform="translate({_QR_X} {_QR_Y}) scale({scale:.6f})">'
          f'{_qr_artwork(url)}</g>'
        + _rays()
        # "Scan to Leave a Review" pill with a phone icon.
        + _scan_pill()
        # Thank-you line between two rules.
        + _ruled_text("Thank you for your support!", y=1218, size=44, min_size=44,
                      weight=500, italic=True)
        + '</svg>'
    )


def _qr_artwork(url: str) -> str:
    """QR code (error correction H) with the PharmacyPulse logo in the middle,
    as SVG elements in a 1024x1024 box with a 4-module quiet zone."""
    qr = QrCodeWidget(url, barLevel="H")
    qr.qr.make()
    module_count = qr.qr.getModuleCount()
    quiet_zone = 4
    module_size = _QR_BOX // (module_count + quiet_zone * 2)
    code_size = module_size * (module_count + quiet_zone * 2)
    offset = (_QR_BOX - code_size) // 2
    modules = []
    for row, values in enumerate(qr.qr.modules):
        for column, is_dark in enumerate(values):
            if is_dark:
                left = offset + (column + quiet_zone) * module_size
                top = offset + (row + quiet_zone) * module_size
                modules.append(f"M{left},{top}h{module_size}v{module_size}h-{module_size}z")

    logo_path = settings.BASE_DIR / "pharmacypulse" / "static" / "pharmacypulse" / "logo.svg"
    logo = base64.b64encode(logo_path.read_bytes()).decode("ascii")
    return (
        f'<rect width="{_QR_BOX}" height="{_QR_BOX}" fill="white"/>'
        f'<path d="{"".join(modules)}" fill="#0f172a"/>'
        '<rect x="287" y="457" width="450" height="110" rx="14" fill="white"/>'
        '<image x="300" y="469" width="424" height="86" preserveAspectRatio="xMidYMid meet" '
        f'href="data:image/svg+xml;base64,{logo}" '
        f'xlink:href="data:image/svg+xml;base64,{logo}"/>'
    )


def _rays() -> str:
    """Three yellow rays on each side of the QR frame, pointing at it."""
    left = [((225, 612), (295, 655)), ((193, 712), (290, 722)), ((215, 822), (290, 790))]
    lines = []
    for (x1, y1), (x2, y2) in left:
        for a, b in (((x1, y1), (x2, y2)), ((WIDTH - x1, y1), (WIDTH - x2, y2))):
            lines.append(f'<line x1="{a[0]}" y1="{a[1]}" x2="{b[0]}" y2="{b[1]}"/>')
    return (f'<g stroke="{YELLOW}" stroke-width="22" stroke-linecap="round">'
            + "".join(lines) + '</g>')


def _scan_pill() -> str:
    """Navy pill: phone icon | "Scan to / Leave a Review"."""
    return (
        f'<rect x="215" y="1005" width="770" height="150" rx="75" fill="{NAVY}"/>'
        # Phone outline + home indicator.
        '<rect x="305" y="1030" width="62" height="100" rx="12" fill="none" '
        'stroke="white" stroke-width="7"/>'
        '<line x1="326" y1="1116" x2="346" y2="1116" stroke="white" stroke-width="6" '
        'stroke-linecap="round"/>'
        # "Scanning" ticks to the phone's left.
        '<g stroke="white" stroke-width="6" stroke-linecap="round">'
        '<line x1="262" y1="1058" x2="282" y2="1068"/>'
        '<line x1="258" y1="1082" x2="282" y2="1082"/>'
        '<line x1="262" y1="1106" x2="282" y2="1096"/></g>'
        # Divider + two lines of text.
        '<line x1="410" y1="1035" x2="410" y2="1125" stroke="white" stroke-width="5"/>'
        '<text x="445" y="1068" font-size="58" font-weight="700" fill="white">Scan to</text>'
        '<text x="445" y="1130" font-size="58" font-weight="700" fill="white" '
        'textLength="430" lengthAdjust="spacingAndGlyphs">Leave a Review</text>'
    )


def _ruled_text(text: str, *, y: int, size: int, min_size: int, weight: int,
                italic: bool = False) -> str:
    """Centred text with a navy rule on each side. Long text shrinks towards
    `min_size`; if it still doesn't fit it's squeezed to the available width
    and the rules are dropped."""
    max_width = WIDTH - 2 * _SIDE_MARGIN
    while _text_width(text, size) > max_width and size > min_size:
        size -= 2
    width = _text_width(text, size)
    fit = ""
    if width > max_width:
        fit = f' textLength="{max_width}" lengthAdjust="spacingAndGlyphs"'
        width = max_width
    parts = []
    gap = 28
    rule_end = CENTER - width / 2 - gap
    if rule_end - _SIDE_MARGIN >= 40:  # room for rules
        rule_y = round(y - size * 0.32)
        parts.append(
            f'<g stroke="{NAVY}" stroke-width="3">'
            f'<line x1="{_SIDE_MARGIN}" y1="{rule_y}" x2="{rule_end:.0f}" y2="{rule_y}"/>'
            f'<line x1="{WIDTH - rule_end:.0f}" y1="{rule_y}" x2="{WIDTH - _SIDE_MARGIN}" '
            f'y2="{rule_y}"/></g>')
    style = ' font-style="italic"' if italic else ""
    parts.append(
        f'<text x="{CENTER}" y="{y}" text-anchor="middle" font-size="{size}" '
        f'font-weight="{weight}"{style} fill="{NAVY}"{fit}>{escape(text)}</text>')
    return "".join(parts)


def _text_width(text: str, size: float) -> float:
    """Rough rendered width of `text` in a bold-ish sans font at `size` px."""
    units = 0.0
    for ch in text:
        if ch == " ":
            units += 0.28
        elif ch in "il.,:;'!|":
            units += 0.28
        elif ch in "fjtr()[]-/":
            units += 0.4
        elif ch in "MWmw@%":
            units += 0.88
        elif ch.isupper() or ch in "#&":
            units += 0.7
        elif ch.isdigit():
            units += 0.6
        else:
            units += 0.56
    return units * size
