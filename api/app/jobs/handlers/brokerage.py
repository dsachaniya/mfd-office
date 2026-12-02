"""Brokerage files: read a CAMS WBR77 / KFintech MFSD205-208 file into brokerage lines and the monthly table."""

from __future__ import annotations

from ...services.rta import brokerage
from ..registry import Fatal, JobContext, handler


@handler(brokerage.KIND, timeout=1800, max_attempts=3)
def ingest(ctx: JobContext) -> dict:
    """Runs brokerage.run_batch. The payload is either {"batch_id"} (an upload on the brokerage
    import page, or a batch whose mapping was just saved) or {"stored_file_id", "upload_id"} (a
    brokerage table the RTA import found), which gets a batch of its own first. Everything must
    belong to the job's firm. Safe to repeat: a finished batch is left alone, a failed one wrote nothing."""
    if ctx.firm_id is None:
        raise Fatal("A brokerage file belongs to a firm")
    payload = ctx.payload or {}
    try:
        batch_id = int(payload["batch_id"]) if payload.get("batch_id") is not None else None
        stored_file_id = int(payload["stored_file_id"]) if payload.get("stored_file_id") is not None else None
        upload_id = int(payload["upload_id"]) if payload.get("upload_id") is not None else None
    except (TypeError, ValueError):
        raise Fatal("The job does not say which brokerage file to read") from None
    try:
        if batch_id is None:
            if stored_file_id is None:
                raise Fatal("The job does not say which brokerage file to read")
            batch = brokerage.batch_for_rta_upload(ctx.db, ctx.firm_id, stored_file_id, upload_id)
            batch.job_id = ctx.job_id
            ctx.db.commit()
            batch_id = batch.id
        ctx.check()
        return brokerage.run_batch(ctx.db, ctx.firm_id, batch_id, check=ctx.check)
    except brokerage.BrokerageError as e:
        raise Fatal(str(e)) from None
