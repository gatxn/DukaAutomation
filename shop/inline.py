"""Processes queued jobs inside the web process, for hosts that run no separate `process_jobs`
worker (e.g. Render's free plan). Enabled with INLINE_JOB_PROCESSING=1. With a real worker
running, leave it off so two runners don't compete — claiming is race-safe either way.

kick() starts new work at once; the loop from start() does what no request triggers: retries that have
come due, payment windows that have ended, and jobs left behind by a restart."""
import logging
import threading
import time
from datetime import timedelta
from django.conf import settings
from django.db import close_old_connections, connections as db_connections
from django.utils import timezone
from .models import Connection, Job

logger = logging.getLogger(__name__)
LOOP_SECONDS = 20
_started = False
_lock = threading.Lock()

def drain_jobs(limit=25):
    from .management.commands.process_jobs import claim_job
    from .workflow import run_job, expire_reservations
    now = timezone.now()
    # A web process killed mid-job (deploys, free-plan sleep) leaves it 'running' forever otherwise.
    Job.objects.filter(status='running', locked_at__lt=now-timedelta(minutes=5)).update(status='pending', available_at=now)
    for _ in range(limit):
        job = claim_job(timezone.now())
        if not job:
            break
        run_job(job)
    expire_reservations()

def kick():
    """Starts a background drain after the HTTP response is decided; no-op unless enabled."""
    if not settings.INLINE_JOB_PROCESSING:
        return
    def target():
        try:
            drain_jobs()
        finally:
            db_connections.close_all()
    threading.Thread(target=target, daemon=True).start()

def _loop(interval):
    while True:
        try:
            close_old_connections()
            Connection.objects.update(worker_heartbeat=timezone.now())
            drain_jobs()
        except Exception:  # a database hiccup must not end background processing for good
            logger.exception('background job processing failed')
            db_connections.close_all()
        time.sleep(interval)

def start(interval=LOOP_SECONDS):
    """Starts the background loop once per process. Returns True if it started."""
    global _started
    if not settings.INLINE_JOB_PROCESSING:
        return False
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, args=(interval,), name='inline-jobs', daemon=True).start()
    return True
