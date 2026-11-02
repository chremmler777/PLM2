"""1994 Brose Seat Trim: Brose PCA TM 004 "TOOLING" 2026-10-31 closed DFM packages as the next E
review level, index 004:

    206.886.197 Center bearing cover (tool 199406, part 2278): E3 · 004 (on top of E2 · 004 B-release 05-30)
    206.881.793 Decor cover (tool 199409, part 2282):          E2 · 004 (on top of E1 · 003)

Requested via Ass 2026-11-02 (assistant-99). Received from Philip Paluch (Brose) via GlobalX
2026-11-01; Susan Zhang's 10/30 minutes list both as "Package submitted". Each revision gets the
CATPart, the CATPart.stp viewer conversion and the DFM sheet signed by Brose. Filed gated
(in_review, intake pending for Development's triage). The FZ toolmaker drafts stay as they are.

Idempotent: skips a part that already holds the CATPart. Dry run by default.

    docker exec -i -e PYTHONPATH=/app -w /app compose-plm2-backend-1 \\
        python scripts/add_1994_197_793_pca_tm004_20261102.py --stage /app/uploads/_stage-1994-tm004-1102 [--apply] [--no-mail]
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
from app.services.revision_file_service import store_revision_file

SRC = r"U:\Projects\1994\Modified Part Files\New from Brose"
INDEX = "004"
RECEIVED = date(2026, 11, 1)
CAD = {"cad_revision": "PCA TM 004 TOOLING 2026-10-31",
       "received": "Brose (Philip Paluch) via GlobalX 2026-11-01",
       "source": SRC}

PARTS = [
    {"cpn": "206.886.197", "major": "E3",
     "files": [
         ("206_886_197____PCA_TM__004_____CTR_BEARING_COVER__TOOLING_____20261031.CATPart",
          "72a72aef2d607572c566a41ec377128ffde4f5d89bc104c801c16b04e11a7b82", 63_257_845),
         ("206_886_197____PCA_TM__004_____CTR_BEARING_COVER__TOOLING_____20261031.CATPart.stp",
          "a071e0957a5946e22444bf5a41b7c3b03a6af596381a4f335339767600799c40", 19_563_633),
         ("P007599_D605869-A_206.886.197_Center_Bearing_Trim_DFM_Sheet_28_10_26_10_28_2026 21_52_14 - unterzeichnet.pdf",
          "fb10317ce4808c80b187743b2d30a14ebf32ae33a986aa67f28a883a908a4e78", 136_276),
     ],
     "summary": ("Customer review data, index 004: 206.886.197 Center bearing cover (KTX 199406), Brose PCA TM 004 "
                 "\"TOOLING\" 2026-10-31, closed DFM package (DFM sheet signed by Brose). Received from Philip "
                 "Paluch (Brose) via GlobalX 2026-11-01; listed as \"Package submitted\" in the 10/30 minutes. "
                 "Base E2 (PCA TM 004 B-release 2026-05-30).")},
    {"cpn": "206.881.793", "major": "E2",
     "files": [
         ("206_881_793____PCA_TM__004_____DECOR_COVER________TOOLING_____20261031.CATPart",
          "f6e91905a3a531c9f43ae5b20f816373bf63d25bbe07fc65ff29bd5f49b2bf2e", 26_968_374),
         ("206_881_793____PCA_TM__004_____DECOR_COVER________TOOLING_____20261031.CATPart.stp",
          "1fc0cc123fa64c6be8b49ed5c9f3c49b5000a1000490ea74722d6d919d526cb5", 67_514_824),
         ("P007599_D605861-A_206.881.793_Seat_back_upper_trim_center_DFM_Sheet_26_10_2026_10_28_2026 21_03_53 - unterzeichnet.pdf",
          "27da73a76443d7bc0000858ed4896921aa3f4accfdd9550786af090c762a8f59", 131_332),
     ],
     "summary": ("Customer review data, index 004: 206.881.793 Decor cover / seat back upper trim center (KTX 199409), "
                 "Brose PCA TM 004 \"TOOLING\" 2026-10-31, closed DFM package (DFM sheet signed by Brose). Received "
                 "from Philip Paluch (Brose) via GlobalX 2026-11-01; listed as \"Package submitted\" in the 10/30 "
                 "minutes. Base E1 (PCA TM 003 B-release 2026-05-28).")},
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
    return contents, digest


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", required=True)
    ap.add_argument("--project", default="1994")
    ap.add_argument("--no-mail", action="store_true")
    ap.add_argument("--user", type=int, default=14)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    data = {p["cpn"]: [(f, *load(args.stage, f, sha, size)) for f, sha, size in p["files"]] for p in PARTS}

    engine = create_async_engine(os.environ["DATABASE_URL"])
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        project = (await s.execute(select(Project).where(Project.code == args.project))).scalar_one()
        for spec in PARTS:
            cpn = spec["cpn"]
            files = data[cpn]
            part = (await s.execute(select(Part).where(
                Part.project_id == project.id, Part.customer_part_number == cpn,
                Part.item_category == "article"))).scalar_one()
            majors = (await s.execute(select(PartRevision.revision_name, PartRevision.status).where(
                PartRevision.part_id == part.id, PartRevision.parent_revision_id.is_(None))
                .order_by(PartRevision.id))).all()
            print(f"{part.part_number} {cpn} (id {part.id}): majors {', '.join(f'{n} {st}' for n, st in majors)}")
            dup = (await s.execute(select(RevisionFile).join(PartRevision).where(
                PartRevision.part_id == part.id, RevisionFile.file_hash == files[0][2],
                RevisionFile.is_deleted == False))).scalar_one_or_none()  # noqa: E712
            if dup:
                print(f"  CATPart already filed (file {dup.id}, revision {dup.revision_id}); skip")
                continue
            if any(n == spec["major"] for n, _ in majors):
                raise SystemExit(f"  {spec['major']} already exists on {cpn}; expected it to be the next major")
            print(f"  new {spec['major']} · {INDEX} (pending triage) + "
                  + ", ".join(f"{f} ({len(c) / 1048576:.1f} MB)" for f, c, _ in files))
            if not args.apply:
                continue
            rev = await RevisionService.receive_customer_data(
                s, part.id, "review", RECEIVED, customer_index=INDEX, summary=spec["summary"],
                created_by=args.user, intake_source="customer_data",
                batch_id=f"1994-brose-tm004-20261102-{uuid.uuid4().hex[:6]}")
            await s.flush()
            if rev.revision_name != spec["major"]:
                raise SystemExit(f"  got {rev.revision_name}, expected {spec['major']}; rolled back")
            for fname, contents, _ in files:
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
