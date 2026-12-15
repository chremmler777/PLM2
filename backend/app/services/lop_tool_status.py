"""Tool status ("Werkzeugstatus") of a project for readers outside
engineering, e.g. the Weissenburg colleagues on 1748 (Christoph 2026-12-14).

One row per tool PDB lists under the project: the letters as PDB stores them
(PS = process status, TS = tool status, each A, B or C; both empty = not
started in PDB), what the pair means in plain German and English, the
blocking points on the tool, the next blocking point and the next sampling.

Letter meaning, as PDB uses them (PDB app/services/status.py and the
handover rules of 2026-11-30 / 2026-12-02):
  PS C               sampling, in optimization, not ready for series
  PS B / TS C        process runs, the tool is still being worked on
  PS B / TS B        the technical series handover can start
  PS B / TS A        technical series handover accepted: molding runs the
                     tool on its own, process set (PS stays B)
  PS A / TS A        full handover: guided run done, every requirement met,
                     engineering out
  PS A / TS B or C   process released for series, tool not accepted yet
                     (set by hand before the handover flow; PDB counts it
                     as series)

Blocking = holds the next status step: a real PDB topic that is open and not
committed to a date (lop_service.pdb_topic_flags), or an open LOP line marked
blocking and linked to the tool. Template placeholders never count.
"""
from __future__ import annotations

from typing import Optional

from app.services.lop_service import pdb_topic_flags

#: stage -> (PS/TS as written, German, English); the order is the legend's.
STAGES: dict[str, tuple[str, str, str]] = {
    "optimization": (
        "C / -",
        "In Optimierung, nicht serienfaehig",
        "In optimization, not ready for series"),
    "qualifying": (
        "B / C",
        "Prozess laeuft, Werkzeug noch in Optimierung, nicht serienfaehig",
        "Process runs, tool still being optimized, not ready for series"),
    "technical_ready": (
        "B / B",
        "Technische Uebergabe kann starten (Werkzeug und Prozess laufen, Restpunkte offen)",
        "Technical handover can start (tool and process run, open points left)"),
    "technical_done": (
        "B / A",
        "Technische Uebergabe erfolgt, die Fertigung faehrt das Werkzeug selbststaendig, Prozess eingestellt",
        "Technical handover done, molding runs the tool on its own, process set"),
    "full_handover": (
        "A / A",
        "Guided Run erledigt, alle Anforderungen erfuellt, Uebergabe komplett, Engineering raus",
        "Guided run done, every requirement met, handover complete, engineering out"),
    "series_tool_open": (
        "A / B oder C",
        "Prozess fuer Serie freigegeben, Werkzeug noch nicht abgenommen (Restpunkte am Werkzeug)",
        "Process released for series, tool not accepted yet (open points on the tool)"),
    "not_started": (
        "- / -",
        "In PDB noch nicht gestartet (kein Status)",
        "Not started in PDB (no status yet)"),
    "incomplete": (
        "- / A, B oder C",
        "Status in PDB unvollstaendig (Prozessstatus fehlt)",
        "Status in PDB incomplete (no process status)"),
}

LEGEND = {
    "stages": [{"stage": k, "letters": v[0], "de": v[1], "en": v[2]} for k, v in STAGES.items()],
    "notes": {
        "de": [
            "Schreibweise Prozess / Werkzeug: PS = Prozessstatus, TS = Werkzeugstatus, so wie PDB sie fuehrt.",
            "A = erfuellt, B = laeuft mit Restpunkten, C = in Arbeit.",
            "Die technische Serienuebergabe beginnt bei B / B; angenommen setzt sie das Werkzeug auf A (B / A). "
            "Die volle Uebergabe nach dem Guided Run setzt A / A.",
            "Blockierend = verhindert den naechsten Statusschritt. Punkte mit zugesagtem Termin und leere "
            "Vorlagenpunkte (z. B. \"Sampling issue 1-6\") zaehlen nicht als blockierend.",
        ],
        "en": [
            "Written process / tool: PS = process status, TS = tool status, as PDB holds them.",
            "A = met, B = runs with open points, C = being worked on.",
            "The technical series handover starts at B / B; accepted, it sets the tool to A (B / A). "
            "The full handover after the guided run sets A / A.",
            "Blocking = holds the next status step. Points committed to a date and empty template "
            "lines (e.g. \"Sampling issue 1-6\") do not count as blocking.",
        ],
    },
}


def _letter(v) -> Optional[str]:
    s = str(v or "").strip().upper()
    return s or None


def stage_of(ps, ts) -> str:
    ps, ts = _letter(ps), _letter(ts)
    if ps is None:
        return "not_started" if ts is None else "incomplete"
    if ps == "C":
        return "optimization"
    if ps == "A":
        return "full_handover" if ts == "A" else "series_tool_open"
    if ps == "B":
        if ts == "B":
            return "technical_ready"
        if ts == "A":
            return "technical_done"
        return "qualifying"
    return "incomplete"                     # a letter PDB does not use


def _first_line(text: Optional[str]) -> str:
    return (text or "").strip().split("\n", 1)[0].strip()


def tool_rows(status: dict, topics: list[dict], lines: list[dict]) -> list[dict]:
    """status: PDB /status; topics: PDB /topics (raw); lines: line_dict rows
    of the project's open LOP lines (PDB topic lines left out: their topic
    is in `topics`)."""
    per_tool: dict[str, list[dict]] = {}
    counts: dict[str, dict[str, int]] = {}
    for t in topics:
        number = str(t.get("tool_number") or "")
        placeholder, blocking = pdb_topic_flags(t)
        c = counts.setdefault(number, {"blocking": 0, "not_blocking": 0, "placeholder": 0,
                                       "escalated_blocking": 0})
        if placeholder:
            c["placeholder"] += 1
            continue
        if not blocking:
            c["not_blocking"] += 1
            continue
        c["blocking"] += 1
        if t.get("escalated"):
            c["escalated_blocking"] += 1
        issue = _first_line(t.get("issue")) or _first_line(t.get("todo")) or f"PDB topic {t.get('id')}"
        per_tool.setdefault(number, []).append({
            "source": "pdb", "id": t.get("id"), "title": issue, "department": t.get("department"),
            "age_days": t.get("age_days"), "due_date": None, "urgent": bool(t.get("escalated"))})
    for ln in lines:
        if ln.get("status") == "closed" or not ln.get("blocking"):
            continue
        numbers = {e.get("tool_number") for e in ln.get("equipment") or [] if e.get("tool_number")}
        for number in numbers:
            c = counts.setdefault(number, {"blocking": 0, "not_blocking": 0, "placeholder": 0,
                                           "escalated_blocking": 0})
            c["blocking"] += 1
            per_tool.setdefault(number, []).append({
                "source": "lop", "id": ln.get("id"), "title": _first_line(ln.get("text") or ln.get("title")),
                "department": ln.get("department_name"), "age_days": None,
                "due_date": ln.get("due_date"), "urgent": bool(ln.get("late"))})

    def urgency(p: dict):
        # escalated / late first, then the oldest PDB topic, then the LOP line due first
        return (not p["urgent"], -(p["age_days"] or 0), p["due_date"] or "9999-12-31")

    rows = []
    for tool in status.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        number = str(tool.get("tool_number") or "")
        stage = stage_of(tool.get("ps"), tool.get("ts"))
        points = sorted(per_tool.get(number, []), key=urgency)
        c = counts.get(number, {"blocking": 0, "not_blocking": 0, "placeholder": 0, "escalated_blocking": 0})
        rows.append({
            "tool_number": number, "tool_name": tool.get("tool_name"),
            # TWOS location: in_production / ready = in house, incoming = not arrived, external_repair = out
            "location": tool.get("status"),
            "away_at": tool.get("away_at"), "expected_back": tool.get("expected_back"),
            # PDB: running handover (who it waits on, blockers) or what blocks the next one
            "handover": tool.get("handover"),
            "ps": _letter(tool.get("ps")), "ts": _letter(tool.get("ts")),
            "stage": stage, "meaning": {"de": STAGES[stage][1], "en": STAGES[stage][2]},
            **c,
            "next_blocking": points[0] if points else None,
            "next_sampling": tool.get("next_sampling"),
            "sampling_requested_week": tool.get("sampling_requested_week"),
        })
    rows.sort(key=lambda r: r["tool_number"])
    return rows
