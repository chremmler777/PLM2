---
name: 1994-dfm-closeout-mark-2026-11-03
description: 2026-11-03 prod - 1994 Brose TOOLING E levels with signed DFM sheet marked "DFM CLOSE-OUT (Brose signed DFM sheet)" in the note (799, 800, 219, 197, 793; not 479), no mail; official re-file (option a) cancelled before anything ran
metadata:
  type: project
---
Christoph 2026-11-03 via Ass: first option (a) re-file the six as official 1 · <TM>, then STOP (cancelled before any prod write;
the draft script was deleted unrun). Instead keep them as E levels and mark them as DFM close-out data; official later via promote
([[backlog-promote-closeout-to-official]]).

- PLM2 has no tag/flag on revisions, so the summary got the prefix "DFM CLOSE-OUT (Brose signed DFM sheet). ", logged
  metadata_updated (no mail on a major; 0 outbox rows).
- Marked: 799 E2 · 005 (3340), 800 E2 · 005 (3343), 219 E2 · 006 (3344), 197 E3 · 004 (3333, intake 16 pending), 793 E2 · 004 (3334, intake 17 pending).
- Not marked: 479 E3 · 005 (3338), no signed DFM sheet received (plain TM 005 CATPart).
- 197/793 still need Development triage (administrative + activate like the others, sends intake_decided + activated lines).
- 607 TM 004 UPDATE still held; FZ drafts 799 E1.3, 800 E1.3, 219 E1.1 untouched.
- Script backend/scripts/mark_1994_dfm_closeout_20261103.py. Backup /data/compose/db-backups/plm2-before-1994-dfm-closeout-mark-20261103-202949.sql.gz.

Related: [[1994-800-219-e2-tooling-official-2026-11-03]], [[1994-799-e2-tm005-official-2026-11-03]], [[1994-197-793-tm004-2026-11-02]]
