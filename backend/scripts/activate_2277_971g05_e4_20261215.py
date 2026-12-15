"""2277 pivot axis 206.881.971_G05 (227704): E4 · 002 (Brose 'consistent draft' 12/11, rev 3388) released.
Christoph 2026-12-15: confirmed by Brose as official data, implemented into the tool by FZ at no additional cost."""
import argparse, asyncio, os, logging
logging.disable(logging.CRITICAL)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.models.entities import User
from app.models.mail import MailOutbox
from app.models.part import Part, PartRevision, RevisionFile
from app.models.revision_intake import RevisionIntake
from app.services.revision_intake_service import RevisionIntakeService

REV_ID, CPN = 3388, "206.881.971_G05"
REASON = "Confirmed by Brose as official data; FZ implements it into the tool at no additional cost (Christoph 2026-12-15)."
SUMMARY = ("RELEASED 2026-12-15: confirmed by Brose as official data, implemented into tool 227704 by FZ at no additional "
           "cost (FZ 12/14: tool built with the 12/11 data). Customer data, index 002: 206.881.971_G05 Pivot Axis (KTX 227704), "
           "Brose 971.C G05 TM 002 'consistent draft', received from Philip Paluch (Brose design) via GlobalX 2026-12-11. "
           "Against the 12/01 data (E3): new 0.3 mm recess on both sides of the shaft near the head, slot in the head 0.25 mm shallower.")

async def main(apply):
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        user = await s.get(User, 14)
        first_mail = (await s.execute(select(MailOutbox.id).order_by(MailOutbox.id.desc()).limit(1))).scalar() or 0
        intake = (await s.execute(select(RevisionIntake).where(RevisionIntake.revision_id == REV_ID))).scalar_one()
        rev = await s.get(PartRevision, REV_ID); part = await s.get(Part, intake.part_id)
        assert part.customer_part_number == CPN and rev.revision_name == "E4", (part.customer_part_number, rev.revision_name)
        print(f"intake {intake.id} {intake.status}; active now rev {part.active_revision_id}")
        if intake.activated_at is None:
            await RevisionIntakeService.decide(s, intake, "administrative", user, reason=REASON)
            await s.flush()
        rev.summary = SUMMARY
        for rf in (await s.execute(select(RevisionFile).where(RevisionFile.revision_id == REV_ID))).scalars():
            if rf.cad_data and "not released" in (rf.cad_data.get("cad_revision") or ""):
                d = dict(rf.cad_data); d["cad_revision"] = "971.C G05 TM 002 CONSISTENT DRAFT 2026-12-11 (released 12/15, Brose official)"
                rf.cad_data = d; print("  file", rf.id, "cad_revision updated")
        await s.flush(); await s.refresh(part); await s.refresh(rev)
        active = await s.get(PartRevision, part.active_revision_id)
        print(f"  -> rev {rev.id} {rev.revision_name} status {getattr(rev.status,'value',rev.status)}, intake {intake.status}, active {active.revision_name} (rev {active.id})")
        mails = (await s.execute(select(MailOutbox.event).where(MailOutbox.id > first_mail))).all()
        print("mails queued:", sorted(m.event for m in mails))
        if apply: await s.commit(); print("APPLIED.")
        else: await s.rollback(); print("DRY RUN - rolled back.")
    await engine.dispose()

ap = argparse.ArgumentParser(); ap.add_argument("--apply", action="store_true")
asyncio.run(main(ap.parse_args().apply))
