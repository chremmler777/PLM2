"""1994 Brose Seat Trim, 206.881.799 A-Bracket Outer Trim (tool 199410, part 2283): Brose PCA TM 005
"TOOLING" 2026-10-31 closed DFM package as E2 · 005, official Brose tooling data, superseding E1 · 003
(active base, no pending intake).

Requested via Ass 2026-11-03 (assistant-a2). Received from Philip Paluch (Brose) via GlobalX
2026-11-03 (zip P007599_D606212-A); Steffen Maciej approved the 799 design/gate 2026-10-29.
Christoph's rule 2026-11-03: Brose TOOLING data = official -> next E level through the intake gate,
then triage administrative at once, which activates it (as add_1994_479_pca_tm005_20261103.py).
Files: the CATPart and the DFM sheet signed by Brose. The FZ draft E1.3 (2276) is left as it is.
Part-data mails to the 1994 list as usual.

Idempotent: skips when the part already holds the CATPart. Dry run by default: every DB step
runs without storing the files, then rolls back.

    docker exec -i -e PYTHONPATH=/app -w /app compose-plm2-backend-1 \\
        python scripts/add_1994_799_pca_tm005_20261103.py --stage /app/uploads/_stage-1994-799-1103 [--apply] [--no-mail]
"""
import argparse
import asyncio
import hashlib
import os
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.entities import Project
from app.models.mail import MailOutbox
from app.models.part import Part, PartRevision, RevisionFile
from app.services.part_service import RevisionService
from app.models.entities import User
from app.models.revision_intake import RevisionIntake
from app.services.revision_file_service import store_revision_file
from app.services.revision_intake_service import RevisionIntakeService

SRC = r"U:\Projects\1994\Modified Part Files\New from Brose"
FILES = [
    ("206_881_799____PCA_TM__005_____A-BRKT_OUTER_TRIM__TOOLING_____20261031.CATPart",
     "f5b1ef9aba076631f17ea046f60859385a2315a83cc36a0070f6ea7888ec019b", 10_385_046),
    ("P007599_D605874-A_206.881.799_Bracket_Outer_Trim_DFM_Sheet_28_10_26_10_28_2026 22_46_45 - unterzeichnet.pdf",
     "be0d42572db2d53271be6a991df47852a5475b6856073ed9980ec8da025f8464", 136_011),
]
CPN = "206.881.799"
MAJOR = "E2"
INDEX = "005"
RECEIVED = date(2026, 11, 3)
SUMMARY = ("Official Brose tooling data, index 005: 206.881.799 A-Bracket Outer Trim (KTX 199410), Brose PCA TM 005 "
           "TOOLING 2026-10-31, closed DFM package with signed DFM sheet. Received from Philip Paluch (Brose) via "
           "GlobalX 2026-11-03. Supersedes E1 · 003.")
REASON = "Official Brose tooling data, no impact (Christoph 2026-11-03)"
CAD = {"cad_revision": "PCA TM 005 TOOLING 2026-10-31",
       "received": "Brose (Philip Paluch) via GlobalX 2026-11-03, zip P007599_D606212-A",
       "source": SRC}


def load(stage, fname, sha, size):
    path = os.path.join(stage, fname)
    if not os.path.exists(path):
        raise SystemExit(f"missing {path}")
    with open(path, "rb") as fh:
        contents = fh.read()
    digest = hashlib.sha256(contents).hexdigest()
    if digest != sha or len(contents) != size:
        raise SystemExit(f"{fname}: sha256 {digest}, {len(contents)} bytes, expected {sha}, {size}")
    return contents


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True)
    ap.add_argument("--project", default="1994")
    ap.add_argument("--no-mail", action="store_true")
    ap.add_argument("--user", type=int, default=14)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    files = [(f, load(args.stage, f, sha, size)) for f, sha, size in FILES]

    engine = create_async_engine(os.environ["DATABASE_URL"])
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        project = (await s.execute(select(Project).where(Project.code == args.project))).scalar_one()
        part = (await s.execute(select(Part).where(
            Part.project_id == project.id, Part.customer_part_number == CPN,
            Part.item_category == "article"))).scalar_one()
        majors = (await s.execute(select(PartRevision.revision_name, PartRevision.status).where(
            PartRevision.part_id == part.id, PartRevision.parent_revision_id.is_(None))
            .order_by(PartRevision.id))).all()
        print(f"{part.part_number} {CPN} (id {part.id}): majors {', '.join(f'{n} {st}' for n, st in majors)}")
        dup = (await s.execute(select(RevisionFile).join(PartRevision).where(
            PartRevision.part_id == part.id, RevisionFile.file_hash == FILES[0][1],
            RevisionFile.is_deleted == False))).scalar_one_or_none()  # noqa: E712
        if dup:
            print(f"CATPart already filed (file {dup.id}, revision {dup.revision_id}); skip")
        elif any(n == MAJOR for n, _ in majors):
            raise SystemExit(f"{MAJOR} already exists on {CPN}; expected it to be the next major")
        else:
            print(f"new {MAJOR} · {INDEX} (pending triage) + "
                  + ", ".join(f"{f} ({len(c) / 1048576:.1f} MB)" for f, c in files))
        if dup:
            await engine.dispose()
            return
        first_mail = (await s.execute(select(MailOutbox.id).order_by(MailOutbox.id.desc()).limit(1))).scalar() or 0
        rev = await RevisionService.receive_customer_data(
            s, part.id, "review", RECEIVED, customer_index=INDEX, summary=SUMMARY,
            created_by=args.user, intake_source="customer_data",
            batch_id=f"1994-brose-799-20261103-{uuid.uuid4().hex[:6]}")
        await s.flush()
        if rev.revision_name != MAJOR:
            raise SystemExit(f"got {rev.revision_name}, expected {MAJOR}; rolled back")
        if args.apply:  # the file store writes to disk, so only on apply
            for fname, contents in files:
                rf = await store_revision_file(s, rev, fname, contents, args.user)
                rf.cad_data = dict(CAD)
            await s.flush()
        intake = (await s.execute(select(RevisionIntake).where(
            RevisionIntake.revision_id == rev.id))).scalar_one()
        print(f"  {rev.revision_name} (rev {rev.id}) intake {intake.id} route {intake.suggested_route}")
        user = await s.get(User, args.user)
        await RevisionIntakeService.decide(s, intake, "administrative", user, reason=REASON)
        await s.flush()
        await s.refresh(part); await s.refresh(rev)
        active = await s.get(PartRevision, part.active_revision_id)
        print(f"  -> intake {intake.status}; {rev.revision_name} {getattr(rev.status, 'value', rev.status)}, "
              f"active {active.revision_name} (rev {active.id})")
        for row in (await s.execute(select(PartRevision.id, PartRevision.revision_name, PartRevision.status)
                .where(PartRevision.part_id == part.id).order_by(PartRevision.id))).all():
            print(f"     {row.id} {row.revision_name} {getattr(row.status, 'value', row.status)}")
        for row in (await s.execute(select(RevisionIntake.id, RevisionIntake.status, RevisionIntake.revision_id)
                .where(RevisionIntake.part_id == part.id).order_by(RevisionIntake.id))).all():
            print(f"     intake {row.id} {row.status} (rev {row.revision_id})")
        if args.no_mail:
            for row in (await s.execute(select(MailOutbox).where(
                    MailOutbox.id > first_mail, MailOutbox.mail_status == "pending"))).scalars():
                await s.delete(row)
        await s.flush()
        rows = (await s.execute(select(MailOutbox.id, MailOutbox.event, MailOutbox.summary).where(
            MailOutbox.id > first_mail).order_by(MailOutbox.id))).all()
        print(f"  outbox: {rows}")
        if args.apply:
            await s.commit()
        else:
            await s.rollback()
        print("APPLIED." if args.apply else "DRY RUN - rolled back (no file stored).")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
