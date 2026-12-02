"""`cas.parse`: read an uploaded CAS PDF and import it.

Payload: {"file_id", "client_id", "user_id", "password"}. The password is encrypted with
app.crypto (DATA_KEYS) while it waits in the queue and is wiped from the payload once the job
has ended either way, so it is never kept in plain text and not kept at all afterwards.

The PDF is read in a child process with memory, CPU and time limits (cas_parse.parse_in_subprocess);
a statement that cannot be read (wrong password, not a CAS, damaged, too heavy) fails the job at
once with a message fit for the investor. A statement an investor login uploaded is imported with
trust_firm_arn=False (see cas_import): a fund it shows under the firm's ARN stays held elsewhere until
the registrar feed brings it or the office moves it to the firm. The import is safe to repeat (content keys), and
imports run one at a time per firm (cas_import.lock_imports, also taken by the OTP fetch), so two
uploads at once, for one investor or two members of a family, cannot both add the same folio or row.

`run_inline(job_id)` runs a queued job in this process, for a machine with no worker running
(CAS_PARSE_INLINE, see app.services.cas_parse.CasSettings), and runs its retries here too.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import timedelta

from sqlalchemy import func, select, update

from ...crypto import decrypt_str
from ...db import SessionLocal
from ...deps import allowed_client_ids
from ...integrations.filestore import read_bytes
from ...integrations.storage import NotStored
from ...model_parts.files import StoredFile
from ...model_parts.jobs import Job
from ...models import Client, User
from ...services.cas_import import import_cas, lock_imports
from ...services.cas_parse import CasReadError, cas_settings, parse_in_subprocess
from ..registry import Fatal, JobContext, handler

log = logging.getLogger(__name__)

KIND = "cas.parse"
MAX_ATTEMPTS = 3
INLINE_WAIT_CAP = 120  # seconds an inline retry waits for its turn; longer waits are left to the next poll
GONE = "The statement file is no longer kept. Upload it again."


def wipe_password(job_id: int) -> None:
    """Drop the encrypted password from the job's payload, in a session of its own (the job's own
    session is rolled back when it fails)."""
    if not job_id:
        return
    try:
        with SessionLocal() as db:
            payload = db.scalar(select(Job.payload).where(Job.id == job_id))
            if payload and "password" in payload:
                db.execute(update(Job).where(Job.id == job_id).values(payload={k: v for k, v in payload.items() if k != "password"}))
                db.commit()
    except Exception:  # never let the clean-up hide the job's own outcome
        log.exception("cas.parse job %s: could not wipe the password from its payload", job_id)


def family_for(db, client: Client, user: User | None) -> list[Client]:
    allowed = allowed_client_ids(db, user) if user is not None else None
    if not client.family_id:
        return [client]
    return [m for m in db.scalars(select(Client).where(Client.family_id == client.family_id, Client.firm_id == client.firm_id))
            if allowed is None or m.id in allowed]


@handler(KIND, timeout=600, max_attempts=MAX_ATTEMPTS)
def parse_cas(ctx: JobContext) -> dict:
    db, p = ctx.db, ctx.payload
    try:
        row = db.get(StoredFile, int(p["file_id"]))
        client = db.get(Client, int(p["client_id"]))
        if row is None or row.firm_id != ctx.firm_id or row.purged_at is not None or row.kind != "cas_pdf":
            raise Fatal(GONE)
        if client is None or client.firm_id != ctx.firm_id:
            raise Fatal("The investor this statement was for is no longer on file.")
        user = db.get(User, p["user_id"]) if p.get("user_id") else None
        try:
            password = decrypt_str(p["password"]) if p.get("password") else ""
        except Exception:
            raise Fatal("The statement password could not be read back. Upload the statement again.") from None
        try:
            content = read_bytes(row)
        except NotStored:
            raise Fatal(GONE) from None
        ctx.check()
        try:
            data = parse_in_subprocess(content, password)
        except CasReadError as exc:
            raise Fatal(str(exc)) from None
        ctx.check()
        lock_imports(db, client.firm_id)  # one import at a time per firm (see the module docstring)
        # a statement proves nothing about who sold a fund: one an investor uploads does not file funds under the
        # firm's own ARN as bought through the firm, nor does one whose uploader is no longer on file
        trusted = user is not None and user.role != "client"
        result = import_cas(db, data, client, family_for(db, client, user), trust_firm_arn=trusted).as_dict()
    except Fatal:
        wipe_password(ctx.job_id)
        raise
    except Exception:
        if ctx.attempt >= MAX_ATTEMPTS:  # the last try: the job is about to be dead, so the password goes
            wipe_password(ctx.job_id)
        raise
    # success: drop the password in the job's own transaction, committed with the result
    if ctx.job_id:
        payload = {k: v for k, v in p.items() if k != "password"}
        db.execute(update(Job).where(Job.id == ctx.job_id).values(payload=payload))
    return result | {"file_id": row.id, "client_id": client.id}


def run_inline(job_id: int) -> None:
    """Run a queued `cas.parse` job here and now, as a worker would (for a machine with no worker).
    A try that fails for a reason worth retrying is run again here after its wait, until the job
    succeeds or is dead. If this process goes away meanwhile, GET /wealth/cas/jobs/{id} starts
    it again; claiming is atomic, so two callers never run one job twice."""
    from ..worker import Worker

    worker_id = f"inline:{os.getpid()}"
    lease = timedelta(seconds=cas_settings().cas_parse_timeout_seconds + 120)
    for _ in range(MAX_ATTEMPTS + 2):
        with SessionLocal() as db:
            claimed = db.execute(
                update(Job).where(Job.id == job_id, Job.kind == KIND, Job.status.in_(("queued", "failed")),
                                  Job.run_after <= func.now()).values(
                    status="running", locked_by=worker_id, locked_until=func.now() + lease, attempts=Job.attempts + 1,
                    started_at=func.now(), finished_at=None, updated_at=func.now(),
                ).returning(Job.id)
            ).first()
            db.commit()
            if claimed is None:
                state = db.execute(select(Job.status, Job.run_after - func.now()).where(Job.id == job_id)).first()
                if state is None or state[0] not in ("queued", "failed"):
                    return  # done, dead, cancelled, or another runner has it
                wait = max(state[1].total_seconds(), 0.0) + 0.2
                if wait > INLINE_WAIT_CAP:
                    return
                time.sleep(wait)
                continue
            job = db.get(Job, job_id)
        Worker(concurrency=1, kinds=[KIND], scheduler=False, session_factory=SessionLocal).execute(job, worker_id)
