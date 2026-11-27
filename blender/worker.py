#!/usr/bin/env python3
"""RenderDesk Blender worker. Job bundles are data only; job-supplied commands are never run."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
import traceback
import zlib
from pathlib import Path
from v12_support import ActiveJobMarkers, OSFileLock, StreamingBackup, TelemetrySampler, atomic_write_bytes, durable_finalize, durable_write_json, file_sha256, flush_file, orphan_child_decision, process_identity, recovery_first_job

WORKER_VERSION = "1.2-candidate"


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class Worker:
    def __init__(self, config_path: Path):
        self.config_path = config_path.resolve()
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.local = Path(self.config["local_workspace"]).expanduser().resolve()
        self.drive = Path(self.config["drive_root"]).expanduser()
        self.blender = Path(self.config["blender_executable"]).expanduser()
        self.ffmpeg = Path(self.config["ffmpeg_executable"]).expanduser()
        self.ffprobe = Path(self.config["ffprobe_executable"]).expanduser()
        self.helper = Path(__file__).with_name("blender_render.py").resolve()
        self.local.mkdir(parents=True, exist_ok=True)
        for name in ("jobs", "status", "results", "logs"):
            (self.local / name).mkdir(exist_ok=True)
        self.lock_path = self.local / "worker.lock"
        self.lock = OSFileLock(self.lock_path)
        self.markers = ActiveJobMarkers(self.local / "ACTIVE.json", self.drive / "status" / "ACTIVE.json")
        self.telemetry = TelemetrySampler(self.config.get("telemetry_interval_seconds", 15), self.config.get("nvidia_smi_executable"),
                                          self.config.get("gpu_device_name_contains"))
        self.uploader = None
        self.active_marker = None
        self._stream_enqueued_frames = set()
        self._active_job_identity = None
        self.stop = False

    def write_json(self, path: Path, value: dict) -> None:
        durable_write_json(path, value)

    def best_effort_write(self, path: Path, value: dict) -> None:
        try:
            self.write_json(path, value)
        except OSError:
            # A lost Drive mount must never be reported as a successful remote sync.
            pass

    def sync_log(self, job_id: str) -> None:
        source = self.local / "logs" / f"{job_id}.log"
        if source.is_file():
            try:
                target = self.drive / "logs" / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            except OSError:
                pass

    def copy_to_drive(self, source: Path, destination: Path, expected_sha256: str, job: dict, stage: str) -> bool:
        """Retry a Drive mount outage while preserving the verified local source."""
        partial = destination.with_name(destination.name + ".partial")
        retry_seconds = max(5, int(self.config.get("drive_retry_seconds", 20)))
        while not self.stop:
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    if sha256(destination) != expected_sha256:
                        raise FileExistsError(f"finalized Drive output conflict while {stage}; existing file preserved")
                    return True
                partial.unlink(missing_ok=True)
                shutil.copy2(source, partial)
                copied_hash = sha256(partial)
                if copied_hash != expected_sha256:
                    partial.unlink(missing_ok=True)
                    raise RuntimeError(f"Drive copy hash mismatch while {stage}")
                flush_file(partial)
                durable_finalize(partial, destination, expected_sha256)
                return True
            except OSError as exc:
                if isinstance(exc, FileExistsError):
                    raise
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass
                job.update(state="syncing_to_drive", current_stage=f"Drive unavailable during {stage}; local data retained; retrying", error_message=None)
                self.publish(job)
                self.heartbeat("drive_unavailable", job.get("job_id"), job["current_stage"] + f" ({type(exc).__name__})")
                time.sleep(retry_seconds)
        return False

    def heartbeat(self, state: str = "idle", job_id: str | None = None, current_stage: str | None = None,
                  child_process: dict | None = None) -> None:
        value = {"worker": "renderdesk-blender", "worker_version": WORKER_VERSION, "state": state, "job_id": job_id,
                 "current_stage": current_stage, "child_process": child_process,
                 "last_update_utc": utc_now(), "pid": os.getpid(), "gpu_telemetry": self.telemetry.snapshot(),
                 "active_job": self.active_marker, "streaming_backup": self.uploader.snapshot() if self.uploader else None}
        self.write_json(self.local / "status" / "heartbeat.json", value)
        self.best_effort_write(self.drive / "status" / "heartbeat.json", value)

    def publish(self, job: dict) -> None:
        job["last_update_utc"] = utc_now()
        if self.uploader:
            verified_path = self.drive / "results" / job["job_id"] / "streaming_checkpoints" / "v1" / "remote_verified_manifest_v1.json"
            if verified_path.is_file():
                try:
                    self.uploader.update_verified(verified_path)
                except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                    job["remote_checkpoint_verification_error"] = f"{type(exc).__name__}: {exc}"
            job["streaming_backup"] = self.uploader.snapshot()
        self.write_json(self.local / "status" / f"{job['job_id']}.json", job)
        self.best_effort_write(self.drive / "status" / f"{job['job_id']}.json", job)
        self.sync_log(job["job_id"])

    def run_child(self, command: list[str], log, job: dict, stage: str) -> int:
        started = utc_now()
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        identity = process_identity(process.pid) or {}
        child = {"name": Path(command[0]).name, "image": identity.get("image", str(Path(command[0]).resolve()).casefold()),
                 "pid": process.pid, "state": "running", "started_utc": started, "create_time": identity.get("create_time"),
                 "identity_status": identity.get("identity_status", "unavailable"), "command_sha256": hashlib.sha256("\0".join(command).encode()).hexdigest()}
        job["child_process"] = child
        job["current_stage"] = stage
        self.publish(job)
        interval = max(5, int(self.config.get("heartbeat_interval_seconds", 15)))
        next_beat = time.monotonic() + interval
        try:
            while process.poll() is None:
                if Path(command[0]).name.casefold() == self.blender.name.casefold() and command[-1].lower().endswith(".json"):
                    self.collect_batch_progress(Path(command[-1]), job)
                now = time.monotonic()
                if now >= next_beat:
                    self.heartbeat(job.get("state", "running"), job.get("job_id"), stage, child.copy())
                    self.publish(job)
                    next_beat = now + interval
                time.sleep(min(1, max(0.1, next_beat - time.monotonic())))
            return_code = process.wait()
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
        child.update(state="exited", exit_code=return_code, ended_utc=utc_now())
        self.publish(job)
        self.heartbeat(job.get("state", "running"), job.get("job_id"), job.get("current_stage", stage), child.copy())
        return return_code

    def wait_for_orphan_child(self, child: dict | None, job: dict):
        if not child or child.get("state") != "running" or not child.get("pid"):
            return
        next_beat = 0.0
        while True:
            decision = orphan_child_decision(child, process_identity)
            if decision["state"] in ("exited", "pid_reused_or_identity_conflict"):
                if decision["state"] == "pid_reused_or_identity_conflict":
                    job["orphan_pid_reuse_evidence"] = decision
                return
            state = "orphan_child_running" if decision["state"] == "matching_orphan_running" else "orphan_child_unconfirmed"
            if time.monotonic() >= next_beat:
                self.heartbeat(state, job.get("job_id"), "Waiting without killing/restarting prior Blender/FFmpeg child", child.copy())
                self.publish(job)
                next_beat = time.monotonic() + max(5, int(self.config.get("heartbeat_interval_seconds", 15)))
            time.sleep(1)

    def acquire_lock(self) -> None:
        self.lock.acquire()

    def queue_jobs(self) -> list[Path]:
        inbox = self.drive / "jobs"
        if not inbox.is_dir():
            return []
        jobs = [p for p in inbox.iterdir() if p.is_dir() and (p / "READY").is_file()]
        jobs.sort(key=lambda p: ((p / "READY").stat().st_mtime_ns, p.name))
        active, conflict = recovery_first_job(self.markers, jobs)
        if conflict:
            marker, _ = self.markers.reconcile()
            local_bundle = self.local / "jobs" / str((marker or {}).get("job_id", "")) / "bundle"
            if "missing from Drive queue" in conflict and (local_bundle / "READY").is_file():
                return [local_bundle]
            self.heartbeat("recovery_conflict", current_stage=conflict)
            return []
        return ([active] + [p for p in jobs if p != active]) if active else jobs

    def local_recovery_jobs(self) -> list[Path]:
        marker, conflict = self.markers.reconcile()
        if conflict:
            self.heartbeat("recovery_conflict", current_stage=conflict)
            return []
        if marker and marker.get("state") not in ("completed_acknowledged", "retired"):
            bundle = self.local / "jobs" / marker["job_id"] / "bundle"
            if (bundle / "READY").is_file():
                return [bundle]
            self.heartbeat("drive_unavailable", current_stage=f"Drive unavailable and no local recovery bundle for active job {marker['job_id']}")
        return []

    @staticmethod
    def bundle_digest(bundle: Path) -> str:
        h = hashlib.sha256()
        for item in sorted((p for p in bundle.rglob("*") if p.is_file()), key=lambda p: p.relative_to(bundle).as_posix()):
            relative = item.relative_to(bundle).as_posix().encode()
            h.update(len(relative).to_bytes(4, "big")); h.update(relative); h.update(bytes.fromhex(sha256(item)))
        return h.hexdigest()

    def set_active(self, job: dict, bundle: Path, state: str):
        job_settings = {k: job[k] for k in ("job_id", "version", "project_file", "frame_start", "frame_end", "fps", "resolution_x", "resolution_y", "output_mode", "asset_directories", "crf") if k in job}
        settings = {"job": job_settings, "renderer_policy": {"prefer_gpu": bool(self.config.get("prefer_gpu", True)),
                    "gpu_backends": self.config.get("gpu_backends", ["OPTIX", "CUDA"]),
                    "gpu_device_name_contains": self.config.get("gpu_device_name_contains"),
                    "render_batch_size": self.config.get("render_batch_size", 4),
                    "stream_max_unbacked_frames": self.config.get("stream_max_unbacked_frames", 8)}}
        if not self._active_job_identity or self._active_job_identity.get("job_id") != job["job_id"]:
            self._active_job_identity = {"job_id": job["job_id"], "bundle_sha256": self.bundle_digest(bundle),
                                         "settings_sha256": hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()}
        candidate = {"schema": "renderbridge.active-job.v1", "job_id": job["job_id"],
                     "bundle_sha256": self._active_job_identity["bundle_sha256"],
                     "settings_sha256": self._active_job_identity["settings_sha256"],
                     "settings": settings, "checkpoint_generation": int(job.get("checkpoint_generation", 0)), "state": state,
                     "worker_version": WORKER_VERSION}
        existing, conflict = self.markers.reconcile()
        if conflict:
            raise RuntimeError(conflict)
        if existing and existing.get("job_id") == candidate["job_id"] and any(existing.get(k) != candidate.get(k) for k in ("bundle_sha256", "settings_sha256")):
            raise RuntimeError("active-job marker identity conflict; preserving local and Drive evidence")
        if existing and existing.get("job_id") not in (candidate["job_id"], None) and existing.get("state") not in ("completed_acknowledged", "retired"):
            raise RuntimeError(f"active job {existing.get('job_id')} is unresolved; refusing to replace recovery marker")
        candidate["generation"] = int((existing or {}).get("generation", 0))
        candidate["checkpoint_generation"] = max(int(candidate.get("checkpoint_generation", 0)), int((existing or {}).get("checkpoint_generation", 0)))
        job["checkpoint_generation"] = candidate["checkpoint_generation"]
        candidate = self.markers.publish(candidate)
        self.active_marker = {k: candidate[k] for k in ("job_id", "state", "generation", "checkpoint_generation")}
        job["active_job_marker"] = dict(self.active_marker)
        return candidate

    def reserve_upload_slots(self, count: int, job: dict):
        last_update = 0.0
        while True:
            try:
                self.uploader.reserve(count, timeout=1)
                return
            except TimeoutError:
                job["current_stage"] = "stream backup backpressure: waiting for bounded upload slots"
                job["streaming_backup"] = self.uploader.snapshot()
                if time.monotonic() - last_update >= max(5, int(self.config.get("heartbeat_interval_seconds", 15))):
                    self.publish(job)
                    self.heartbeat("streaming_backpressure", job["job_id"], job["current_stage"])
                    last_update = time.monotonic()
                time.sleep(1)

    def enqueue_checkpoint(self, frame: int, path: Path, job: dict, reserved=False):
        if frame in self._stream_enqueued_frames:
            return
        while True:
            try:
                self.uploader.enqueue(frame, path, job["resolution_x"], job["resolution_y"], reserved=reserved)
                self._stream_enqueued_frames.add(frame)
                return
            except TimeoutError:
                job["current_stage"] = "stream backup backpressure: local checkpoint retained; waiting for upload capacity"
                job["streaming_backup"] = self.uploader.snapshot()
                self.publish(job)
                self.heartbeat("streaming_backpressure", job["job_id"], job["current_stage"])
                time.sleep(1)

    def flush_uploads(self, job: dict):
        if not self.uploader:
            return
        last_beat = 0.0
        while True:
            try:
                self.uploader.flush(timeout=0.25)
                return
            except TimeoutError:
                job["state"] = "syncing_to_drive"
                job["current_stage"] = "waiting for bounded streaming checkpoint backlog to sync to Drive mount"
                if time.monotonic() - last_beat >= max(5, int(self.config.get("heartbeat_interval_seconds", 15))):
                    self.publish(job)
                    self.heartbeat("syncing_to_drive", job["job_id"], job["current_stage"])
                    last_beat = time.monotonic()

    def collect_batch_progress(self, settings_path: Path, job: dict):
        try:
            settings = json.loads(Path(settings_path).read_text(encoding="utf-8"))
            progress_path = settings.get("progress_path")
            if settings.get("action") != "render_batch" or not progress_path or not Path(progress_path).is_file():
                return
            progress = json.loads(Path(progress_path).read_text(encoding="utf-8"))
            if progress.get("schema") != "renderbridge.batch-progress.v1" or progress.get("job_id") != job["job_id"]:
                raise RuntimeError("trusted Blender batch progress identity conflict")
            for record in progress.get("frames", []):
                frame = int(record["frame"])
                target = self.frame_path(Path(settings["frames"][0]["final_output"]).parent, job["job_id"], frame)
                if frame in self._stream_enqueued_frames:
                    continue
                if (target.name != record.get("filename") or not target.is_file() or
                        not self.validate_png(target, job["resolution_x"], job["resolution_y"]) or
                        sha256(target) != record.get("sha256") or target.stat().st_size != int(record.get("bytes", -1))):
                    raise RuntimeError(f"batch progress does not match durable local frame {frame}")
                flush_file(target)
                self.enqueue_checkpoint(frame, target, job, reserved=True)
                job["checkpoint_generation"] = int(job.get("checkpoint_generation", 0)) + 1
                self.set_active(job, Path(job["_bundle_root"]), "rendering")
                job["frames_completed"] = int(job.get("frames_completed", 0)) + 1
                job["progress_percent"] = round(job["frames_completed"] * 100 / job["frames_total"], 2)
                job["current_stage"] = f"locally finalized; streaming backup queued for frame {frame}/{job['frame_end']}"
                self.publish(job)
        except Exception as exc:
            job["batch_progress_error"] = f"{type(exc).__name__}: {exc}"

    @staticmethod
    def validate_job(folder: Path) -> tuple[dict, Path]:
        manifest_path = folder / "job.json"
        if not manifest_path.is_file():
            raise ValueError("READY folder is missing job.json")
        job = json.loads(manifest_path.read_text(encoding="utf-8"))
        required = ("job_id", "channel", "version", "project_file", "frame_start", "frame_end", "fps", "resolution_x", "resolution_y")
        missing = [key for key in required if key not in job]
        if missing:
            raise ValueError("job.json is missing: " + ", ".join(missing))
        for key in ("job_id", "channel", "version", "project_file"):
            if not isinstance(job[key], str) or not job[key].strip():
                raise ValueError(f"{key} must be a non-empty string")
        job_id = job["job_id"].replace("-", "_")
        if not job_id.replace("_", "").isalnum():
            raise ValueError("job_id may contain only letters, digits, underscores and hyphens")
        job["job_id"] = job_id
        if folder.name != job["job_id"] and folder.name.replace("-", "_") != job_id:
            raise ValueError("job folder name must match job_id")
        start, end = int(job["frame_start"]), int(job["frame_end"])
        fps, width, height = int(job["fps"]), int(job["resolution_x"]), int(job["resolution_y"])
        if not (1 <= start <= end <= 1000000):
            raise ValueError("frame range must satisfy 1 <= frame_start <= frame_end <= 1000000")
        if not (1 <= fps <= 240 and 16 <= width <= 16384 and 16 <= height <= 16384 and width % 2 == 0 and height % 2 == 0):
            raise ValueError("FPS or output resolution is unsupported; H.264 output requires even dimensions")
        job["frame_start"], job["frame_end"] = start, end
        job["fps"], job["resolution_x"], job["resolution_y"] = fps, width, height
        protocol_version = str(job.get("protocol_version", "1.0"))
        if protocol_version not in {"1.0", "1.1", "1.2"}:
            raise ValueError("protocol_version must be 1.0, 1.1 or 1.2")
        output_mode = str(job.get("output_mode", "preview_mp4"))
        if output_mode not in {"preview_mp4", "lossless_frames", "both"}:
            raise ValueError("output_mode must be preview_mp4, lossless_frames, or both")
        if output_mode != "preview_mp4" and protocol_version not in {"1.1", "1.2"}:
            raise ValueError("lossless frame export requires protocol_version 1.1 or 1.2")
        job["protocol_version"] = protocol_version
        job["output_mode"] = output_mode
        source = (folder / job["project_file"]).resolve()
        if folder.resolve() not in source.parents or source.suffix.lower() != ".blend" or not source.is_file():
            raise ValueError("project_file must name an existing .blend inside this job bundle")
        directories = job.get("asset_directories", [])
        if not isinstance(directories, list) or any(not isinstance(item, str) for item in directories):
            raise ValueError("asset_directories must be a list of bundle-relative directory names")
        for item in directories:
            asset_dir = (folder / item).resolve()
            if folder.resolve() not in asset_dir.parents or not asset_dir.is_dir():
                raise ValueError(f"asset directory must exist inside the bundle: {item}")
        return job, source

    def copy_bundle(self, folder: Path, job_id: str) -> tuple[Path, Path]:
        destination = self.local / "jobs" / job_id
        bundle = destination / "bundle"
        if bundle.is_dir() and folder.is_dir() and folder.resolve() != bundle.resolve():
            drive_hash = self.bundle_digest(folder)
            local_hash = self.bundle_digest(bundle)
            if drive_hash != local_hash:
                raise RuntimeError("immutable bundle identity conflict between Drive READY bundle and local recovery copy; preserving both")
        if not bundle.is_dir():
            part = destination / "bundle.partial"
            if part.exists():
                shutil.rmtree(part)
            shutil.copytree(folder, part)
            os.replace(part, bundle)
        return destination, bundle

    def missing_space_check(self, job: dict, expected_frames: int) -> None:
        minimum = float(self.config.get("minimum_free_space_gb", 10))
        free_gb = shutil.disk_usage(self.local).free / (1024 ** 3)
        # Reserve twice the uncompressed RGBA frame size with a 1 GiB floor.
        bytes_per_frame = job["resolution_x"] * job["resolution_y"] * 4 * 2
        required_gb = max(1.0, expected_frames * bytes_per_frame / (1024 ** 3))
        if free_gb < max(minimum, required_gb):
            raise RuntimeError(f"Insufficient free disk space: {free_gb:.1f} GiB available; need at least {max(minimum, required_gb):.1f} GiB")

    def frame_path(self, frames_dir: Path, job_id: str, frame: int) -> Path:
        return frames_dir / f"{job_id}_{frame:04d}.png"

    def read_finalized_lossless_manifest(self, path: Path, job: dict, frames_dir: Path) -> tuple[bytes, dict]:
        """Read an existing final manifest verbatim and verify every record against local checkpoints."""
        try:
            raw = path.read_bytes()
            manifest = json.loads(raw.decode("utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"finalized lossless manifest is unreadable; preserving it: {type(exc).__name__}") from exc
        if not isinstance(manifest, dict):
            raise RuntimeError("finalized lossless manifest is not a JSON object; preserving it")
        expected_header = {
            "protocol_version": "1.1", "job_id": job["job_id"], "output_type": "lossless_frames",
            "format": "PNG", "frame_start": int(job["frame_start"]), "frame_end": int(job["frame_end"]),
            "frame_count": int(job["frame_end"]) - int(job["frame_start"]) + 1,
            "fps": int(job["fps"]), "resolution_x": int(job["resolution_x"]),
            "resolution_y": int(job["resolution_y"]),
        }
        for key, expected in expected_header.items():
            if manifest.get(key) != expected:
                raise RuntimeError(f"finalized lossless manifest identity/metadata mismatch at {key}; preserving it")
        records = manifest.get("frames")
        if not isinstance(records, list) or len(records) != expected_header["frame_count"]:
            raise RuntimeError("finalized lossless manifest frame list is incomplete; preserving it")
        for offset, frame in enumerate(range(expected_header["frame_start"], expected_header["frame_end"] + 1)):
            record = records[offset]
            if not isinstance(record, dict) or record.get("frame") != frame:
                raise RuntimeError(f"finalized lossless manifest frame order/identity mismatch at frame {frame}; preserving it")
            filename = f"{job['job_id']}_{frame:06d}.png"
            if record.get("filename") != filename:
                raise RuntimeError(f"finalized lossless manifest filename mismatch at frame {frame}; preserving it")
            checkpoint = self.frame_path(frames_dir, job["job_id"], frame)
            if not self.validate_png(checkpoint, int(job["resolution_x"]), int(job["resolution_y"])):
                raise RuntimeError(f"finalized lossless checkpoint missing/corrupt at frame {frame}; preserving manifest")
            expected_record = {"frame": frame, "filename": filename, "bytes": checkpoint.stat().st_size,
                               "sha256": sha256(checkpoint), "width": int(job["resolution_x"]),
                               "height": int(job["resolution_y"])}
            if any(record.get(key) != value for key, value in expected_record.items()):
                raise RuntimeError(f"finalized lossless manifest checkpoint record mismatch at frame {frame}; preserving it")
        return raw, manifest

    def recover_remote_checkpoints(self, job: dict, frames_dir: Path, log):
        frames_dir.mkdir(parents=True, exist_ok=True)
        manifest = self.drive / "results" / job["job_id"] / "streaming_checkpoints" / "v1" / "remote_verified_manifest_v1.json"
        if not manifest.is_file():
            return []
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if (data.get("schema") != "renderbridge.remote-verified-checkpoints.v1" or data.get("job_id") != job["job_id"]
                or data.get("verified") is not True or not data.get("verified_utc")):
            raise RuntimeError("remote verified checkpoint manifest identity/schema conflict")
        recovered = []
        remote_frames = self.drive / "results" / job["job_id"] / "streaming_checkpoints" / "v1" / "frames"
        for record in data.get("frames", []):
            frame = int(record["frame"])
            if not job["frame_start"] <= frame <= job["frame_end"]:
                raise RuntimeError(f"remote verified checkpoint frame {frame} lies outside requested range")
            filename = f"{job['job_id']}_{frame:06d}.png"
            if record.get("filename") != filename or not record.get("remote_file_id"):
                raise RuntimeError(f"remote verification metadata invalid for frame {frame}")
            source = remote_frames / filename
            target = self.frame_path(frames_dir, job["job_id"], frame)
            if not source.is_file() or sha256(source) != record.get("sha256") or source.stat().st_size != int(record.get("bytes", -1)):
                raise RuntimeError(f"verified remote checkpoint unavailable or changed for frame {frame}")
            if not self.validate_png(source, job["resolution_x"], job["resolution_y"]):
                raise RuntimeError(f"verified remote checkpoint PNG invalid for frame {frame}")
            if target.exists():
                if sha256(target) != record["sha256"]:
                    raise RuntimeError(f"local/remote checkpoint conflict for frame {frame}; evidence preserved")
                continue
            temporary = target.with_name(target.stem + ".recovery.partial.png")
            shutil.copy2(source, temporary)
            if sha256(temporary) != record["sha256"]:
                raise RuntimeError(f"remote checkpoint recovery copy hash mismatch for frame {frame}")
            durable_finalize(temporary, target, record["sha256"])
            recovered.append(frame)
            log.write(f"[{utc_now()}] Recovered independently verified remote checkpoint frame {frame}.\n")
        return recovered

    @staticmethod
    def validate_png(path: Path, expected_width: int, expected_height: int) -> bool:
        """Validate PNG signature, chunk lengths/CRCs, dimensions, IDAT and terminal IEND."""
        try:
            with path.open("rb") as stream:
                if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                    return False
                width = height = 0
                saw_ihdr = saw_idat = saw_iend = False
                while True:
                    header = stream.read(8)
                    if len(header) != 8:
                        return False
                    length, kind = struct.unpack(">I4s", header)
                    if length > 2**31:
                        return False
                    if not saw_ihdr and (kind != b"IHDR" or length != 13):
                        return False
                    crc = zlib.crc32(kind)
                    remaining = length
                    ihdr = bytearray()
                    while remaining:
                        block = stream.read(min(1024 * 1024, remaining))
                        if not block:
                            return False
                        crc = zlib.crc32(block, crc)
                        if kind == b"IHDR":
                            ihdr.extend(block)
                        remaining -= len(block)
                    stored_crc = stream.read(4)
                    if len(stored_crc) != 4 or struct.unpack(">I", stored_crc)[0] != (crc & 0xFFFFFFFF):
                        return False
                    if kind == b"IHDR":
                        width, height = struct.unpack(">II", ihdr[:8])
                        saw_ihdr = True
                    elif kind == b"IDAT":
                        saw_idat = True
                    elif kind == b"IEND":
                        if length != 0 or not saw_idat:
                            return False
                        saw_iend = True
                        break
                return (saw_ihdr and saw_idat and saw_iend and width == expected_width and
                        height == expected_height and stream.read(1) == b"")
        except (OSError, ValueError, struct.error):
            return False

    def render(self, job: dict, source: Path, project_dir: Path, log) -> Path:
        first, last = job["frame_start"], job["frame_end"]
        frames_dir = project_dir / "frames"
        frames_dir.mkdir(exist_ok=True)
        settings_path = project_dir / "render_settings_v12.json"
        batch_size = max(1, min(8, int(self.config.get("render_batch_size", 4))))
        unbacked_limit = max(batch_size, int(self.config.get("stream_max_unbacked_frames", batch_size * 2)))
        if self.uploader is None:
            self.uploader = StreamingBackup(job["job_id"], self.drive, self.local / "status" / f"{job['job_id']}.streaming_checkpoint_manifest_v1.json",
                                            queue_limit=unbacked_limit, retry_seconds=max(1, int(self.config.get("drive_retry_seconds", 20))),
                                            available=lambda: self.drive.is_dir())
            self.uploader.start()
            self._stream_enqueued_frames.clear()
        elif self.uploader.job_id != job["job_id"]:
            self.uploader.flush(timeout=None)
            self.uploader.stop()
            self.uploader = StreamingBackup(job["job_id"], self.drive, self.local / "status" / f"{job['job_id']}.streaming_checkpoint_manifest_v1.json",
                                            queue_limit=unbacked_limit, retry_seconds=max(1, int(self.config.get("drive_retry_seconds", 20))),
                                            available=lambda: self.drive.is_dir())
            self.uploader.start()
            self._stream_enqueued_frames.clear()
        job["frames_total"] = last - first + 1
        self.recover_remote_checkpoints(job, frames_dir, log)
        valid_frames = [frame for frame in range(first, last + 1)
                        if self.validate_png(self.frame_path(frames_dir, job["job_id"], frame), job["resolution_x"], job["resolution_y"])]
        job["checkpoint_generation"] = max(int(job.get("checkpoint_generation", 0)), len(valid_frames))
        self.set_active(job, Path(job["_bundle_root"]), "rendering")
        # Adopt and stream all valid prior checkpoints; retries are idempotent at the Drive path.
        for frame in valid_frames:
            self.enqueue_checkpoint(frame, self.frame_path(frames_dir, job["job_id"], frame), job)
        done = len(valid_frames)
        job.update(state="rendering", current_stage="rendering frames", error_message=None)
        job["frames_completed"] = done
        job["progress_percent"] = round(done * 100 / job["frames_total"], 2)
        self.publish(job)
        base = {"width": job["resolution_x"], "height": job["resolution_y"], "fps": job["fps"],
                "device": "GPU" if self.config.get("prefer_gpu", True) else "CPU",
                "gpu_backends": self.config.get("gpu_backends", ["OPTIX", "CUDA"]),
                "gpu_device_name_contains": self.config.get("gpu_device_name_contains", "NVIDIA GeForce RTX 3050"),
                "bundle_root": job["_bundle_root"],
                "asset_roots": [str((Path(job["_bundle_root"]) / item).resolve()) for item in job.get("asset_directories", [])]}
        todo = [f for f in range(first, last + 1) if f not in valid_frames]
        for offset in range(0, len(todo), batch_size):
            batch = todo[offset:offset + batch_size]
            # Reserve capacity before rendering so a Drive outage cannot exceed the declared local-only window.
            self.reserve_upload_slots(len(batch), job)
            frames = []
            for frame in batch:
                target = self.frame_path(frames_dir, job["job_id"], frame)
                temporary = target.with_name(target.stem + ".partial" + target.suffix)
                temporary.unlink(missing_ok=True)
                frames.append({"frame": frame, "temporary_output": str(temporary), "final_output": str(target),
                               "report_path": str(project_dir / f"device_frame_{frame:06d}.json")})
            progress_path = project_dir / f"batch_progress_{batch[0]:06d}_{batch[-1]:06d}.json"
            progress_path.unlink(missing_ok=True)
            settings = {**base, "action": "render_batch", "job_id": job["job_id"], "frames": frames,
                        "progress_path": str(progress_path),
                        "report_path": str(project_dir / "device_batch_report.json")}
            self.write_json(settings_path, settings)
            command = [str(self.blender), "--background", str(source), "--disable-autoexec", "--python-exit-code", "17", "--python", str(self.helper), "--", str(settings_path)]
            result = self.run_child(command, log, job, f"rendering batch {batch[0]}-{batch[-1]} of {last}")
            failed = []
            for frame, item in zip(batch, frames):
                target, temporary = Path(item["final_output"]), Path(item["temporary_output"])
                if self.validate_png(target, job["resolution_x"], job["resolution_y"]):
                    try:
                        report = json.loads(Path(item["report_path"]).read_text(encoding="utf-8"))
                        job["runtime"] = {"blender_version": report.get("blender_version"), "render_engine": report.get("render_engine")}
                        job["render_device"] = {"backend": report.get("backend"), "name": report.get("device_name"), "type": report.get("device_type")}
                    except (OSError, json.JSONDecodeError):
                        pass
                    flush_file(target)
                    continue
                temporary.unlink(missing_ok=True)
                failed.append((frame, target, temporary, item["report_path"]))
            if result != 0 or failed:
                log.write(f"\nBlender batch returned exit={result}; finalized frames retained; retrying only unfinished frames.\n")
                for frame, target, temporary, report_path in failed:
                    if base["device"] != "GPU":
                        raise RuntimeError(f"Blender batch failed for frame {frame}; exit={result}")
                    cpu_settings = {**base, "action": "render", "frame": frame, "output": str(temporary),
                                    "report_path": str(report_path)}
                    self.write_json(settings_path, cpu_settings)
                    cpu_code = self.run_child(command, log, job, f"CPU fallback frame {frame}/{last} after GPU batch error")
                    if cpu_code != 0 or not self.validate_png(temporary, job["resolution_x"], job["resolution_y"]):
                        raise RuntimeError(f"Blender GPU batch and CPU fallback failed for frame {frame}; batch_exit={result}; cpu_exit={cpu_code}")
                    flush_file(temporary)
                    durable_finalize(temporary, target)
                    try:
                        error_tail = "\n".join(Path(log.name).read_text(encoding="utf-8", errors="replace").splitlines()[-10:])[:1800]
                    except OSError:
                        error_tail = f"GPU batch exit {result}; see render log"
                    job["fallback_decisions"] = [*job.get("fallback_decisions", []), {"frame": frame, "from": "GPU", "to": "CPU",
                                                    "reason": f"batch exit {result}", "error_tail": error_tail}]
                    try:
                        report = json.loads(Path(report_path).read_text(encoding="utf-8"))
                        job["render_device"] = {"backend": report.get("backend"), "name": report.get("device_name"), "type": report.get("device_type")}
                    except (OSError, json.JSONDecodeError):
                        job["render_device"] = {"backend": "CPU", "name": "CPU", "type": "CPU"}
            for frame in batch:
                target = self.frame_path(frames_dir, job["job_id"], frame)
                if not self.validate_png(target, job["resolution_x"], job["resolution_y"]):
                    raise RuntimeError(f"Frame {frame} missing/corrupt after persistent Blender batch")
                flush_file(target)
                if frame not in self._stream_enqueued_frames:
                    self.enqueue_checkpoint(frame, target, job, reserved=True)
                    job["checkpoint_generation"] = int(job.get("checkpoint_generation", 0)) + 1
                    self.set_active(job, Path(job["_bundle_root"]), "rendering")
                    job["frames_completed"] = int(job.get("frames_completed", 0)) + 1
                    job["progress_percent"] = round(job["frames_completed"] * 100 / job["frames_total"], 2)
                    job["current_stage"] = f"locally finalized; streaming backup queued for frame {frame}/{last}"
                    self.publish(job)
                    self.heartbeat("rendering", job["job_id"], job["current_stage"])
        return frames_dir

    def encode_preview(self, job: dict, frames_dir: Path, log) -> Path:
        job.update(state="encoding", current_stage="encoding preview MP4")
        self.publish(job)
        mp4 = self.local / "results" / f"{job['job_id']}.mp4"
        first = job["frame_start"]
        crf = int(job.get("crf", 18))
        if not 0 <= crf <= 51:
            raise ValueError("crf must be between 0 and 51")
        command = [str(self.ffmpeg), "-y", "-framerate", str(job["fps"]), "-start_number", str(first), "-i", str(frames_dir / f"{job['job_id']}_%04d.png"),
                   "-frames:v", str(job["frames_total"]), "-c:v", "libx264", "-crf", str(crf), "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4)]
        return_code = self.run_child(command, log, job, "encoding preview MP4")
        if return_code != 0:
            raise RuntimeError(f"FFmpeg failed, exit={return_code}")
        probe = json.loads(subprocess.check_output([str(self.ffprobe), "-v", "error", "-show_entries", "format=duration:stream=width,height,r_frame_rate,codec_name", "-of", "json", str(mp4)], text=True))
        streams = probe.get("streams", [])
        duration = float(probe.get("format", {}).get("duration", 0))
        if not mp4.is_file() or mp4.stat().st_size < 1024 or not streams or duration <= 0:
            raise RuntimeError("Encoded MP4 failed integrity/duration validation")
        info = streams[0]
        if int(info.get("width", 0)) != job["resolution_x"] or int(info.get("height", 0)) != job["resolution_y"]:
            raise RuntimeError(f"Output resolution mismatch: {info.get('width')}x{info.get('height')}")
        expected_duration = job["frames_total"] / job["fps"]
        if abs(duration - expected_duration) > max(0.12, 2 / job["fps"]):
            raise RuntimeError(f"Output duration mismatch: got {duration:.3f}s, expected about {expected_duration:.3f}s")
        job["media_info"] = {**info, "duration_seconds": round(duration, 3), "fps": job["fps"], "bytes": mp4.stat().st_size, "sha256": sha256(mp4)}
        return mp4

    def export_lossless_frames(self, job: dict, frames_dir: Path) -> tuple[Path, list[dict]]:
        job_id = job["job_id"]
        first, last = job["frame_start"], job["frame_end"]
        remote_frames = self.drive / "results" / job_id / "frames"
        local_result = self.local / "results" / job_id
        local_result.mkdir(parents=True, exist_ok=True)
        local_manifest = local_result / "frames_manifest.json"
        remote_manifest = remote_frames.parent / "frames_manifest.json"
        existing_manifest_bytes = None
        existing_manifest_data = None
        finalized_paths = [path for path in (local_manifest, remote_manifest) if path.is_file()]
        for path in finalized_paths:
            raw, parsed = self.read_finalized_lossless_manifest(path, job, frames_dir)
            if existing_manifest_bytes is not None and raw != existing_manifest_bytes:
                raise RuntimeError("local and Drive finalized lossless manifests differ; preserving both")
            existing_manifest_bytes, existing_manifest_data = raw, parsed
        entries = []
        job.update(state="exporting_frames", current_stage="exporting lossless PNG frames", output_type="lossless_frames")
        self.publish(job)
        for index, frame in enumerate(range(first, last + 1), start=1):
            source = self.frame_path(frames_dir, job_id, frame)
            if not self.validate_png(source, job["resolution_x"], job["resolution_y"]):
                raise RuntimeError(f"Frame {frame} checkpoint failed PNG validation before export")
            filename = f"{job_id}_{frame:06d}.png"
            target = remote_frames / filename
            source_hash = sha256(source)
            if not self.copy_to_drive(source, target, source_hash, job, f"exporting frame {frame}"):
                return remote_frames.parent / "frames_manifest.json", entries
            if not self.validate_png(target, job["resolution_x"], job["resolution_y"]):
                raise RuntimeError(f"Drive frame copy failed PNG validation for frame {frame}")
            entry = {"frame": frame, "filename": filename, "bytes": target.stat().st_size, "sha256": source_hash,
                     "width": job["resolution_x"], "height": job["resolution_y"]}
            entries.append(entry)
            job["exported_frames"] = index
            job["export_total_frames"] = last - first + 1
            job["current_stage"] = f"exported lossless frame {index}/{last - first + 1}"
            self.publish(job)
            self.heartbeat("exporting_frames", job_id, job["current_stage"])
        manifest = {"protocol_version": "1.1", "job_id": job_id, "output_type": "lossless_frames", "format": "PNG",
                    "frame_start": first, "frame_end": last, "frame_count": len(entries), "fps": job["fps"],
                    "resolution_x": job["resolution_x"], "resolution_y": job["resolution_y"], "frames": entries}
        if existing_manifest_bytes is not None:
            if existing_manifest_data != manifest:
                raise RuntimeError("finalized lossless manifest records changed during resume; preserving original bytes")
            if not local_manifest.exists():
                atomic_write_bytes(local_manifest, existing_manifest_bytes)
        else:
            self.write_json(local_manifest, manifest)
        if not self.copy_to_drive(local_manifest, remote_manifest, sha256(local_manifest), job, "finalizing frame manifest"):
            return remote_manifest, entries
        job["frame_manifest_path"] = str(remote_manifest)
        job["frame_manifest_sha256"] = sha256(remote_manifest)
        job["exported_frames"] = len(entries)
        job["current_stage"] = "lossless frame export manifest finalized"
        self.publish(job)
        return remote_manifest, entries

    def verify_ack(self, ack_path: Path, job: dict, mp4: Path | None) -> dict | None:
        if not ack_path.is_file():
            return None
        try:
            data = json.loads(ack_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if data.get("job_id") != job["job_id"] or data.get("verified") is not True:
            return None
        mode = job.get("output_mode", "preview_mp4")
        if data.get("output_type", "preview_mp4") != mode:
            return None
        if mode == "both":
            remote_ids = data.get("remote_file_ids")
            if not isinstance(remote_ids, dict) or not all(isinstance(remote_ids.get(key), str) and remote_ids[key].strip() for key in ("preview", "manifest")):
                return None
        elif not isinstance(data.get("remote_file_id"), str) or not data["remote_file_id"].strip():
            return None
        if mode in {"preview_mp4", "both"}:
            if mp4 is None or data.get("filename") != mp4.name or data.get("sha256") != sha256(mp4):
                return None
        if mode in {"lossless_frames", "both"}:
            try:
                frame_count = int(data.get("frame_count", -1))
            except (TypeError, ValueError):
                return None
            if (data.get("manifest_filename") != "frames_manifest.json" or
                    data.get("manifest_sha256") != job.get("frame_manifest_sha256") or
                    frame_count != int(job.get("export_total_frames", -2))):
                return None
        return data

    def process(self, folder: Path, once: bool = False) -> None:
        initial = {"job_id": folder.name.replace("-", "_"), "channel": "unknown", "version": "1", "worker_version": WORKER_VERSION, "state": "failed", "frames_completed": 0,
                   "frames_total": 0, "progress_percent": 0, "current_stage": "validating", "last_update_utc": utc_now(),
                   "error_message": None, "output_path": None, "upload_verification_state": "pending"}
        try:
            job, source = self.validate_job(folder)
            total = job["frame_end"] - job["frame_start"] + 1
            self.missing_space_check(job, total)
            destination, bundle = self.copy_bundle(folder, job["job_id"])
            project = bundle / job["project_file"]
            if not project.is_file():
                raise RuntimeError("Copied .blend project is missing")
            self.set_active(job, bundle, "validating")
            status_file = self.local / "status" / f"{job['job_id']}.json"
            previous = json.loads(status_file.read_text(encoding="utf-8")) if status_file.is_file() else {}
            for field in ("runtime", "render_device", "media_info"):
                if field in previous:
                    job[field] = previous[field]
            retry_id = None
            retry_file = folder / "RETRY.json"
            if retry_file.is_file():
                try:
                    retry_id = json.loads(retry_file.read_text(encoding="utf-8")).get("retry_id")
                except (OSError, json.JSONDecodeError):
                    retry_id = None
            continuing = previous.get("state") in ("validating", "rendering", "encoding", "exporting_frames", "awaiting_upload_verification")
            if retry_id and retry_id != previous.get("retry_id"):
                attempts = 1
            else:
                attempts = int(previous.get("attempts", 0)) + (0 if continuing else 1)
            output_mode = job.get("output_mode", "preview_mp4")
            resume_ack = previous.get("state") == "awaiting_upload_verification"
            job.update(state="validating", frames_total=total, frames_completed=0, progress_percent=0, current_stage="validating bundle",
                       last_update_utc=utc_now(), error_message=None, output_path=None, upload_verification_state="pending", attempts=attempts,
                       protocol_version=job.get("protocol_version", "1.0"), output_type=output_mode, worker_version=WORKER_VERSION,
                       total_attempts=int(previous.get("total_attempts", previous.get("attempts", 0))) + (0 if continuing else 1), retry_id=retry_id or previous.get("retry_id"))
            if resume_ack:
                job.update(state="awaiting_upload_verification", current_stage="resuming verification after restart",
                           output_path=previous.get("output_path"), output_sha256=previous.get("output_sha256"),
                           frame_manifest_sha256=previous.get("frame_manifest_sha256"),
                           export_total_frames=previous.get("export_total_frames", total),
                           exported_frames=previous.get("exported_frames", total))
            self.publish(job)
            job["_bundle_root"] = str(bundle.resolve())
            log_path = self.local / "logs" / f"{job['job_id']}.log"
            with log_path.open("a", encoding="utf-8", buffering=1) as log:
                log.write(f"\n[{utc_now()}] Attempt {attempts}; source bundle {folder}\n")
                if resume_ack:
                    frames_dir = destination / "frames"
                    frames_dir.mkdir(exist_ok=True)
                    self.recover_remote_checkpoints(job, frames_dir, log)
                    missing = [f for f in range(job["frame_start"], job["frame_end"] + 1)
                               if not self.validate_png(self.frame_path(frames_dir, job["job_id"], f), job["resolution_x"], job["resolution_y"])]
                    if missing and output_mode in {"lossless_frames", "both"}:
                        raise RuntimeError(f"awaiting-ack recovery is missing locally valid or independently verified remote frames: {missing[:20]}; refusing to rerender completed output")
                    for field in ("frame_manifest_sha256", "export_total_frames", "exported_frames", "output_sha256", "media_info"):
                        if field in previous:
                            job[field] = previous[field]
                    mp4 = None
                    if output_mode in {"preview_mp4", "both"}:
                        mp4 = self.local / "results" / f"{job['job_id']}.mp4"
                        if not mp4.is_file() or sha256(mp4) != previous.get("output_sha256"):
                            remote_preview = self.drive / "results" / mp4.name
                            if not remote_preview.is_file() or sha256(remote_preview) != previous.get("output_sha256"):
                                raise RuntimeError("awaiting-ack preview cannot be resumed: matching local/Drive preview is unavailable")
                            mp4.parent.mkdir(parents=True, exist_ok=True)
                            temp_preview = mp4.with_suffix(".recovery.partial.mp4")
                            shutil.copy2(remote_preview, temp_preview)
                            durable_finalize(temp_preview, mp4, previous.get("output_sha256"))
                    job.update(state="awaiting_upload_verification", frames_completed=total, progress_percent=100,
                               current_stage="resuming remote verification without rerendering", output_path=previous.get("output_path"),
                               output_sha256=previous.get("output_sha256"), frame_manifest_sha256=previous.get("frame_manifest_sha256"),
                               export_total_frames=previous.get("export_total_frames", total), upload_verification_state="pending")
                else:
                    self.wait_for_orphan_child(previous.get("child_process"), job)
                    check_path = destination / "validation_settings.json"
                    self.write_json(check_path, {"action": "validate", "bundle_root": str(bundle.resolve()),
                                                 "asset_roots": [str((bundle / item).resolve()) for item in job.get("asset_directories", [])]})
                    check_command = [str(self.blender), "--background", str(project), "--disable-autoexec", "--python-exit-code", "17", "--python", str(self.helper), "--", str(check_path)]
                    check_code = self.run_child(check_command, log, job, "validating project and assets")
                    if check_code != 0:
                        raise RuntimeError(f"Blender project/asset validation failed, exit={check_code}")
                    frames_dir = self.render(job, project, destination, log)
                    self.set_active(job, bundle, "encoding" if output_mode in {"preview_mp4", "both"} else "exporting_frames")
                    mp4 = self.encode_preview(job, frames_dir, log) if output_mode in {"preview_mp4", "both"} else None
                    if self.uploader:
                        self.flush_uploads(job)
            remote_mp4 = None
            remote_manifest = None
            if mp4 is not None:
                results = self.drive / "results"
                remote_mp4 = results / mp4.name
                if not self.copy_to_drive(mp4, remote_mp4, sha256(mp4), job, "copying preview MP4"):
                    return
            if output_mode in {"lossless_frames", "both"}:
                remote_manifest, _ = self.export_lossless_frames(job, frames_dir)
            if output_mode == "preview_mp4":
                output_path = str(remote_mp4)
            else:
                output_path = str(remote_manifest)
            job.update(state="awaiting_upload_verification", current_stage="waiting for Instinct remote verification", output_path=output_path,
                       preview_output_path=str(remote_mp4) if remote_mp4 else None, frame_manifest_path=str(remote_manifest) if remote_manifest else None,
                       output_type=output_mode, progress_percent=100, upload_verification_state="pending",
                       output_sha256=sha256(mp4) if mp4 else None)
            self.set_active(job, bundle, "awaiting_upload_verification")
            self.publish(job)
            ack = self.drive / "acknowledgements" / f"{job['job_id']}.json"
            if once:
                verification = self.verify_ack(ack, job, mp4)
                if verification:
                    job.update(state="completed", current_stage="Drive upload verified by Instinct", upload_verification_state="verified", acknowledgement=verification)
                    self.set_active(job, bundle, "completed_acknowledged")
                self.publish(job)
                if verification and self.uploader:
                    self.uploader.stop()
                    self.uploader = None
                return
            while not self.stop:
                verification = self.verify_ack(ack, job, mp4)
                if verification:
                    job.update(state="completed", current_stage="Drive upload verified by Instinct", upload_verification_state="verified", acknowledgement=verification)
                    self.set_active(job, bundle, "completed_acknowledged")
                    self.publish(job)
                    if self.uploader:
                        self.uploader.stop()
                        self.uploader = None
                    return
                self.publish(job)
                if self.drive.is_dir():
                    self.heartbeat("awaiting_upload_verification", job["job_id"], job["current_stage"])
                else:
                    self.heartbeat("drive_unavailable", job["job_id"], "Waiting for Drive mount before acknowledgement polling")
                time.sleep(int(self.config.get("poll_seconds", 20)))
        except Exception as exc:
            initial.update(job if "job" in locals() else {})
            previous_attempts = int(initial.get("attempts", 0))
            if previous_attempts == 0:
                previous_path = self.local / "status" / f"{initial['job_id'].replace('-', '_')}.json"
                try:
                    previous_attempts = int(json.loads(previous_path.read_text(encoding="utf-8")).get("attempts", 0))
                except (OSError, json.JSONDecodeError, ValueError):
                    pass
                initial["attempts"] = previous_attempts + 1
            initial.update(state="failed", current_stage="failed", error_message=f"{type(exc).__name__}: {exc}")
            try:
                with (self.local / "logs" / f"{initial['job_id']}.log").open("a", encoding="utf-8") as log:
                    log.write(f"\n[{utc_now()}] {traceback.format_exc()}\n")
            except OSError:
                pass
            self.publish(initial)

    def run(self, once: bool = False) -> None:
        self.acquire_lock()
        self.telemetry.start()
        try:
            while not self.stop:
                try:
                    if self.drive.is_dir():
                        self.heartbeat("idle")
                        jobs = self.queue_jobs()
                    else:
                        self.heartbeat("drive_unavailable", current_stage="Waiting for Google Drive mount")
                        jobs = self.local_recovery_jobs()
                except OSError:
                    self.heartbeat("drive_unavailable")
                    jobs = []
                for folder in jobs:
                    status_file = self.local / "status" / f"{folder.name.replace('-', '_')}.json"
                    if status_file.is_file():
                        try:
                            existing = json.loads(status_file.read_text(encoding="utf-8"))
                            if existing.get("state") == "completed":
                                continue
                            retry_file = folder / "RETRY.json"
                            retry_id = json.loads(retry_file.read_text(encoding="utf-8")).get("retry_id") if retry_file.is_file() else None
                            fresh_retry = retry_id and retry_id != existing.get("retry_id")
                            if existing.get("state") in ("completed", "failed") and int(existing.get("attempts", 0)) >= int(self.config.get("max_attempts", 3)) and not fresh_retry:
                                continue
                        except (OSError, json.JSONDecodeError, ValueError):
                            pass
                    self.process(folder, once=once)
                    active, conflict = self.markers.reconcile()
                    if conflict or (active and active.get("state") not in ("completed_acknowledged", "retired")):
                        break
                    if once:
                        return
                if once:
                    return
                time.sleep(int(self.config.get("poll_seconds", 20)))
        finally:
            self.telemetry.stop()
            self.lock.release()


def main() -> int:
    parser = argparse.ArgumentParser(description="RenderBridge single-job worker")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.json"))
    parser.add_argument("--once", action="store_true", help="scan once and exit")
    args = parser.parse_args()
    try:
        Worker(args.config).run(once=args.once)
    except Exception as exc:
        try:
            configured = json.loads(args.config.read_text(encoding="utf-8"))
            startup_log = Path(configured["local_workspace"]).expanduser().resolve() / "logs" / "worker-startup.log"
            startup_log.parent.mkdir(parents=True, exist_ok=True)
            with startup_log.open("a", encoding="utf-8") as stream:
                stream.write(f"[{utc_now()}] {type(exc).__name__}: {exc}\n")
        except Exception:
            pass
        print(f"RenderBridge startup error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
