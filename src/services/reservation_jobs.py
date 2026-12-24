"""Serialize reservation lifecycle transitions and isolate subprocess creation."""
import os
import secrets
import subprocess
import threading
from functools import wraps
from pathlib import Path

from redis.exceptions import LockError

from models import RunningReservation
from utils.logger import get_logger

logger = get_logger(__name__)


def serialized(method):
    @wraps(method)
    def guarded(self, chat_id, *args, **kwargs):
        try:
            with self.storage.reservation_lock(chat_id, timeout=90, blocking_timeout=3):
                return method(self, chat_id, *args, **kwargs)
        except LockError:
            logger.warning("reservation_busy")
            return False
    return guarded


def owns_worker(reservation):
    """A PID can be reused after a container restart. Only manage this job's process."""
    if not reservation.job_id or reservation.process_id <= 1:
        return False
    try:
        environment = Path(f"/proc/{reservation.process_id}/environ").read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError):
        return False
    return f"RESERVATION_JOB_ID={reservation.job_id}".encode() in environment


def launch(storage, chat_id, username, params):
    job_id = secrets.token_hex(16)
    args = [
        "python", "-m", "telegramBot.telebotBackProcess", "__REDIS__", "__REDIS__",
        params.dep_date, params.src_locate, params.dst_locate, params.dep_time,
        params.train_type, params.special_option, str(chat_id), params.max_dep_time,
        str(params.passenger_count), params.seat_strategy,
    ]
    # A previous job must never unblock the next seat of a new run.
    keys = list(storage.redis.scan_iter(f"payment_ready:{chat_id}:*"))
    if keys:
        storage.redis.delete(*keys)
    storage.set_current_seat_index(chat_id, None)
    proc = subprocess.Popen(args, env={**os.environ, "RESERVATION_JOB_ID": job_id})
    try:
        storage.save_running_reservation(RunningReservation(
            chat_id=chat_id, process_id=proc.pid, korail_id=username, search_params=params, job_id=job_id,
        ))
    except Exception:
        proc.terminate()
        proc.wait(timeout=5)
        raise
    # Reap exited workers even if the parent does not spawn another subprocess.
    threading.Thread(target=proc.wait, daemon=True, name="reservation-reaper").start()
    return proc
