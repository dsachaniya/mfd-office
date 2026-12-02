"""Queue and worker settings. Every value has a safe local default."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class JobSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="JOBS_")

    worker_concurrency: int = 2  # JOBS_WORKER_CONCURRENCY: jobs one worker process runs at once
    lease_seconds: int = 60  # JOBS_LEASE_SECONDS: a running job's lease, renewed every third of it
    poll_seconds: float = 2.0  # JOBS_POLL_SECONDS: how long an idle worker waits before looking again
    timeout_seconds: int = 1800  # JOBS_TIMEOUT_SECONDS: longest a job may run unless its handler says otherwise
    backoff_seconds: int = 30  # JOBS_BACKOFF_SECONDS: wait before the second try; doubles each time
    backoff_max_seconds: int = 3600  # JOBS_BACKOFF_MAX_SECONDS
    grace_seconds: int = 30  # JOBS_GRACE_SECONDS: how long SIGTERM waits for running jobs to finish
    stop_grace_seconds: int = 120  # JOBS_STOP_GRACE_SECONDS: a timed-out or cancelled handler that has not
    # stopped this long after being told makes the worker process exit, so the work really ends
    scheduler_tick_seconds: float = 20.0  # JOBS_SCHEDULER_TICK_SECONDS
    purge_after_days: int = 30  # JOBS_PURGE_AFTER_DAYS: succeeded jobs older than this are deleted


job_settings = JobSettings()
