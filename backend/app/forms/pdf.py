"""Render a form instance to PDF (landscape A4, tables in definition order, event history last)."""
from __future__ import annotations

from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, CondPageBreak

MARGIN = 12 * mm
# what a table can fill: the page inside the margins, less the frame's 6 pt of padding on each side
USABLE_WIDTH = landscape(A4)[0] - 2 * MARGIN - 12


def _fmt(v) -> str:
    if v is None or v is False:
        return ""
    if v is True:
        return "yes"
    if isinstance(v, list):
        return ", ".join(_fmt(x) for x in v)
    if isinstance(v, float):
        return f"{v:.2f}".rstrip("0").rstrip(".")
    return str(v)


def _p(v, style) -> Paragraph:
    """Build a Paragraph from an arbitrary value, formatted then XML-escaped so stray
    ``<``/``&``/``>`` in user-entered text can't be parsed as (broken) markup."""
    return Paragraph(escape(_fmt(v)), style)


def _stamp(iso) -> str:
    """'2026-12-02T16:30:12.123456' -> '2026-12-02 16:30'."""
    return _fmt(iso)[:16].replace("T", " ")


def _text_width(text: str, style) -> float:
    """Width a cell needs to show this text in one line (text plus the cell's padding)."""
    return stringWidth(text, style.fontName, style.fontSize) + 13


def _label_width(fields: list[dict], style) -> float:
    """Width of the label column of a fields section: as wide as its longest
    label (a checklist question reads in one or two lines, its answer is
    short), never under 60 mm and never over 60 % of the page."""
    longest = max((_text_width(f["label"], style) for f in fields), default=0)
    return min(max(60 * mm, longest), 0.6 * USABLE_WIDTH)


def _column_widths(cols: list[dict], style) -> list[float]:
    """Column widths of a table section: every column gets room for its
    header, the rest of the page is shared out the way the screen does
    (FormRenderer colWidth): by the definition's `width` hint, else by type."""
    def weight(c: dict) -> float:
        if c.get("width"):
            return c["width"] * 7
        if c["type"] in ("number", "computed", "checkbox"):
            return 5
        return 8.5 if c["type"] in ("date", "choice") else 10
    need = [_text_width(c["label"], style) for c in cols]
    spare = USABLE_WIDTH - sum(need)
    if spare <= 0:   # more headers than the page holds: shrink them alike
        return [USABLE_WIDTH * n / sum(need) for n in need]
    weights = [weight(c) for c in cols]
    return [n + spare * w / sum(weights) for n, w in zip(need, weights)]


def _signature_line(entry: str, sig: dict | None) -> str:
    """'PM or SALES: Karl Limburg as SALES, 2026-12-02 16:30', or 'pending'.
    An "any one of these" entry ("pm|sales") names the role that signed."""
    label = entry.upper().replace("|", " or ")
    if not sig:
        return f"{label}: pending"
    role = f" as {sig['role'].upper()}" if "|" in entry and sig.get("role") else ""
    return f"{label}: {_fmt(sig.get('user_name')) or 'unknown'}{role}, {_stamp(sig.get('at'))}"


def render_pdf(inst: dict) -> bytes:
    styles = getSampleStyleSheet()
    body_style = styles["BodyText"]
    body_style.fontSize = 8
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=MARGIN, rightMargin=MARGIN,
                            topMargin=MARGIN, bottomMargin=MARGIN)
    story = [_p(inst["title"], styles["Title"]),
             _p(f"Project {inst['project_id']} · version {inst['version']} · implements {inst.get('implements') or '-'} · "
                f"status {inst['status']} · submitted by {inst.get('submitted_by_name') or '-'} {_stamp(inst.get('submitted_at'))}",
                body_style), Spacer(1, 4 * mm)]
    # label / value rows of a fields section have no header row; tables and the history do
    plain = TableStyle([("GRID", (0, 0), (-1, -1), 0.25, colors.grey), ("FONTSIZE", (0, 0), (-1, -1), 7),
                        ("VALIGN", (0, 0), (-1, -1), "TOP")])
    grid = TableStyle(plain.getCommands() + [("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey)])
    names = {}  # user id -> name for user fields, filled from events/signatures where possible
    for e in inst.get("events", []):
        names[e["user_id"]] = e.get("user_name") or str(e["user_id"])
    data = inst["data"]
    for s in inst["definition"]["sections"]:
        story.append(CondPageBreak(25 * mm))   # a heading does not stay behind at the foot of a page
        story.append(_p(s["title"], styles["Heading3"]))
        if s["kind"] == "fields":
            vals = data.get(s["id"]) or {}
            rows = [[_p(f["label"], body_style),
                     _p(names.get(vals.get(f["id"]), vals.get(f["id"])) if f["type"] == "user" else vals.get(f["id"]), body_style)]
                    for f in s["fields"]]
            t = Table(rows, colWidths=[_label_width(s["fields"], body_style), None]); t.setStyle(plain); story.append(t)
        else:
            cols = s["columns"]
            rows = [[_p(c["label"], body_style) for c in cols]]
            for r in data.get(s["id"]) or []:
                rows.append([_p(names.get(r.get(c["id"]), r.get(c["id"])) if c["type"] == "user" else r.get(c["id"]), body_style) for c in cols])
            t = Table(rows, colWidths=_column_widths(cols, body_style), repeatRows=1); t.setStyle(grid); story.append(t)
            footer = data.get(f"{s['id']}_footer") or {}
            if footer:
                story.append(_p(" · ".join(f"{k}: {_fmt(v)}" for k, v in footer.items()), body_style))
        story.append(Spacer(1, 3 * mm))
    sigs = inst.get("signatures") or {}
    if sigs:
        story.append(CondPageBreak(25 * mm))
        story.append(_p("Signatures", styles["Heading3"]))
        story.append(Paragraph("<br/>".join(escape(_signature_line(r, s)) for r, s in sigs.items()), body_style))
    story.append(PageBreak())
    story.append(_p("History", styles["Heading3"]))
    hist = [[_p("When", body_style), _p("Who", body_style), _p("Event", body_style), _p("Role", body_style)]] + [
        [_p(e["created_at"][:19], body_style), _p(e.get("user_name") or "", body_style),
         _p(e["event"], body_style), _p(e.get("role") or "", body_style)] for e in inst.get("events", [])]
    t = Table(hist, repeatRows=1); t.setStyle(grid); story.append(t)
    doc.build(story)
    return buf.getvalue()
