"""Isolated RenderBridge 1.2 candidate primitives; no production paths assumed."""
from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def flush_file(path: Path) -> None:
    """Flush file content to the OS/device where supported (Windows FlushFileBuffers)."""
    path = Path(path)
    with path.open("r+b") as f:
        f.flush()
        os.fsync(f.fileno())
        if os.name == "nt":
            import msvcrt
            handle = msvcrt.get_osfhandle(f.fileno())
            if not ctypes.windll.kernel32.FlushFileBuffers(ctypes.c_void_p(handle)):
                raise OSError(ctypes.get_last_error(), "FlushFileBuffers failed", str(path))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if os.name == "nt":
                import msvcrt
                handle = msvcrt.get_osfhandle(f.fileno())
                if not ctypes.windll.kernel32.FlushFileBuffers(ctypes.c_void_p(handle)):
                    raise OSError(ctypes.get_last_error(), "FlushFileBuffers failed", str(tmp))
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def durable_finalize(temp_path: Path, final_path: Path, expected_sha256: str | None = None) -> str:
    """Flush, hash, then no-clobber finalize; same-content retries are idempotent."""
    temp_path, final_path = Path(temp_path), Path(final_path)
    flush_file(temp_path)
    digest = file_sha256(temp_path)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("temporary file checksum mismatch before finalization")
    final_path.parent.mkdir(parents=True, exist_ok=True)
    if final_path.exists():
        existing = file_sha256(final_path)
        if existing != digest:
            raise FileExistsError(f"finalized output conflict; preserving both files: {final_path}")
        temp_path.unlink(missing_ok=True)
        return digest
    try:
        os.replace(temp_path, final_path)
    except FileExistsError:
        if not final_path.is_file() or file_sha256(final_path) != digest:
            raise FileExistsError(f"finalized output conflict; preserving evidence: {final_path}")
        temp_path.unlink(missing_ok=True)
    # Windows does not expose a portable directory-fsync; the file barrier is explicit.
    return digest


def durable_write_json(path: Path, value: dict) -> None:
    atomic_write_bytes(Path(path), (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def plan_missing_frames(frame_start: int, frame_end: int, local_valid, remote_verified):
    local = set(int(x) for x in local_valid)
    remote = set(int(x) for x in remote_verified)
    expected = set(range(int(frame_start), int(frame_end) + 1))
    return {"recover": sorted((remote - local) & expected), "render": sorted(expected - local - remote),
            "local_valid": sorted(local & expected), "remote_verified": sorted(remote & expected)}


def sample_nvidia_smi(executable: str | Path | None = None, timeout_seconds: float = 2.0,
                      run=subprocess.run, now=utc_now, device_name_contains: str | None = None) -> dict:
    """Best-effort telemetry. Unsupported N/A values are null, never zero."""
    fields = "index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit"
    cmd = [str(executable or "nvidia-smi"), f"--query-gpu={fields}", "--format=csv,noheader,nounits"]
    sample = {"device_identity": None, "gpu_utilization_percent": None, "vram_used_mib": None,
              "vram_total_mib": None, "temperature_c": None, "power_draw_w": None,
              "power_limit_w": None, "sample_utc": now(), "sampling_status": "error", "sampling_error": None,
              "stale": False}
    try:
        result = run(cmd, capture_output=True, text=True, timeout=timeout_seconds, check=False,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode != 0:
            sample["sampling_error"] = (result.stderr or f"nvidia-smi exit {result.returncode}").strip()[:500]
            return sample
        lines = [x.strip() for x in result.stdout.splitlines() if x.strip()]
        if device_name_contains:
            selected = next((x for x in lines if device_name_contains.casefold() in x.casefold()), None)
            if selected is None:
                sample["sampling_error"] = f"requested telemetry device not listed: {device_name_contains}"
                return sample
            line = selected
        else:
            line = lines[0] if lines else ""
        values = [x.strip() for x in line.split(",")]
        if len(values) < 8:
            sample["sampling_error"] = "nvidia-smi returned fewer than eight telemetry fields"
            return sample
        def number(raw, cast=float):
            if not raw or raw.casefold() in {"n/a", "na", "[not supported]", "unknown"}:
                return None
            try:
                return cast(float(raw))
            except (ValueError, OverflowError):
                return None
        sample.update(device_identity=values[1] or None, gpu_utilization_percent=number(values[2], int),
                      vram_used_mib=number(values[3], int), vram_total_mib=number(values[4], int),
                      temperature_c=number(values[5], int), power_draw_w=number(values[6]), power_limit_w=number(values[7]))
        sample["sampling_status"] = "ok" if all(sample[k] is not None for k in
             ("device_identity", "gpu_utilization_percent", "vram_used_mib", "vram_total_mib")) else "partial"
        return sample
    except subprocess.TimeoutExpired:
        sample["sampling_error"] = f"nvidia-smi timed out after {timeout_seconds:.1f}s"
        return sample
    except (OSError, ValueError) as exc:
        sample["sampling_error"] = f"{type(exc).__name__}: {exc}"[:500]
        return sample


class TelemetrySampler:
    def __init__(self, interval=15, executable=None, device_name_contains=None, sample_fn=sample_nvidia_smi):
        self.interval = max(0.01, float(interval))
        self.executable = executable
        self.device_name_contains = device_name_contains
        self.sample_fn = sample_fn
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest = None
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="rb12-gpu-telemetry", daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            value = self.sample_fn(self.executable, device_name_contains=self.device_name_contains)
            with self._lock:
                if value.get("sampling_status") == "error" and self._latest:
                    old = {k: v for k, v in self._latest.items() if k not in ("sample_utc", "sampling_status", "sampling_error", "stale")}
                    value.update(old)
                    value["stale"] = True
                self._latest = value
            self._stop.wait(self.interval)

    def snapshot(self):
        with self._lock:
            return dict(self._latest) if self._latest else {"device_identity": None, "gpu_utilization_percent": None,
                "vram_used_mib": None, "vram_total_mib": None, "temperature_c": None, "power_draw_w": None,
                "power_limit_w": None, "sample_utc": None, "sampling_status": "not_sampled", "sampling_error": None, "stale": False}

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=0.25)


class OSFileLock:
    """Kernel-released byte-range lock: survives stale PID files and prevents PID-reuse mistakes."""
    def __init__(self, path: Path):
        self.path = Path(path)
        self.file = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        self.file.seek(0, os.SEEK_END)
        if self.file.tell() == 0:
            self.file.write(b"\0")
            self.file.flush()
            os.fsync(self.file.fileno())
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            self.file = None
            raise RuntimeError("RenderBridge candidate lock is held by another process") from exc
        self.file.seek(0)
        self.file.truncate()
        self.file.write(json.dumps({"pid": os.getpid(), "locked_utc": utc_now()}).encode("ascii"))
        self.file.flush()
        os.fsync(self.file.fileno())
        return self

    def release(self):
        if self.file:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.file.seek(0)
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            finally:
                self.file.close()
                self.file = None


class ActiveJobMarkers:
    def __init__(self, local_path: Path, drive_path: Path | None = None):
        self.local_path, self.drive_path = Path(local_path), Path(drive_path) if drive_path else None

    @staticmethod
    def _read(path):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError):
            return None
        except json.JSONDecodeError as exc:
            return {"_marker_error": f"{type(exc).__name__}: {exc}"}

    def reconcile(self):
        local, remote = self._read(self.local_path), self._read(self.drive_path) if self.drive_path else None
        if any(item and item.get("_marker_error") for item in (local, remote)):
            return None, "active marker parse conflict; preserving the unreadable marker for review"
        if local and remote:
            identity = ("job_id", "bundle_sha256", "settings_sha256")
            if any(local.get(k) != remote.get(k) for k in identity):
                return None, "active marker identity conflict; preserving both copies"
            return (remote if int(remote.get("generation", 0)) > int(local.get("generation", 0)) else local), None
        return local or remote, None

    def publish(self, marker):
        marker = dict(marker)
        marker["updated_utc"] = utc_now()
        marker["generation"] = int(marker.get("generation", 0)) + 1
        durable_write_json(self.local_path, marker)
        if self.drive_path:
            try:
                durable_write_json(self.drive_path, marker)
            except OSError:
                pass
        return marker


class StreamingBackup:
    """Bounded, idempotent checkpoint uploader and versioned checkpoint manifest."""
    def __init__(self, job_id: str, drive_root: Path, metadata_path: Path, queue_limit=1,
                 retry_seconds=2, available=lambda: True, sleep=time.sleep):
        self.job_id = job_id
        self.drive_root = Path(drive_root)
        self.metadata_path = Path(metadata_path)
        self.remote_root = self.drive_root / "results" / job_id / "streaming_checkpoints" / "v1"
        self.limit = max(1, int(queue_limit))
        self.retry_seconds = max(0, retry_seconds)
        self.available, self.sleep = available, sleep
        self.pending = queue.Queue(maxsize=self.limit)
        self.capacity = threading.BoundedSemaphore(self.limit)
        self.inflight = 0
        self.reserved = 0
        self.local_frames, self.drive_frames, self.verified_frames = {}, {}, {}
        self.backlog_peak = 0
        self.outage_count = 0
        self.last_error = None
        self.conflict = None
        self._stop = threading.Event()
        self._thread = None
        self._manifest_lock = threading.Lock()

    def start(self):
        self._thread = threading.Thread(target=self._run, name=f"rb12-upload-{self.job_id}", daemon=True)
        self._thread.start()

    def reserve(self, count: int, timeout=None):
        acquired = 0
        started = time.monotonic()
        for _ in range(max(0, int(count))):
            remaining = None if timeout is None else max(0, timeout - (time.monotonic() - started))
            if not self.capacity.acquire(timeout=remaining):
                for _ in range(acquired):
                    self.capacity.release()
                raise TimeoutError("upload_backpressure: could not reserve bounded checkpoint slots")
            acquired += 1
        self.reserved += acquired
        self.backlog_peak = max(self.backlog_peak, self.snapshot()["unbacked_frame_count"])
        return acquired

    def enqueue(self, frame: int, path: Path, width: int, height: int, reserved=False):
        if reserved and self.reserved:
            self.reserved -= 1
        else:
            acquired = self.capacity.acquire(timeout=max(1, self.retry_seconds + 1))
            if not acquired:
                self.last_error = "upload_backpressure: maximum unbacked-frame window reached"
                self._write_manifest()
                raise TimeoutError(self.last_error)
        entry = {"frame": int(frame), "path": str(Path(path)), "filename": f"{self.job_id}_{int(frame):06d}.png",
                 "bytes": Path(path).stat().st_size, "sha256": file_sha256(Path(path)), "width": int(width), "height": int(height),
                 "local_state": "local_finalized", "drive_mount_state": "pending", "remote_state": "unverified"}
        self.local_frames[frame] = entry
        try:
            self.pending.put(entry, timeout=1)
        except queue.Full as exc:
            self.capacity.release()
            if reserved:
                self.reserved += 1
            self.last_error = "upload_backpressure: bounded backup queue is full"
            self._write_manifest()
            raise TimeoutError(self.last_error) from exc
        self.backlog_peak = max(self.backlog_peak, self.snapshot()["unbacked_frame_count"])
        self._write_manifest()

    def _write_manifest(self, publish_drive=False):
        payload = {"schema": "renderbridge.streaming-checkpoints.v1", "job_id": self.job_id,
                   "updated_utc": utc_now(), "batch_max_unbacked_frames": self.limit,
                   "unbacked_time_window_seconds": None, "frames": [self.local_frames[k] for k in sorted(self.local_frames)],
                   "local_finalized_frames": sorted(self.local_frames), "drive_mount_frames": sorted(self.drive_frames),
                   "remote_verified_frames": sorted(self.verified_frames), "pending_backlog": self.pending.qsize(),
                   "inflight_uploads": self.inflight, "reserved_slots": self.reserved,
                   "unbacked_frame_count": max(0, len(self.local_frames) - len(self.drive_frames)) + self.reserved,
                   "backlog_peak": self.backlog_peak, "outage_count": self.outage_count, "last_error": self.last_error}
        with self._manifest_lock:
            durable_write_json(self.metadata_path, payload)
        if publish_drive:
            durable_write_json(self.remote_root / "checkpoint_manifest_v1.json", payload)

    def update_verified(self, coordinator_manifest: Path):
        data = json.loads(Path(coordinator_manifest).read_text(encoding="utf-8"))
        if (data.get("schema") != "renderbridge.remote-verified-checkpoints.v1" or data.get("job_id") != self.job_id
                or data.get("verified") is not True or not data.get("verified_utc")):
            raise ValueError("remote verification manifest schema/job mismatch")
        for record in data.get("frames", []):
            frame = int(record["frame"])
            local = self.local_frames.get(frame)
            if not record.get("remote_file_id") or not local or record.get("sha256") != local["sha256"] or int(record["bytes"]) != local["bytes"]:
                raise ValueError(f"remote verification mismatch for frame {frame}")
            self.verified_frames[frame] = {"sha256": record["sha256"], "remote_file_id": record["remote_file_id"]}
            local["remote_state"] = "independently_verified_remote"
            local["remote_file_id"] = record["remote_file_id"]
        self._write_manifest()

    def _upload_one(self, entry):
        src = Path(entry["path"])
        dst = self.remote_root / "frames" / entry["filename"]
        tmp = dst.with_name(dst.name + ".partial")
        while not self._stop.is_set():
            if not self.available():
                self.outage_count += 1
                entry["drive_mount_state"] = "drive_unavailable"
                self.last_error = "Drive mount unavailable; local checkpoint retained; retrying"
                self._write_manifest()
                self.sleep(self.retry_seconds)
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    if file_sha256(dst) != entry["sha256"]:
                        raise FileExistsError(f"remote finalized frame conflict: {dst}")
                else:
                    tmp.unlink(missing_ok=True)
                    shutil.copy2(src, tmp)
                    flush_file(tmp)
                    if file_sha256(tmp) != entry["sha256"]:
                        raise IOError("streaming frame copy checksum mismatch")
                    durable_finalize(tmp, dst, entry["sha256"])
                entry["drive_mount_state"] = "copied_to_drive_mount"
                entry["remote_path"] = str(dst)
                self.drive_frames[int(entry["frame"])] = entry["sha256"]
                self.last_error = None
                self._write_manifest(publish_drive=True)
                return
            except FileExistsError as exc:
                self.conflict = str(exc)
                entry["drive_mount_state"] = "conflict"
                self.last_error = self.conflict
                self._write_manifest()
                raise
            except OSError as exc:
                self.outage_count += 1
                self.last_error = f"{type(exc).__name__}: {exc}"[:500]
                entry["drive_mount_state"] = "retrying"
                self._write_manifest()
                self.sleep(self.retry_seconds)

    def _run(self):
        while not self._stop.is_set() or not self.pending.empty():
            try:
                entry = self.pending.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.inflight += 1
                self._upload_one(entry)
            except Exception:
                # Keep evidence and stop silently dropping: surface fatal conflict through flush().
                self.conflict = self.conflict or self.last_error or "stream upload failed"
            finally:
                self.inflight -= 1
                self.capacity.release()
                self.pending.task_done()
                self._write_manifest()

    def flush(self, timeout=None):
        started = time.monotonic()
        while self.pending.unfinished_tasks:
            if self.conflict:
                raise RuntimeError(self.conflict)
            if timeout is not None and time.monotonic() - started > timeout:
                raise TimeoutError("streaming checkpoint uploads still pending")
            time.sleep(0.02)
        if self.conflict:
            raise RuntimeError(self.conflict)

    def snapshot(self):
        return {"last_local_finalized_frame": max(self.local_frames, default=None),
                "last_backed_up_frame": max(self.drive_frames, default=None),
                "local_finalized_frames": sorted(self.local_frames), "drive_mount_frames": sorted(self.drive_frames),
                "remote_verified_frames": sorted(self.verified_frames), "pending_backlog": self.pending.qsize(),
                "inflight_uploads": self.inflight, "reserved_slots": self.reserved,
                "unbacked_frame_count": max(0, len(self.local_frames) - len(self.drive_frames)) + self.reserved,
                "backlog_limit": self.limit, "backlog_peak": self.backlog_peak, "outage_count": self.outage_count,
                "last_error": self.last_error, "sync_state": "conflict" if self.conflict else ("backpressure" if self.pending.full() else "active")}

    def stop(self, wait=True):
        self._stop.set()
        if wait and self._thread:
            self._thread.join(timeout=3)


def recovery_first_job(markers: ActiveJobMarkers, ready_jobs: list[Path]):
    marker, error = markers.reconcile()
    if error:
        return None, error
    if marker and marker.get("state") not in ("completed_acknowledged", "retired"):
        found = next((p for p in ready_jobs if p.name.replace("-", "_") == marker.get("job_id")), None)
        if found:
            return found, None
        return None, f"active job {marker.get('job_id')} is missing from Drive queue; recovery dependency requires reconciliation"
    return (ready_jobs[0] if ready_jobs else None), None


def classify_restart_state(status: dict, marker: dict) -> str:
    state = status.get("state") or marker.get("state") or "unknown"
    if state == "completed" and status.get("upload_verification_state") == "verified":
        return "completed_acknowledged"
    if state == "awaiting_upload_verification" or marker.get("state") == "awaiting_upload_verification":
        return "awaiting_upload_verification"
    return "resume_rendering"


def orphan_child_decision(child_record: dict | None, inspector) -> dict:
    """Never kills a child; only classifies identity using PID plus creation token and command path."""
    if not child_record or not child_record.get("pid"):
        return {"state": "none"}
    current = inspector(int(child_record["pid"]))
    if not current:
        return {"state": "exited"}
    if current.get("identity_status") != "ok" or not current.get("create_time") or not current.get("image"):
        return {"state": "identity_unconfirmed", "pid": child_record["pid"], "kill": False}
    same = current.get("create_time") == child_record.get("create_time") and current.get("image") == child_record.get("image")
    return {"state": "matching_orphan_running" if same else "pid_reused_or_identity_conflict", "pid": child_record["pid"], "kill": False}


def process_identity(pid: int):
    """Read process creation token and image path without opening or controlling the process."""
    pid = int(pid)
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
        kernel.GetProcessTimes.restype = ctypes.c_int
        kernel.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel.QueryFullProcessImageNameW.restype = ctypes.c_int
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_int
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            error = ctypes.get_last_error()
            if error in (87, 1168):
                return None
            return {"pid": pid, "identity_status": "unavailable", "winerror": error}
        try:
            creation = ctypes.c_ulonglong()
            exit_time = ctypes.c_ulonglong()
            kernel_time = ctypes.c_ulonglong()
            user_time = ctypes.c_ulonglong()
            if not kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel_time), ctypes.byref(user_time)):
                return {"pid": pid, "identity_status": "unavailable", "winerror": ctypes.get_last_error()}
            buf = ctypes.create_unicode_buffer(32768)
            size = ctypes.c_ulong(len(buf))
            image = None
            if kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                image = buf.value.casefold()
            return {"pid": pid, "create_time": str(creation.value), "image": image, "identity_status": "ok"}
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    try:
        import psutil
        p = psutil.Process(pid)
        return {"pid": pid, "create_time": str(p.create_time()), "image": str(p.exe()).casefold(), "identity_status": "ok"}
    except Exception:
        return {"pid": pid, "identity_status": "unavailable"}


def validate_png(path: Path, width: int, height: int) -> bool:
    """Small pure-Python PNG integrity/dimensions validator used by tests/recovery."""
    import struct, zlib
    try:
        with Path(path).open("rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            got_w = got_h = 0
            seen_data = False
            while True:
                head = f.read(8)
                if len(head) != 8:
                    return False
                length, kind = struct.unpack(">I4s", head)
                if length > 2**31:
                    return False
                crc = zlib.crc32(kind)
                body = f.read(length)
                if len(body) != length:
                    return False
                stored = f.read(4)
                if len(stored) != 4 or struct.unpack(">I", stored)[0] != (zlib.crc32(body, crc) & 0xffffffff):
                    return False
                if kind == b"IHDR":
                    got_w, got_h = struct.unpack(">II", body[:8])
                elif kind == b"IDAT":
                    seen_data = True
                elif kind == b"IEND":
                    return length == 0 and seen_data and got_w == width and got_h == height and f.read(1) == b""
    except (OSError, ValueError, struct.error):
        return False
