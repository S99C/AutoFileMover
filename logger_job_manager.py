"""Shared support services for FileMover.

This file contains the two components intentionally kept separate from the
main application: centralized logging and in-memory job tracking.
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
import logging
from pathlib import Path
import sys
import threading
from typing import Any, Dict, List, Optional


_LOGGER: Optional[logging.Logger] = None
_LOGGER_LOCK = threading.RLock()


def _log_directory(settings: Dict[str, Any]) -> Path:
    """Return the configured log folder, or <FileMover root>/Logs.

    The supplied settings.json intentionally has no paths.logs entry.  The
    fallback derives the project root from IncomingUploads and matches the V1
    Logs folder without requiring a JSON change.
    """
    configured = settings.get("paths", {}).get("logs")
    if configured:
        return Path(configured)

    incoming = settings.get("paths", {}).get("incoming")
    if incoming:
        return Path(incoming).expanduser().parent / "Logs"

    return Path(__file__).resolve().parent / "Logs"


def setup_logger(settings: Dict[str, Any]) -> logging.Logger:
    """Configure console, automation.log, and error.log handlers.

    Reconfigures an earlier fallback logger instead of returning it unchanged.
    This avoids the initialization-order problem in the previous version.
    """
    global _LOGGER

    with _LOGGER_LOCK:
        logger = logging.getLogger("FileMover")
        logger.propagate = False

        logging_settings = settings.get("logging", {})
        level_name = str(logging_settings.get("level", "INFO")).upper()
        level = getattr(logging, level_name, logging.INFO)
        if not isinstance(level, int):
            level = logging.INFO

        log_folder = _log_directory(settings)
        log_folder.mkdir(parents=True, exist_ok=True)

        # Remove handlers created by an earlier setup/fallback call so repeated
        # initialization never duplicates log lines or keeps old file handles.
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

        logger.setLevel(level)

        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        automation_handler = logging.FileHandler(
            log_folder / "automation.log", encoding="utf-8"
        )
        automation_handler.setLevel(level)
        automation_handler.setFormatter(formatter)

        error_handler = logging.FileHandler(
            log_folder / "error.log", encoding="utf-8"
        )
        error_handler.setLevel(logging.ERROR)
        error_handler.setFormatter(formatter)

        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)

        logger.addHandler(automation_handler)
        logger.addHandler(error_handler)
        logger.addHandler(console_handler)

        _LOGGER = logger
        logger.info("Logger initialized. Log directory: %s", log_folder)
        return logger


def get_logger() -> logging.Logger:
    """Return the shared logger, creating a quiet placeholder if necessary."""
    global _LOGGER

    with _LOGGER_LOCK:
        if _LOGGER is None:
            logger = logging.getLogger("FileMover")
            logger.propagate = False
            logger.setLevel(logging.INFO)
            fallback_handler = logging.StreamHandler(sys.stdout)
            fallback_handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s | %(levelname)-8s | %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            logger.addHandler(fallback_handler)
            _LOGGER = logger
        return _LOGGER


class JobStatus(Enum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class JobStage(Enum):
    WAITING = "WAITING"
    ROUTING = "ROUTING"
    EXTRACTING = "EXTRACTING"
    MOVING = "MOVING"
    VERIFYING = "VERIFYING"
    CLEANUP = "CLEANUP"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass
class Job:
    job_id: str
    source: str
    file_type: Optional[str] = None
    category: Optional[str] = None
    status: str = JobStatus.CREATED.value
    stage: str = JobStage.WAITING.value
    started_time: datetime = field(default_factory=datetime.now)
    finished_time: Optional[datetime] = None
    duration_seconds: Optional[float] = None
    files_total: int = 0
    files_processed: int = 0
    files_skipped: int = 0
    verified: bool = False
    error: Optional[str] = None


class JobManager:
    """Tracks each import from creation through success or failure."""

    def __init__(self) -> None:
        self.logger = get_logger()
        self.jobs: Dict[str, Job] = {}
        self._lock = threading.RLock()

    def start_job(self, source: Any) -> Job:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        # A short UUID suffix prevents collisions if multiple jobs begin in the
        # same clock tick and avoids relying on a process-local counter alone.
        import uuid

        job_id = "JOB-{}-{}".format(timestamp, uuid.uuid4().hex[:6].upper())
        job = Job(job_id=job_id, source=str(source))
        job.status = JobStatus.RUNNING.value

        with self._lock:
            self.jobs[job_id] = job

        self.logger.info("[%s] Job started | Source: %s", job_id, source)
        return job

    def update_stage(self, job: Job, stage: Any) -> None:
        if isinstance(stage, JobStage):
            stage = stage.value
        job.stage = str(stage)
        self.logger.info("[%s] Stage -> %s", job.job_id, job.stage)

    def update_details(self, job: Job, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            if hasattr(job, key):
                setattr(job, key, value)

    def complete_job(self, job: Job) -> None:
        job.status = JobStatus.SUCCESS.value
        job.stage = JobStage.COMPLETED.value
        job.finished_time = datetime.now()
        job.duration_seconds = (job.finished_time - job.started_time).total_seconds()
        self.logger.info(
            "[%s] Completed | Duration: %.2f seconds | Moved: %s | Skipped: %s",
            job.job_id,
            job.duration_seconds,
            job.files_processed,
            job.files_skipped,
        )

    def fail_job(self, job: Job, error: Any) -> None:
        job.status = JobStatus.FAILED.value
        job.stage = JobStage.FAILED.value
        job.error = str(error)
        job.finished_time = datetime.now()
        job.duration_seconds = (job.finished_time - job.started_time).total_seconds()
        self.logger.error("[%s] Failed | %s", job.job_id, error)

    def get_job(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self.jobs.get(job_id)

    def get_all_jobs(self) -> List[Job]:
        with self._lock:
            return list(self.jobs.values())

    def export_job(self, job: Job) -> Dict[str, Any]:
        """Return a JSON-friendly dictionary for diagnostics or later export."""
        result = asdict(job)
        for key in ("started_time", "finished_time"):
            value = result.get(key)
            result[key] = value.isoformat() if value else None
        return result
