"""Processes queued jobs inside the web process, for hosts that run no separate `process_jobs`
worker (e.g. Render's free plan). Enabled with INLINE_JOB_PROCESSING=1. With a real worker
running, leave it off so two runners don't compete — claiming is race-safe either way.

kick() starts new work at once; the loop from start() does what no request triggers: retries that have
come due, payment windows that have ended, and jobs left behind by a restart. Between those it sleeps
without touching the database, so a database billed by the hour (Neon) can go to sleep too."""
import logging
import threading
from datetime import timedelta
from django.conf import settings
from django.db import close_old_connections, connections as db_connections
from django.utils import timezone
from .models import Job, Order

logger = logging.getLogger(__name__)
RETRY_SECONDS = 60 # After a database error.
MIN_SECONDS = 5
IDLE_SECONDS = 6*60*60 # Nothing is due: look again anyway, in case something was missed.
STUCK_AFTER = timedelta(minutes=5)
_started = False
_wake = threading.Event()
_lock = threading.Lock()

def drain_jobs(limit=25):
    from .management.commands.process_jobs import claim_job
    from .workflow import run_job, expire_reservations
    now = timezone.now()
    # A web process killed mid-job (deploys, free-plan sleep) leaves it 'running' forever otherwise.
    Job.objects.filter(status='running', locked_at__lt=now-STUCK_AFTER).update(status='pending', available_at=now)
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
            wake()
    threading.Thread(target=target, daemon=True).start()

def wake():
    """Makes the loop look at once and work out again when it is next needed."""
    _wake.set()

def running():
    return _started

def next_wait():
    """Seconds until something is due: a waiting job, a stuck one, or the end of a payment window."""
    due = [Job.objects.filter(status='pending').order_by('available_at').values_list('available_at', flat=True).first(),
        Order.objects.filter(is_demo=False, payment_status=Order.PAYMENT_PENDING, reserved_until__isnull=False).order_by('reserved_until').values_list('reserved_until', flat=True).first()]
    locked = Job.objects.filter(status='running', locked_at__isnull=False).order_by('locked_at').values_list('locked_at', flat=True).first()
    if locked:
        due.append(locked+STUCK_AFTER)
    seconds = [(moment-timezone.now()).total_seconds() for moment in due if moment]
    return max(MIN_SECONDS, min(seconds+[IDLE_SECONDS]))

def _step():
    _wake.clear()  # before the work, so that a wake during it is not lost
    try:
        close_old_connections()
        drain_jobs()
        return next_wait()
    except Exception:  # a database hiccup must not end background processing for good
        logger.exception('background job processing failed')
        return RETRY_SECONDS
    finally:
        db_connections.close_all()

def _loop():
    while True:
        _wake.wait(_step())

def start():
    """Starts the background loop once per process. Returns True if it started."""
    global _started
    if not settings.INLINE_JOB_PROCESSING:
        return False
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, name='inline-jobs', daemon=True).start()
    return True
