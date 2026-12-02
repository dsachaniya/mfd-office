"""Background jobs and cron schedules on Postgres alone.

    from app.jobs import enqueue
    job = enqueue(db, "rta.import", {"upload_id": 7}, firm_id=user.firm_id, dedupe_key="rta:7")
    db.commit()   # enqueue joins your transaction; or pass commit=True

Register the code for a kind with `@handler("kind")` in a module in
app/jobs/handlers/. Run workers with `python -m app.jobs.worker --concurrency 4`;
the office polls GET /api/jobs/{id}.
"""

from .queue import enqueue
from .registry import Fatal, JobContext, Stopped, handler

__all__ = ["Fatal", "JobContext", "Stopped", "enqueue", "handler"]
