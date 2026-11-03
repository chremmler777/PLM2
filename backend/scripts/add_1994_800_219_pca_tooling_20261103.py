"""1994 Brose Seat Trim: two closed DFM packages, Brose PCA TOOLING 2026-10-31, from Philip Paluch
(Brose) via GlobalX 2026-11-03, filed as the next E level and activated as official data:

- 206.881.800 A-Bracket Inner Trim (tool 199404, part 2276): PCA TM 005 -> E2 · 005 over E1 · 003
- 206.885.219 Cover Trim / Backpanel Rear (tool 199405, part 2277): PCA TM 006 -> E2 · 006 over E1 · 003

Requested via Ass 2026-11-03 (assistant-a2). Christoph's rule 2026-11-03: Brose TOOLING data =
official -> next E level through the intake gate, then triage administrative at once, which
activates it (as add_1994_799_pca_tm005_20261103.py). Files: the CATPart and the DFM sheet signed
by Brose (not the DFM / moldflow decks). The FZ drafts 800 E1.3 (2275) and 219 E1.1 (2260) are
left as they are. Part-data mails to the 1994 list as usual. Both parts in one transaction.

Idempotent per part: skips a part that already holds its CATPart. Dry run by default: every DB
step runs without storing the files, then rolls back.

    docker exec -i -e PYTHONPATH=/app -w /app compose-plm2-backend-1 \\
        python scripts/add_1994_800_219_pca_tooling_20261103.py --stage /app/uploads/_stage-1994-800-219-1103 [--apply] [--no-mail]
"""
import argparse
import asyncio
import hashlib
import os
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.entities import Project, User
from app.models.mail import MailOutbox
from app.models.part import Part, PartRevision, RevisionFile
from app.models.revision_intake import RevisionIntake
from app.services.part_service import RevisionService
from app.services.revision_file_service import store_revision_file
from app.services.revision_intake_service import RevisionIntakeService

RECEIVED = date(2026, 11, 3)
REASON = "Official Brose tooling data, no impact (Christoph 2026-11-03)"
RECEIVED_TXT = "Brose (Philip Paluch) via GlobalX 2026-11-03, closed DFM package"
PARTS = [
    {"cpn": "206.881.800", "major": "E2", "index": "005", "tm": "PCA TM 005 TOOLING 2026-10-31",
     "src": r"U:\Projects\1994\199404 206.881.800 S00H48-110 A-Bracket Inner Trim\Close Out Packet\2026-11-03_Brose_signed_from_Paluch",
     "files": [
         ("206_881_800____PCA_TM__005_____A-BRKT_INNER_TRIM__TOOLING_____20261031.CATPart",
          "a09d9f8a3ff2c594af328f1d17ab9eb86039969d16a48ed39b15a70c635a4024", 13_333_965),
         ("P007599_D605871-A_206.881.800_Bracket_Inner_Trim_KTX DFM Sheet_28_10_26_10_28_2026 22_30_08 - unterzeichnet.pdf",
          "d271b1561fc40df7997bbe948192d3fe46fcdc6ec4b803e1c0d508a146e91c87", 136_490),
     ],
     "summary": ("Official Brose tooling data, index 005: 206.881.800 A-Bracket Inner Trim (KTX 199404), Brose PCA "
                 "TM 005 TOOLING 2026-10-31, closed DFM package with signed DFM sheet. Received from Philip Paluch "
                 "(Brose) via GlobalX 2026-11-03. Supersedes E1 · 003.")},
    {"cpn": "206.885.219", "major": "E2", "index": "006", "tm": "PCA TM 006 TOOLING 2026-10-31",
     "src": r"U:\Projects\1994\199405  206.885.219  S00HT7-110 Cover Trim\Close Out Packet\2026-11-03_Brose_signed_from_Paluch",
     "files": [
         ("206_885_219____PCA_TM__006_____BACKPANEL_REAR_____TOOLING_____20261031.CATPart",
          "d3a973f56b3af60717eeec8d463cd15ce6ad976597c781df1bd12e67db07d1a4", 15_478_482),
         ("P007599_D606209-A_206.885.219_Cover_Trim_KTX DFM Sheet_021126_11_02_2026 15_53_26 - unterzeichnet.pdf",
          "75e7ed322d82b2a10ce578bd17d1b09daab053a78ed7222178a32dd64730ab49", 137_940),
     ],
     "summary": ("Official Brose tooling data, index 006: 206.885.219 Cover Trim / Backpanel Rear (KTX 199405), Brose "
                 "PCA TM 006 TOOLING 2026-10-31, closed DFM package with signed DFM sheet. Received from Philip "
                 "Paluch (Brose) via GlobalX 2026-11-03. Supersedes E1 · 003.")},
]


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


def st(v):
    return getattr(v, "value", v)


async def file_one(s, project, user, spec, stage, apply):
    files = [(f, load(stage, f, sha, size)) for f, sha, size in spec["files"]]
    part = (await s.execute(select(Part).where(
        Part.project_id == project.id, Part.customer_part_number == spec["cpn"],
        Part.item_category == "article"))).scalar_one()
    majors = (await s.execute(select(PartRevision.revision_name, PartRevision.status).where(
        PartRevision.part_id == part.id, PartRevision.parent_revision_id.is_(None))
        .order_by(PartRevision.id))).all()
    print(f"{part.part_number} {spec['cpn']} (id {part.id}): majors {', '.join(f'{n} {st(x)}' for n, x in majors)}")
    dup = (await s.execute(select(RevisionFile).join(PartRevision).where(
        PartRevision.part_id == part.id, RevisionFile.file_hash == spec["files"][0][1],
        RevisionFile.is_deleted == False))).scalar_one_or_none()  # noqa: E712
    if dup:
        print(f"  CATPart already filed (file {dup.id}, revision {dup.revision_id}); skip")
        return
    if any(n == spec["major"] for n, _ in majors):
        raise SystemExit(f"{spec['major']} already exists on {spec['cpn']}")
    rev = await RevisionService.receive_customer_data(
        s, part.id, "review", RECEIVED, customer_index=spec["index"], summary=spec["summary"],
        created_by=user.id, intake_source="customer_data",
        batch_id=f"1994-brose-{spec['cpn'][-3:]}-20261103-{uuid.uuid4().hex[:6]}")
    await s.flush()
    if rev.revision_name != spec["major"]:
        raise SystemExit(f"{spec['cpn']}: got {rev.revision_name}, expected {spec['major']}; rolled back")
    if apply:  # the file store writes to disk, so only on apply
        for fname, contents in files:
            rf = await store_revision_file(s, rev, fname, contents, user.id)
            rf.cad_data = {"cad_revision": spec["tm"], "received": RECEIVED_TXT, "source": spec["src"]}
        await s.flush()
    intake = (await s.execute(select(RevisionIntake).where(
        RevisionIntake.revision_id == rev.id))).scalar_one()
    await RevisionIntakeService.decide(s, intake, "administrative", user, reason=REASON)
    await s.flush()
    await s.refresh(part)
    await s.refresh(rev)
    active = await s.get(PartRevision, part.active_revision_id)
    print(f"  -> {rev.revision_name} · {rev.customer_index} (rev {rev.id}) {st(rev.status)}, intake {intake.id} "
          f"{intake.status}, active {active.revision_name} (rev {active.id})")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True)
    ap.add_argument("--no-mail", action="store_true")
    ap.add_argument("--user", type=int, default=14)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    engine = create_async_engine(os.environ["DATABASE_URL"])
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        project = (await s.execute(select(Project).where(Project.code == "1994"))).scalar_one()
        user = await s.get(User, args.user)
        first_mail = (await s.execute(select(MailOutbox.id).order_by(MailOutbox.id.desc()).limit(1))).scalar() or 0
        for spec in PARTS:
            await file_one(s, project, user, spec, args.stage, args.apply)
        if args.no_mail:
            for row in (await s.execute(select(MailOutbox).where(
                    MailOutbox.id > first_mail, MailOutbox.mail_status == "pending"))).scalars():
                await s.delete(row)
        await s.flush()
        rows = (await s.execute(select(MailOutbox.id, MailOutbox.part_id, MailOutbox.event).where(
            MailOutbox.id > first_mail).order_by(MailOutbox.id))).all()
        print(f"outbox: {rows}")
        if args.apply:
            await s.commit()
            print("APPLIED.")
        else:
            await s.rollback()
            print("DRY RUN - rolled back (no file stored).")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
