---
name: backlog-promote-closeout-to-official
description: PLM2 backlog (Christoph 2026-11-03) - promote a DFM close-out E level to the official series (E2 · 005 -> 1 · 005) keeping files + history, one "promoted to official" mail line; not built
metadata:
  type: project
---
Christoph 2026-11-03 via Ass: "we just promote them". When 1994 moves to the official series, the DFM close-out E levels
(see [[1994-dfm-closeout-mark-2026-11-03]]) are to be PROMOTED to official, not re-filed. Nothing built yet.

**Why:** today the only way to official is filing a new major with the files again (receive_customer_data "official"):
double file storage, about 5 mail lines per part, reads as "new data". promote_revision exists but is for our proposals
(minors -> next major): it copies the BOM only (no files), approves the proposal and rejects its siblings, so it is wrong for a major.

**What it would take:**
- New service + API "promote to official" on a customer E major: create official major (next number, customer index kept,
  received date and summary carried, promoted_from = the E level), copy BOM, and carry the files without re-upload
  (new RevisionFile rows pointing at the same stored file + viewer glb, or a file-share table; deletes must then not remove shared blobs).
- Gate: decide whether it goes through an intake (suggest_route says full_ecr for official) or is an admin action with a
  reason (administrative, activate at once). E level -> superseded/archived, stays visible as history; FZ drafts on older E levels untouched.
- Rule check: after it, the part refuses review data (one-way), so the UI must warn.
- Mail: one new event (e.g. "promoted_official") in part_data_mail.MAIL_EVENTS, one line "E2 · 005 promoted to official 1 · 005",
  instead of created + file_uploaded xN + intake lines.
- Tests: naming (first official = "1"), files shared not copied, mail single line, refusal of E data afterwards.

Related: [[part-data-mail-2026-10-15]], [[1994-799-e2-tm005-official-2026-11-03]]
