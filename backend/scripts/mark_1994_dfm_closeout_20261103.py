"""1994 Brose Seat Trim: mark the Brose TOOLING E levels that came as closed DFM packages (DFM sheet
signed by Brose on the revision) as DFM close-out data (Christoph 2026-11-03, via Ass). They stay
E levels; the switch to the official series comes later as a promote (backlog). PLM2 has no tag
or flag on revisions, so the note (summary) gets the prefix below, logged as metadata_updated,
which sends no part-data mail on a major.

    206.881.799 E2 · 005 (3340), 206.881.800 E2 · 005 (3343), 206.885.219 E2 · 006 (3344),
    206.886.197 E3 · 004 (3333, pending triage), 206.881.793 E2 · 004 (3334, pending triage)

Not 206.881.479 E3 · 005: plain TM 005 CATPart, no signed DFM sheet. Idempotent. Dry run by default.

    docker exec -i -e PYTHONPATH=/app -w /app compose-plm2-backend-1 \\
        python scripts/mark_1994_dfm_closeout_20261103.py [--apply]
"""
import argparse
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.mail import MailOutbox
from app.models.part import Part, PartRevision, RevisionFile
from app.services.part_service import ChangelogService

PREFIX = "DFM CLOSE-OUT (Brose signed DFM sheet). "
REVS = {3340: ("206.881.799", "E2"), 3343: ("206.881.800", "E2"), 3344: ("206.885.219", "E2"),
        3333: ("206.886.197", "E3"), 3334: ("206.881.793", "E2")}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", type=int, default=14)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        first_mail = (await s.execute(select(MailOutbox.id).order_by(MailOutbox.id.desc()).limit(1))).scalar() or 0
        for rid, (cpn, name) in REVS.items():
            rev = await s.get(PartRevision, rid)
            part = await s.get(Part, rev.part_id)
            if part.customer_part_number != cpn or rev.revision_name != name:
                raise SystemExit(f"rev {rid} is {part.customer_part_number} {rev.revision_name}, expected {cpn} {name}")
            sheet = (await s.execute(select(RevisionFile.filename).where(
                RevisionFile.revision_id == rid, RevisionFile.is_deleted == False,  # noqa: E712
                RevisionFile.filename.ilike("%DFM%Sheet%unterzeichnet.pdf")))).scalars().first()
            if not sheet:
                raise SystemExit(f"{cpn} {name}: no signed DFM sheet on the revision")
            if (rev.summary or "").startswith(PREFIX):
                print(f"{cpn} {name} · {rev.customer_index} (rev {rid}): already marked; skip")
                continue
            old = rev.summary
            rev.summary = PREFIX + (old or "")
            rev.updated_by = args.user
            await ChangelogService.log_action(
                session=s, part_id=part.id, revision_id=rid, action="metadata_updated",
                action_description=f"Marked {name} as DFM close-out data (Brose signed DFM sheet)",
                field_name="summary", old_value=old, new_value=rev.summary, performed_by=args.user)
            print(f"{cpn} {name} · {rev.customer_index} (rev {rid}, {getattr(rev.status, 'value', rev.status)}): "
                  f"marked; sheet {sheet[:40]}...")
        await s.flush()
        mails = (await s.execute(select(MailOutbox.id).where(MailOutbox.id > first_mail))).all()
        print(f"mail rows queued: {len(mails)}")
        if mails:
            raise SystemExit("unexpected mail rows; rolled back")
        if args.apply:
            await s.commit()
            print("APPLIED.")
        else:
            await s.rollback()
            print("DRY RUN - rolled back.")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
