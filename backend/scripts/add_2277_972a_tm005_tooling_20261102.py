"""2277 Brose Backpanel, 206.881.972.A Seat back panel PS (tool 227702, part 2270): Brose G01 TM 005
"TOOLING" 2026-11-02 as the next E review level, E3 · 005, on top of E2 · 005 (same TM 005, status
FEA_CM 2026-10-15, still pending triage).

Requested via Ass 2026-11-02 (assistant-99). Received from Aristotelis Papadopoulos (Brose design) via
GlobalX 2026-11-02 09:28 ("I've just sent you the updated backpanel"); most likely the update after the
FZ DFM (10/28) and Brose feedback (10/30, 11/02). Files: the CATPart (56 MB, single part) and the
CATPart.stp viewer conversion (237 MB; the 100 MB upload limit is lifted for this script only, and the
viewer glb is converted by hand afterwards). Filed gated (in_review, intake pending for Development's
triage); E2 and its intake 5 are left to that triage.

Idempotent: skips the filing when the part already holds the CATPart. Dry run by default.

    docker exec -i -e PYTHONPATH=/app -w /app compose-plm2-backend-1 \\
        python scripts/add_2277_972a_tm005_tooling_20261102.py --stage /app/uploads/_stage-2277-972a-1102 [--apply] [--no-mail]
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
from app.services import revision_file_service
from app.services.part_service import RevisionService
from app.services.revision_file_service import store_revision_file

SRC = r"U:\Projects\2277\Part Files"
FILES = [
    ("206_881_972_A__G01_TM__005_____COVER_BACK_PANEL___TOOLING__20261102___.CATPart",
     "c1dca312fdb8de23d1c238c4503ed0d57f7b8656f5ab02c112a3e463145e170b", 58_640_788),
    ("206_881_972_A__G01_TM__005_____COVER_BACK_PANEL___TOOLING__20261102___.CATPart.stp",
     "c70b36df8c143acb2bcff34679cace979de5713fdbde5b5aebf1d45115caba51", 236_842_530),
]
CPN = "206.881.972.A"
MAJOR = "E3"
INDEX = "005"
RECEIVED = date(2026, 11, 2)
SUMMARY = ("Customer review data, index 005: 206.881.972.A Seat Back Panel PS (KTX 227702), Brose G01 cover "
           "model TM 005, status TOOLING 2026-11-02. Received from Aristotelis Papadopoulos (Brose design) via "
           "GlobalX 2026-11-02 (\"the updated backpanel\"), most likely the update after the FZ DFM (10/28) and "
           "Brose feedback (10/30, 11/02). Same TM 005 as E2 (status FEA_CM 2026-10-15).")
CAD = {"cad_revision": "G01 TM 005 TOOLING 2026-11-02",
       "received": "Brose (Aristotelis Papadopoulos) via GlobalX 2026-11-02 09:28",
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
    ap.add_argument("--project", default="2277")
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
        if args.apply and not dup:
            rev = await RevisionService.receive_customer_data(
                s, part.id, "review", RECEIVED, customer_index=INDEX, summary=SUMMARY,
                created_by=args.user, intake_source="customer_data",
                batch_id=f"2277-brose-972a-20261102-{uuid.uuid4().hex[:6]}")
            await s.flush()
            if rev.revision_name != MAJOR:
                raise SystemExit(f"got {rev.revision_name}, expected {MAJOR}; rolled back")
            revision_file_service.MAX_FILE_SIZE = 250 * 1024 * 1024  # the 237 MB STEP, this script only
            for fname, contents in files:
                rf = await store_revision_file(s, rev, fname, contents, args.user)
                rf.cad_data = dict(CAD)
            await s.flush()
            if args.no_mail:
                for row in (await s.execute(select(MailOutbox).where(
                        MailOutbox.revision_id == rev.id, MailOutbox.mail_status == "pending"))).scalars():
                    await s.delete(row)
            await s.commit()
            print(f"  created {rev.revision_name} (id {rev.id}, {rev.status})")
            rows = (await s.execute(select(MailOutbox.id, MailOutbox.event, MailOutbox.mail_status).where(
                MailOutbox.revision_id == rev.id))).all()
            print(f"  outbox: {rows}")
        print("APPLIED." if args.apply else "\nDRY RUN - nothing written.")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
