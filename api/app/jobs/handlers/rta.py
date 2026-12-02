"""Registrar files: read an uploaded CAMS / KFintech file, and fetch NAV history for schemes it brought in."""

from __future__ import annotations

from ...services import amfi
from ...services.rta import pipeline
from ..registry import Fatal, JobContext, handler


@handler(pipeline.INGEST_KIND, timeout=1800, max_attempts=3)
def ingest_file(ctx: JobContext) -> dict:
    """Runs pipeline.run_upload for `payload["upload_id"]`, which must belong to the job's firm.
    Safe to repeat: a finished upload is left alone, a failed one wrote nothing."""
    if ctx.firm_id is None:
        raise Fatal("A registrar file belongs to a firm")
    try:
        upload_id = int(ctx.payload["upload_id"])
    except (KeyError, TypeError, ValueError):
        raise Fatal("The job does not say which upload to read") from None
    try:
        return pipeline.run_upload(ctx.db, ctx.firm_id, upload_id, check=ctx.check)
    except pipeline.IntakeError as e:
        raise Fatal(str(e)) from None


@handler(pipeline.NAV_KIND, timeout=3600, max_attempts=3)
def nav_history(ctx: JobContext) -> dict:
    """Full NAV history from mfapi.in for the schemes in `payload["scheme_ids"]` that lack it."""
    ids = [int(i) for i in ctx.payload.get("scheme_ids") or []]
    if not ids:
        return {"checked": 0}
    ctx.check()
    return amfi.backfill_history(ctx.db, ids)
