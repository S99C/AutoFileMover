"""FileMover - single-file V1 application.

The application logic formerly spread across config_loader.py, main.py,
watcher.py, processor.py, router.py, extractor.py, mover.py, and verifier.py
is consolidated here.  Logging and JobManager remain in logger_job_manager.py.

Expected layout:
    F:\\FileMover\\
        Automation\\
            main.py
            logger_job_manager.py
            config\\
                settings.json
                routes.json
        IncomingUploads\\
        Failed\\
        Library\\
        Temp\\

The existing settings.json and routes.json formats are consumed as supplied;
this program does not rewrite either file.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import queue
import shutil
import signal
import stat
import threading
import time
import uuid
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from logger_job_manager import JobManager, JobStage, get_logger, setup_logger


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class ConfigError(Exception):
    """Raised when application configuration is missing or invalid."""


class ConfigLoader:
    """Loads the two existing JSON files without changing their structure."""

    def __init__(self, config_folder: Optional[str] = None) -> None:
        self.config_folder = (
            Path(config_folder)
            if config_folder
            else Path(__file__).resolve().parent / "config"
        )
        self.settings_file = self.config_folder / "settings.json"
        self.routes_file = self.config_folder / "routes.json"

    @staticmethod
    def _load_json(file_path: Path) -> Dict[str, Any]:
        if not file_path.is_file():
            raise ConfigError("Missing configuration file: {}".format(file_path))
        try:
            with file_path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ConfigError("Invalid JSON in {}: {}".format(file_path, exc)) from exc
        except OSError as exc:
            raise ConfigError("Cannot read {}: {}".format(file_path, exc)) from exc
        if not isinstance(value, dict):
            raise ConfigError("The root of {} must be a JSON object.".format(file_path))
        return value

    def load(self) -> Dict[str, Any]:
        settings = self._load_json(self.settings_file)
        routes = self._load_json(self.routes_file)
        config = dict(settings)
        config["routes"] = routes
        self.validate(config)
        return config

    @staticmethod
    def validate(config: Dict[str, Any]) -> None:
        paths = config.get("paths")
        processing = config.get("processing")
        routes = config.get("routes")

        if not isinstance(paths, dict):
            raise ConfigError("Missing or invalid settings.paths section.")
        if not isinstance(processing, dict):
            raise ConfigError("Missing or invalid settings.processing section.")
        if not isinstance(routes, dict):
            raise ConfigError("Missing or invalid routes.json object.")

        for key in ("incoming", "library", "failed", "temp"):
            if not isinstance(paths.get(key), str) or not paths[key].strip():
                raise ConfigError("Missing or invalid settings.paths.{}".format(key))

        delimiter = processing.get("delimiter")
        if not isinstance(delimiter, str) or not delimiter:
            raise ConfigError("settings.processing.delimiter must be a non-empty string.")

        zip_extension = processing.get("zip_extension", ".zip")
        if not isinstance(zip_extension, str) or not zip_extension.startswith("."):
            raise ConfigError("settings.processing.zip_extension must start with '.'.")

        ready_wait = processing.get("file_ready_wait", 30)
        try:
            if float(ready_wait) < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise ConfigError("settings.processing.file_ready_wait must be a non-negative number.")

        route_paths = routes.get("paths")
        categories = routes.get("categories")
        if not isinstance(route_paths, dict):
            raise ConfigError("routes.json must contain a paths object.")
        for key in ("library", "failed"):
            route_value = route_paths.get(key)
            if not isinstance(route_value, str) or not route_value.strip():
                raise ConfigError("routes.paths.{} must be a non-empty string.".format(key))
            settings_value = paths[key]
            route_normalized = os.path.normcase(os.path.normpath(route_value))
            settings_normalized = os.path.normcase(os.path.normpath(settings_value))
            if route_normalized != settings_normalized:
                raise ConfigError(
                    "Path mismatch: settings.paths.{} and routes.paths.{} must point to the same folder.".format(
                        key, key
                    )
                )
        if not isinstance(categories, dict) or not categories:
            raise ConfigError("routes.json must contain a non-empty categories object.")
        if not any(key in categories for key in ("fallback", "other")):
            raise ConfigError("routes.categories must define 'fallback' or 'other' for non-ZIP files.")
        for category, folder_name in categories.items():
            if not isinstance(category, str) or not category.strip():
                raise ConfigError("Every routes.categories key must be a non-empty string.")
            if not isinstance(folder_name, str) or not folder_name.strip():
                raise ConfigError("Every routes.categories value must be a non-empty folder name.")


# ---------------------------------------------------------------------------
# ZIP extraction
# ---------------------------------------------------------------------------


class ExtractionError(Exception):
    """Raised when a ZIP cannot be safely validated or extracted."""


class Extractor:
    """Validates and extracts flat ZIP archives into a per-job temp folder."""

    WINDOWS_RESERVED_NAMES = {
        "CON", "PRN", "AUX", "NUL",
        *("COM{}".format(number) for number in range(1, 10)),
        *("LPT{}".format(number) for number in range(1, 10)),
    }

    def __init__(self, temp_folder: str) -> None:
        self.temp_folder = Path(temp_folder)
        self.logger = get_logger()

    @classmethod
    def _validate_member_name(cls, member_name: str) -> str:
        """Return a safe flat filename or raise; ZIP names use POSIX slashes."""
        if not member_name or "\x00" in member_name:
            raise ExtractionError("ZIP contains an empty or invalid filename.")
        if member_name.startswith(("/", "\\")) or "\\" in member_name:
            raise ExtractionError("Unsafe ZIP entry path: {}".format(member_name))
        if ":" in member_name:
            raise ExtractionError("Drive-qualified ZIP entry is not allowed: {}".format(member_name))

        member_path = PurePosixPath(member_name)
        if member_path.is_absolute() or len(member_path.parts) != 1:
            raise ExtractionError("Nested folder detected in ZIP: {}".format(member_name))
        if any(part in (".", "..") for part in member_path.parts):
            raise ExtractionError("Path traversal entry rejected: {}".format(member_name))

        filename = member_path.name
        if filename in (".", "..") or filename.endswith((".", " ")):
            raise ExtractionError("Invalid Windows filename in ZIP: {}".format(member_name))
        if any(character in filename for character in '<>"|?*'):
            raise ExtractionError("Invalid Windows filename in ZIP: {}".format(member_name))
        reserved_stem = filename.split(".", 1)[0].upper()
        if reserved_stem in cls.WINDOWS_RESERVED_NAMES:
            raise ExtractionError("Reserved Windows filename in ZIP: {}".format(member_name))
        return filename

    def validate_zip(self, zip_file: Path) -> List[zipfile.ZipInfo]:
        if not zip_file.is_file() or not zipfile.is_zipfile(str(zip_file)):
            raise ExtractionError("Invalid ZIP file: {}".format(zip_file.name))

        try:
            with zipfile.ZipFile(str(zip_file), "r") as archive:
                members = archive.infolist()
                if not members:
                    raise ExtractionError("Empty ZIP archive: {}".format(zip_file.name))

                seen_names = set()
                file_members: List[zipfile.ZipInfo] = []
                for member in members:
                    if member.is_dir():
                        raise ExtractionError(
                            "Directory or nested folder entry is not allowed: {}".format(member.filename)
                        )

                    filename = self._validate_member_name(member.filename)
                    folded_name = filename.casefold()
                    if folded_name in seen_names:
                        raise ExtractionError(
                            "Duplicate filename inside ZIP (Windows case-insensitive collision): {}".format(filename)
                        )
                    seen_names.add(folded_name)

                    unix_mode = (member.external_attr >> 16) & 0xFFFF
                    if stat.S_ISLNK(unix_mode):
                        raise ExtractionError("Symbolic links are not allowed in ZIP: {}".format(filename))
                    file_members.append(member)

                if not file_members:
                    raise ExtractionError("ZIP contains no files: {}".format(zip_file.name))

                # testzip reads each member and validates its CRC before any
                # destination files are created.
                bad_member = archive.testzip()
                if bad_member is not None:
                    raise ExtractionError("ZIP integrity check failed at: {}".format(bad_member))

                return file_members
        except ExtractionError:
            raise
        except (OSError, RuntimeError, zipfile.BadZipFile, NotImplementedError) as exc:
            raise ExtractionError("Cannot validate ZIP {}: {}".format(zip_file.name, exc)) from exc

    def extract(self, job: Dict[str, Any]) -> Dict[str, Any]:
        zip_file = Path(job["source"])
        job_id = str(job.get("job_id") or uuid.uuid4().hex)
        extraction_path = self.temp_folder / job_id

        try:
            members = self.validate_zip(zip_file)
            self.temp_folder.mkdir(parents=True, exist_ok=True)
            if extraction_path.exists():
                shutil.rmtree(str(extraction_path))
            extraction_path.mkdir(parents=True, exist_ok=False)

            extracted_files: List[str] = []
            self.logger.info("[%s] Extracting ZIP: %s", job_id, zip_file)

            with zipfile.ZipFile(str(zip_file), "r") as archive:
                for member in members:
                    filename = self._validate_member_name(member.filename)
                    target = extraction_path / filename
                    # Create the file exclusively; an unexpected collision is
                    # treated as an extraction error, never as an overwrite.
                    with archive.open(member, "r") as source_handle:
                        with target.open("xb") as target_handle:
                            shutil.copyfileobj(source_handle, target_handle, length=1024 * 1024)
                    if not target.is_file():
                        raise ExtractionError("Extraction failed for: {}".format(filename))
                    extracted_files.append(str(target))

            if not extracted_files:
                raise ExtractionError("No files were extracted from {}".format(zip_file.name))

            job["extracted_path"] = str(extraction_path)
            job["files"] = extracted_files
            job["files_total"] = len(extracted_files)
            self.logger.info(
                "[%s] Extracted %s file(s) into %s",
                job_id,
                len(extracted_files),
                extraction_path,
            )
            return job

        except Exception as exc:
            if extraction_path.exists():
                try:
                    shutil.rmtree(str(extraction_path))
                except OSError:
                    self.logger.exception(
                        "[%s] Could not remove partial extraction folder: %s",
                        job_id,
                        extraction_path,
                    )
            if isinstance(exc, ExtractionError):
                raise
            raise ExtractionError("Extraction failed for {}: {}".format(zip_file.name, exc)) from exc


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


class RoutingError(Exception):
    """Raised when a job cannot be routed safely."""


class Router:
    """Maps ZIP categories to folder names using the existing routes.json."""

    def __init__(self, settings: Dict[str, Any]) -> None:
        self.settings = settings
        self.routes = settings["routes"]
        self.logger = get_logger()
        route_library = self.routes.get("paths", {}).get("library")
        settings_library = settings.get("paths", {}).get("library")
        self.library_root = Path(route_library or settings_library)
        self.categories = {
            str(key).strip().lower(): value
            for key, value in self.routes["categories"].items()
        }

    @staticmethod
    def _safe_folder_name(value: str, description: str) -> str:
        name = str(value).strip()
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or ":" in name
            or Path(name).is_absolute()
        ):
            raise RoutingError("Unsafe {}: {!r}".format(description, value))
        return name

    def route(self, job: Dict[str, Any]) -> Dict[str, Any]:
        job_type = str(job.get("type", "")).lower()

        if job_type == "zip":
            category = str(job.get("category") or "").strip().lower()
            if not category:
                raise RoutingError("ZIP job has no category marker.")
            if category not in self.categories:
                raise RoutingError("Unknown ZIP category: {}".format(category))
            category_folder = self._safe_folder_name(
                self.categories[category], "category destination folder"
            )
            job_name = self._safe_folder_name(job.get("name", ""), "ZIP destination folder name")
            destination = self.library_root / category_folder / job_name
            route_category = category
        else:
            fallback_key = "fallback" if "fallback" in self.categories else "other"
            if fallback_key not in self.categories:
                raise RoutingError("No fallback/other destination is configured in routes.json.")
            category_folder = self._safe_folder_name(
                self.categories[fallback_key], "fallback destination folder"
            )
            destination = self.library_root / category_folder
            route_category = fallback_key
            job["category"] = fallback_key

        # Do not create the destination yet.  For ZIP jobs, extraction and
        # validation must succeed before the library folder is created.  Mover
        # creates it immediately before the first file is staged.
        job["destination"] = str(destination)
        job["route_status"] = "completed"
        job["route_destination"] = str(destination)
        job["route_category"] = route_category

        self.logger.info(
            "[%s] Routing completed | Category: %s | Source: %s | Destination: %s",
            job.get("job_id", "NO-JOB-ID"),
            route_category,
            job.get("source"),
            destination,
        )
        return job


# ---------------------------------------------------------------------------
# Moving and duplicate handling
# ---------------------------------------------------------------------------


class MoveError(Exception):
    """Raised when a file cannot be safely copied into its destination."""


class Mover:
    """Copies files to the library without overwriting existing filenames.

    Source files are intentionally retained until Verifier passes.  The
    Processor performs source cleanup only after verification succeeds.
    """

    def __init__(self, settings: Dict[str, Any]) -> None:
        self.settings = settings
        self.logger = get_logger()

    def move(self, job: Dict[str, Any]) -> Dict[str, Any]:
        if not job.get("destination"):
            raise MoveError("Missing destination in processing job.")

        destination = Path(job["destination"])
        destination.mkdir(parents=True, exist_ok=True)

        source_files = job.get("files") or [job.get("source")]
        if not source_files or not source_files[0]:
            raise MoveError("No source files were supplied to the mover.")

        job.setdefault("moved_files", [])
        job.setdefault("skipped_files", [])
        job.setdefault("verification_pairs", [])
        job.setdefault("skipped_sources", [])

        for source_value in source_files:
            source = Path(source_value)
            if not source.is_file():
                raise MoveError("Source file is missing or is not a file: {}".format(source))

            target = destination / source.name

            if target.exists():
                if not target.is_file():
                    raise MoveError("Destination exists but is not a file: {}".format(target))
                job["skipped_files"].append(str(target))
                job["skipped_sources"].append(
                    {"source": str(source), "destination": str(target)}
                )
                self.logger.info(
                    "[%s] Skipped existing filename: %s",
                    job.get("job_id", "NO-JOB-ID"),
                    target,
                )
                continue

            # Stage beside the final target so the final rename stays on the
            # same volume.  The final filename is not visible until the copy
            # has completed, and the original source is still retained.
            part_file = destination / ".{}.{}.filemover-part".format(
                target.name, uuid.uuid4().hex
            )
            try:
                shutil.copy2(str(source), str(part_file))
                if not part_file.is_file():
                    raise MoveError("Staged destination was not created: {}".format(part_file))
                if source.stat().st_size != part_file.stat().st_size:
                    raise MoveError("Size mismatch while copying {}".format(source.name))

                try:
                    # On Windows, os.rename does not replace an existing file.
                    # If another process wins the race, preserve that file.
                    os.rename(str(part_file), str(target))
                except FileExistsError:
                    if not target.is_file():
                        raise MoveError("Destination collision is not a file: {}".format(target))
                    job["skipped_files"].append(str(target))
                    job["skipped_sources"].append(
                        {"source": str(source), "destination": str(target)}
                    )
                    self.logger.info(
                        "[%s] Skipped concurrent destination collision: %s",
                        job.get("job_id", "NO-JOB-ID"),
                        target,
                    )
                    continue

                job["moved_files"].append(str(target))
                job["verification_pairs"].append(
                    {"source": str(source), "destination": str(target)}
                )
                self.logger.info(
                    "[%s] Copied: %s -> %s",
                    job.get("job_id", "NO-JOB-ID"),
                    source,
                    target,
                )
            except Exception as exc:
                if isinstance(exc, MoveError):
                    raise
                raise MoveError("Failed copying {} to {}: {}".format(source, target, exc)) from exc
            finally:
                try:
                    if part_file.exists():
                        part_file.unlink()
                except OSError:
                    self.logger.exception("Could not remove staging file: %s", part_file)

        return job


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


class VerificationError(Exception):
    """Raised when one or more destination files fail verification."""


class Verifier:
    """Verifies every new copy before the incoming source is deleted."""

    def __init__(self, settings: Dict[str, Any]) -> None:
        self.settings = settings
        self.logger = get_logger()
        verification_settings = settings.get("verification", {})
        self.method = str(verification_settings.get("method", "size")).lower()

    @staticmethod
    def calculate_hash(file_path: Path) -> str:
        digest = hashlib.sha256()
        with Path(file_path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def verify(self, job: Dict[str, Any]) -> Dict[str, Any]:
        expected_files = [Path(item) for item in job.get("files", [])]
        moved_pairs = job.get("verification_pairs", [])
        skipped_pairs = job.get("skipped_sources", [])

        if not expected_files:
            raise VerificationError("No source files are available for verification.")

        accounted_sources = set()

        for pair in moved_pairs:
            source = Path(pair["source"])
            target = Path(pair["destination"])
            accounted_sources.add(str(source))

            if not source.is_file():
                raise VerificationError("Source disappeared before verification: {}".format(source))
            if not target.is_file():
                raise VerificationError("Destination file is missing: {}".format(target))

            source_size = source.stat().st_size
            target_size = target.stat().st_size
            if source_size != target_size:
                raise VerificationError(
                    "Size verification failed for {} (source={} bytes, destination={} bytes)".format(
                        target.name, source_size, target_size
                    )
                )

            if self.method in ("sha256", "size_then_sha256", "size+sha256"):
                if self.calculate_hash(source) != self.calculate_hash(target):
                    raise VerificationError("SHA256 verification failed for {}".format(target.name))

        for pair in skipped_pairs:
            source = Path(pair["source"])
            target = Path(pair["destination"])
            accounted_sources.add(str(source))

            if not source.is_file():
                raise VerificationError("Skipped source disappeared before cleanup: {}".format(source))
            if not target.is_file():
                raise VerificationError("Previously existing destination is missing: {}".format(target))
            if source.name.casefold() != target.name.casefold():
                raise VerificationError("Skipped filename does not match destination: {}".format(source.name))

        unaccounted = [str(path) for path in expected_files if str(path) not in accounted_sources]
        if unaccounted:
            raise VerificationError(
                "One or more extracted/input files were not moved or skipped: {}".format(", ".join(unaccounted))
            )

        job["verified"] = True
        self.logger.info(
            "[%s] Verification passed | Moved: %s | Skipped: %s | Method: %s",
            job.get("job_id", "NO-JOB-ID"),
            len(moved_pairs),
            len(skipped_pairs),
            self.method,
        )
        return job


# ---------------------------------------------------------------------------
# Optional notification hook
# ---------------------------------------------------------------------------


class Notifier:
    """Optional, config-driven Windows toast hook; disabled by current JSON."""

    def __init__(self, settings: Dict[str, Any]) -> None:
        self.settings = settings
        self.logger = get_logger()

    def send(self, title: str, message: str) -> None:
        notification_settings = self.settings.get("notifications", {})
        if not notification_settings.get("enabled", False):
            return

        provider = str(notification_settings.get("provider", "windows_toast")).lower()
        if provider != "windows_toast":
            self.logger.warning("Notification provider is not supported in V1: %s", provider)
            return

        try:
            from winotify import Notification

            toast = Notification(
                app_id="FileMover",
                title=title,
                msg=message,
            )
            toast.show()
        except ImportError:
            self.logger.warning(
                "Notifications are enabled but winotify is not installed. No toast was sent."
            )
        except Exception:
            self.logger.exception("Could not send Windows toast notification.")


# ---------------------------------------------------------------------------
# Processing orchestration
# ---------------------------------------------------------------------------


class ProcessingError(Exception):
    """Raised when an incoming job cannot be completed."""


class FileProcessor:
    """Coordinates classification, routing, extraction, movement and cleanup."""

    def __init__(
        self,
        settings: Dict[str, Any],
        router: Router,
        extractor: Extractor,
        mover: Mover,
        verifier: Verifier,
        job_manager: JobManager,
        notifier: Optional[Notifier] = None,
    ) -> None:
        self.settings = settings
        self.router = router
        self.extractor = extractor
        self.mover = mover
        self.verifier = verifier
        self.job_manager = job_manager
        self.notifier = notifier or Notifier(settings)
        self.logger = get_logger()
        processing = settings.get("processing", {})
        self.delimiter = processing.get("delimiter", "~~")
        self.zip_extension = str(processing.get("zip_extension", ".zip")).lower()
        self.delete_after_success = bool(processing.get("delete_after_success", True))
        self.failed_folder = Path(
            settings.get("paths", {}).get("failed")
            or settings.get("routes", {}).get("paths", {}).get("failed")
        )

    def process(self, file_path: Any) -> Optional[Dict[str, Any]]:
        source = Path(file_path)
        job_record = self.job_manager.start_job(source)
        pipeline_job: Optional[Dict[str, Any]] = None

        if not source.is_file():
            message = "Incoming source is unavailable: {}".format(source)
            self.job_manager.fail_job(job_record, message)
            self.logger.error("[%s] %s", job_record.job_id, message)
            return None

        try:
            self.logger.info("[%s] Detected: %s", job_record.job_id, source.name)

            if source.suffix.lower() == self.zip_extension:
                pipeline_job = self._create_zip_job(source, job_record.job_id)
                self.job_manager.update_details(
                    job_record,
                    file_type="zip",
                    category=pipeline_job["category"],
                )
                self.job_manager.update_stage(job_record, JobStage.ROUTING)
                pipeline_job = self.router.route(pipeline_job)

                self.job_manager.update_stage(job_record, JobStage.EXTRACTING)
                pipeline_job = self.extractor.extract(pipeline_job)
            else:
                pipeline_job = self._create_file_job(source, job_record.job_id)
                self.job_manager.update_details(
                    job_record,
                    file_type="file",
                    category="fallback",
                    files_total=1,
                )
                self.job_manager.update_stage(job_record, JobStage.ROUTING)
                pipeline_job = self.router.route(pipeline_job)

            self.job_manager.update_stage(job_record, JobStage.MOVING)
            pipeline_job = self.mover.move(pipeline_job)

            self.job_manager.update_stage(job_record, JobStage.VERIFYING)
            pipeline_job = self.verifier.verify(pipeline_job)

            self.job_manager.update_details(
                job_record,
                files_total=len(pipeline_job.get("files", [])),
                files_processed=len(pipeline_job.get("moved_files", [])),
                files_skipped=len(pipeline_job.get("skipped_files", [])),
                verified=bool(pipeline_job.get("verified")),
            )

            self.job_manager.update_stage(job_record, JobStage.CLEANUP)
            if self.delete_after_success:
                self._delete_source_after_verification(source, job_record.job_id)

            self._cleanup_extracted_folder(pipeline_job)
            self.job_manager.complete_job(job_record)

            self.logger.info(
                "[%s] SUCCESS | File: %s | Category: %s | Destination: %s | Moved: %s | Skipped: %s",
                job_record.job_id,
                source.name,
                pipeline_job.get("route_category", pipeline_job.get("category")),
                pipeline_job.get("destination"),
                len(pipeline_job.get("moved_files", [])),
                len(pipeline_job.get("skipped_files", [])),
            )
            self.notifier.send("FileMover: Import complete", source.name)
            return pipeline_job

        except Exception as exc:
            self.logger.exception("[%s] Processing failed: %s", job_record.job_id, source)
            if pipeline_job:
                self._cleanup_extracted_folder(pipeline_job)

            failed_destination = self._move_source_to_failed(source, exc, job_record.job_id)
            error_message = str(exc)
            if not failed_destination and source.exists():
                error_message += " | Original input remains at {} because it could not be moved to Failed.".format(
                    source
                )

            self.job_manager.fail_job(job_record, error_message)
            self.notifier.send("FileMover: Import failed", "{}: {}".format(source.name, exc))
            return None

    def _create_zip_job(self, zip_file: Path, job_id: str) -> Dict[str, Any]:
        name, category = self._parse_zip_name(zip_file.stem)
        if not name or not category:
            raise ProcessingError(
                "Invalid ZIP filename. Expected <name>{}<category>.zip: {}".format(
                    self.delimiter, zip_file.name
                )
            )
        if category not in self.router.categories:
            raise ProcessingError(
                "Unknown ZIP category '{}'. Add it to routes.json before uploading.".format(category)
            )
        # Folder names are validated again by Router before any destination
        # directories are created.
        return {
            "job_id": job_id,
            "source": str(zip_file),
            "type": "zip",
            "category": category,
            "name": name,
            "original_name": zip_file.name,
            "files": [],
            "moved_files": [],
            "skipped_files": [],
        }

    def _create_file_job(self, file_path: Path, job_id: str) -> Dict[str, Any]:
        return {
            "job_id": job_id,
            "source": str(file_path),
            "type": "file",
            "category": "fallback",
            "name": file_path.name,
            "files": [str(file_path)],
            "moved_files": [],
            "skipped_files": [],
        }

    def _parse_zip_name(self, filename: str) -> Tuple[Optional[str], Optional[str]]:
        if self.delimiter not in filename:
            return None, None
        name, category = filename.split(self.delimiter, 1)
        return name.strip(), category.strip().lower()

    def _delete_source_after_verification(self, source: Path, job_id: str) -> None:
        if not source.exists():
            raise ProcessingError("Source disappeared before cleanup: {}".format(source))
        source.unlink()
        self.logger.info("[%s] Source deleted after verification: %s", job_id, source)

    def _cleanup_extracted_folder(self, job: Dict[str, Any]) -> None:
        extracted_path = job.get("extracted_path")
        if not extracted_path:
            return
        path = Path(extracted_path)
        if not path.exists():
            return
        try:
            shutil.rmtree(str(path))
            self.logger.info("[%s] Temporary extraction folder removed: %s", job.get("job_id"), path)
        except OSError:
            # The final output is already verified.  A temporary-folder cleanup
            # failure is logged but must not turn a verified import into data loss.
            self.logger.exception("[%s] Could not remove temporary folder: %s", job.get("job_id"), path)

    def _move_source_to_failed(self, source: Path, error: Exception, job_id: str) -> bool:
        if not source.exists():
            self.logger.error("[%s] Failed input no longer exists: %s", job_id, source)
            return False

        try:
            self.failed_folder.mkdir(parents=True, exist_ok=True)
            destination = self.failed_folder / source.name
            if destination.exists():
                timestamp = time.strftime("%Y%m%d_%H%M%S")
                destination = self.failed_folder / "{}_{}_{}{}".format(
                    source.stem, timestamp, job_id[-6:], source.suffix
                )
            shutil.move(str(source), str(destination))
            self.logger.error(
                "[%s] FAILED INPUT PRESERVED: %s | Reason: %s",
                job_id,
                destination,
                error,
            )
            return True
        except Exception:
            self.logger.exception(
                "[%s] Could not move failed input to %s. Original must be preserved: %s",
                job_id,
                self.failed_folder,
                source,
            )
            return False


# ---------------------------------------------------------------------------
# File watching
# ---------------------------------------------------------------------------


class FileWatcher:
    """Polls IncomingUploads, waits for stable files, then processes serially.

    Polling uses only the Python standard library, so FileMover does not need
    watchdog or another filesystem-monitoring package.  One lightweight waiter
    can monitor each incoming file, while a single worker performs imports in
    order.  This keeps V1 processing serial; parallel job processing remains a
    future enhancement.

    The existing processing.file_ready_wait value is used as the required
    unchanged-size/mtime window.  With the supplied JSON, a file must remain
    unchanged for 30 seconds before processing begins.
    """

    def __init__(self, settings: Dict[str, Any], callback: Any) -> None:
        self.settings = settings
        self.callback = callback
        self.logger = get_logger()
        self.path = Path(settings["paths"]["incoming"])
        processing = settings.get("processing", {})
        self.stable_seconds = max(1.0, float(processing.get("file_ready_wait", 30)))
        self.scan_interval = 2.0
        self.poll_interval = 2.0

        self.ready_queue: "queue.Queue[Optional[Path]]" = queue.Queue()
        self.active_paths = set()
        self.last_processed_signatures: Dict[Path, Tuple[int, int, int]] = {}
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.scanner_thread: Optional[threading.Thread] = None
        self.worker_thread: Optional[threading.Thread] = None
        self.waiter_threads = set()
        self.started = False

    @staticmethod
    def _file_signature(file_path: Path) -> Tuple[int, int, int]:
        file_stat = file_path.stat()
        modified_ns = getattr(
            file_stat, "st_mtime_ns", int(file_stat.st_mtime * 1_000_000_000)
        )
        created_ns = getattr(
            file_stat, "st_ctime_ns", int(file_stat.st_ctime * 1_000_000_000)
        )
        return file_stat.st_size, modified_ns, created_ns

    def start(self) -> None:
        if self.started:
            return

        self.path.mkdir(parents=True, exist_ok=True)
        self.stop_event.clear()

        self.worker_thread = threading.Thread(
            target=self._worker_loop,
            name="FileMover-Processor",
            daemon=False,
        )
        self.worker_thread.start()

        self.scanner_thread = threading.Thread(
            target=self._scan_loop,
            name="FileMover-Watcher",
            daemon=True,
        )
        self.scanner_thread.start()
        self.started = True
        self.logger.info(
            "Watcher started. Monitoring: %s | Stability window: %s seconds",
            self.path,
            self.stable_seconds,
        )

    def _scan_loop(self) -> None:
        # Scanning on startup also picks up files that arrived while FileMover
        # was stopped.  Non-recursive behavior matches the supplied layout.
        while not self.stop_event.is_set():
            try:
                for item in self.path.iterdir():
                    if item.is_file():
                        self.queue_file(item)
            except OSError:
                self.logger.exception("Could not scan incoming folder: %s", self.path)
            self.stop_event.wait(self.scan_interval)

    def queue_file(self, file_path: Path) -> None:
        file_path = Path(file_path)
        if file_path.name.startswith("~$"):
            return

        # Only top-level files in IncomingUploads are upload jobs.
        try:
            if file_path.parent.resolve() != self.path.resolve():
                return
            signature = self._file_signature(file_path)
        except OSError:
            return

        with self.lock:
            if self.stop_event.is_set() or file_path in self.active_paths:
                return
            if self.last_processed_signatures.get(file_path) == signature:
                return

            self.active_paths.add(file_path)
            waiter = threading.Thread(
                target=self._wait_then_queue,
                args=(file_path,),
                name="FileMover-Wait-{}".format(file_path.name[:32]),
                daemon=True,
            )
            self.waiter_threads.add(waiter)
            waiter.start()

    def _wait_then_queue(self, file_path: Path) -> None:
        queued = False
        current_thread = threading.current_thread()
        try:
            self.logger.info(
                "Waiting for upload stability (%s seconds unchanged): %s",
                self.stable_seconds,
                file_path,
            )
            if self.wait_until_ready(file_path) and not self.stop_event.is_set():
                self.logger.info("File ready: %s", file_path)
                self.ready_queue.put(file_path)
                queued = True
            elif not self.stop_event.is_set():
                self.logger.warning("File disappeared before becoming ready: %s", file_path)
        except Exception:
            self.logger.exception("Unexpected watcher error while waiting for: %s", file_path)
        finally:
            with self.lock:
                self.waiter_threads.discard(current_thread)
                if not queued:
                    self.active_paths.discard(file_path)

    def wait_until_ready(self, file_path: Path) -> bool:
        previous_signature: Optional[Tuple[int, int, int]] = None
        stable_since: Optional[float] = None

        while not self.stop_event.is_set():
            if not file_path.is_file():
                return False

            try:
                signature = self._file_signature(file_path)
            except OSError:
                time.sleep(self.poll_interval)
                continue

            now = time.monotonic()
            if signature != previous_signature:
                previous_signature = signature
                stable_since = now
            elif stable_since is not None and now - stable_since >= self.stable_seconds:
                # Re-open and stat one more time so a file that changed during
                # the final readiness check is not passed to the processor.
                try:
                    with file_path.open("rb") as handle:
                        handle.read(1)
                    final_signature = self._file_signature(file_path)
                    if final_signature == signature:
                        return True
                    previous_signature = final_signature
                    stable_since = time.monotonic()
                except OSError:
                    stable_since = time.monotonic()

            time.sleep(self.poll_interval)

        return False

    def _worker_loop(self) -> None:
        while True:
            file_path = self.ready_queue.get()
            if file_path is None:
                self.ready_queue.task_done()
                break
            try:
                self.callback(file_path)
            except Exception:
                self.logger.exception("Unhandled processing callback error: %s", file_path)
            finally:
                with self.lock:
                    self.active_paths.discard(file_path)
                    try:
                        if file_path.is_file():
                            self.last_processed_signatures[file_path] = self._file_signature(file_path)
                        else:
                            self.last_processed_signatures.pop(file_path, None)
                    except OSError:
                        self.last_processed_signatures.pop(file_path, None)
                self.ready_queue.task_done()

    def stop(self) -> None:
        if not self.started:
            return

        self.logger.info("Stopping watcher...")
        self.stop_event.set()
        if self.scanner_thread:
            self.scanner_thread.join()

        # Allow readiness threads to observe stop_event and exit.
        while True:
            with self.lock:
                waiters = list(self.waiter_threads)
            if not waiters:
                break
            for waiter in waiters:
                waiter.join(timeout=self.poll_interval + 1.0)

        # Process files already declared ready before stopping the worker.
        self.ready_queue.join()
        self.ready_queue.put(None)
        if self.worker_thread:
            self.worker_thread.join()

        self.started = False
        self.logger.info("Watcher stopped.")


# ---------------------------------------------------------------------------
# Application entry point
# ---------------------------------------------------------------------------


class FileMoverApp:
    def __init__(self) -> None:
        self.settings: Optional[Dict[str, Any]] = None
        self.logger = get_logger()
        self.watcher: Optional[FileWatcher] = None
        self.processor: Optional[FileProcessor] = None
        self.running = False
        self.shutdown_event = threading.Event()

    def initialize(self) -> None:
        self.settings = ConfigLoader().load()
        setup_logger(self.settings)
        self.logger = get_logger()

        router = Router(self.settings)
        extractor = Extractor(self.settings["paths"]["temp"])
        mover = Mover(self.settings)
        verifier = Verifier(self.settings)
        job_manager = JobManager()
        notifier = Notifier(self.settings)

        self.processor = FileProcessor(
            self.settings,
            router,
            extractor,
            mover,
            verifier,
            job_manager,
            notifier,
        )
        self.watcher = FileWatcher(self.settings, self.processor.process)
        self.logger.info("FileMover initialized successfully.")

    def start(self) -> None:
        if not self.watcher or not self.settings:
            raise RuntimeError("FileMover has not been initialized.")

        self.running = True
        self.logger.info("Starting FileMover...")
        self.watcher.start()

        print()
        print("==========================================")
        print(" FileMover running")
        print("==========================================")
        print()
        print("Monitoring:")
        print(self.settings["paths"]["incoming"])
        print()

        try:
            while self.running and not self.shutdown_event.wait(1.0):
                pass
        except KeyboardInterrupt:
            self.shutdown()

    def shutdown(self) -> None:
        if not self.running:
            return
        self.running = False
        self.shutdown_event.set()
        self.logger.info("Stopping FileMover...")
        if self.watcher:
            self.watcher.stop()
        self.logger.info("FileMover stopped.")


_APP: Optional[FileMoverApp] = None


def _signal_handler(signum: int, frame: Any) -> None:
    if _APP is not None:
        _APP.shutdown()


def main() -> int:
    global _APP
    _APP = FileMoverApp()

    try:
        signal.signal(signal.SIGINT, _signal_handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _signal_handler)

        _APP.initialize()
        _APP.start()
        return 0
    except Exception:
        get_logger().exception("Fatal FileMover application error.")
        return 1
    finally:
        if _APP is not None and _APP.running:
            _APP.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
