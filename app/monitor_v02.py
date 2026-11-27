from __future__ import annotations

import argparse
from collections import deque
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from datetime import timedelta

import tkinter as tk
from tkinter import ttk
from monitor_media import eta_text, validate as validate_mp4, save_copy, cpu_flags


IST = timezone(timedelta(hours=5, minutes=30), name="IST")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def read_json_retry(path: Path, attempts: int = 3, pause: float = 0.04):
    """Read a JSON snapshot safely across atomic replacement / transient locks."""
    last_error = None
    for index in range(attempts):
        try:
            with path.open("rb") as stream:
                raw = stream.read(2_000_000)
            value = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(value, dict):
                raise ValueError("status JSON must contain an object")
            return value, None
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            last_error = exc
            if index + 1 < attempts:
                time.sleep(pause)
    return None, last_error


def resolve_under(path: Path, root: Path) -> Path | None:
    try:
        candidate = path.resolve(strict=True)
        boundary = root.resolve(strict=True)
        candidate.relative_to(boundary)
        return candidate
    except (OSError, ValueError):
        return None


def safe_png_header(path: Path):
    """Return (size, mtime_ns, width, height) for a stable-looking finalized PNG."""
    before = path.stat()
    if not path.is_file() or before.st_size < 24:
        return None
    with path.open("rb") as stream:
        header = stream.read(24)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        return None
    if header[:8] != PNG_SIGNATURE or header[12:16] != b"IHDR":
        return None
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    if width < 1 or height < 1:
        return None
    return after.st_size, after.st_mtime_ns, width, height


class MonitorModel:
    def __init__(self, config: dict, clock=time.time):
        self.config = config
        self.clock = clock
        self.workspace = Path(config["local_workspace"])
        self.drive_root = Path(config["drive_root"])
        self.last_valid_status = None
        self.last_status_source = "Local"
        self.last_error = None

    def _metadata(self, job_id: str):
        sources = [self.workspace / "jobs" / job_id / "bundle" / "job.json",
                   self.drive_root / "jobs" / job_id / "job.json"]
        metadata = {}
        for path in sources:
            value, _ = read_json_retry(path, attempts=1, pause=0)
            if value:
                metadata.update(value)
                break
        mapping = self.config.get("title_mappings", {}).get(job_id, {})
        serial = metadata.get("video_serial") or metadata.get("canonical_serial") or metadata.get("serial")
        title = metadata.get("human_title") or metadata.get("video_title") or metadata.get("title")
        serial = serial or mapping.get("serial")
        title = title or mapping.get("title")
        if not serial and not title:
            return f"{job_id} | Title unavailable"
        if not title:
            title = "Title unavailable"
        if not serial:
            return f"{job_id} | {title}"
        return f"{serial} | {title}"

    def _status_for(self, job_id: str):
        local_path = self.workspace / "status" / f"{job_id}.json"
        value, error = read_json_retry(local_path)
        if value is not None:
            self.last_status_source = "Local status"
            return value
        fallback_path = self.drive_root / "status" / f"{job_id}.json"
        fallback, fallback_error = read_json_retry(fallback_path)
        if fallback is not None:
            self.last_status_source = "Drive fallback status"
            return fallback
        self.last_error = fallback_error or error
        return self.last_valid_status

    def refresh(self):
        heartbeat, heartbeat_error = read_json_retry(self.workspace / "status" / "heartbeat.json")
        if heartbeat is None:
            heartbeat = {}
        job_id = heartbeat.get("job_id")
        current = None
        if isinstance(job_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,180}", job_id):
            current = self._status_for(job_id)
        if current is not None:
            self.last_valid_status = current
            self.last_error = None
        else:
            current = self.last_valid_status
        if current is None:
            hb_state = heartbeat.get("state", "unknown")
            update = heartbeat.get("last_update_utc") or heartbeat.get("timestamp_utc")
            age = self._age(update)
            stale = age is not None and age > 90
            state = "Stale/offline — liveness unconfirmed" if stale else ("Idle" if hb_state == "idle" else "Waiting for status")
            return {"job_id": "", "header": "RenderBridge Monitor", "state_label": state,
                    "stage": heartbeat.get("current_stage") or "No active job",
                    "render_count": 0, "render_total": 0, "render_percent": 0,
                    "export_count": 0, "export_total": 0, "export_percent": 0,
                    "export_state": "Not started", "device": "—", "last_update": self._ist(update), "age": self._age_text(age),
                    "remote": "Drive verification: not reported", "approval": "Video approval: not reported",
                    "source": "Local heartbeat", "frame_path": None, "frame_number": None,
                    "mp4_path": None, "error": str(self.last_error or heartbeat_error or "")}
        job_id = str(current.get("job_id") or job_id or "")
        stamp = current.get("last_update_utc") or heartbeat.get("last_update_utc") or heartbeat.get("timestamp_utc")
        age = self._age(stamp)
        stale = age is not None and age > 90
        state = str(current.get("state", "unknown"))
        upload = str(current.get("upload_verification_state", "unknown"))
        if stale:
            state_label = "Stale/offline — liveness unconfirmed"
        elif state == "failed":
            state_label = "Failed"
        elif state in ("awaiting_upload_verification", "awaiting_upload_verify"):
            state_label = "Waiting for upload verification"
        elif state == "idle":
            state_label = "Idle"
        else:
            state_label = state.replace("_", " ").capitalize()
        completed = int(current.get("frames_completed") or 0)
        total = int(current.get("frames_total") or 0)
        stage_text = str(current.get("current_stage") or "—")
        render_pct = (completed * 100 / total) if total else 0
        export_count = 0
        export_total = total
        export_state = "Not started"
        if state == "exporting_frames":
            match = re.search(r"(?:exported|exporting)\s+lossless\s+frame\s+(\d+)\s*/\s*(\d+)", stage_text, re.IGNORECASE)
            if match:
                export_count, export_total = int(match.group(1)), int(match.group(2))
                export_state = "Exporting"
            else:
                export_state = "Starting"
        elif state in ("awaiting_upload_verification", "awaiting_upload_verify") and str(current.get("output_type") or current.get("output_mode") or "") in ("lossless_frames", "both"):
            export_count = export_total
            export_state = "Complete"
        export_pct = (export_count * 100 / export_total) if export_total > 0 else 0
        is_mp4=str(current.get('output_type') or current.get('output_mode') or '')=='preview_mp4'
        if is_mp4 and state in ('awaiting_upload_verification','awaiting_upload_verify','completed'):
            export_count=export_total;export_pct=100;export_state='Complete'
        remote = f"Remote Drive verification: {upload}"
        if state in ("awaiting_upload_verification", "awaiting_upload_verify"):
            remote = "Remote Drive verification: waiting"
        elif state == "completed" and upload == "verified":
            remote = "Remote Drive verification: verified"
        return {"job_id": job_id, "header": self._metadata(job_id), "state_label": state_label,
                "stage": stage_text,
                "render_count": completed, "render_total": total,
                "render_percent": max(0, min(100, render_pct)),
                "export_count": export_count, "export_total": export_total,
                "export_percent": max(0, min(100, export_pct)), "export_state": export_state,
                "device": self._device(current),
                "last_update": self._ist(stamp), "age": self._age_text(age), "remote": remote,
                "approval": "Video approval: not reported by worker", "source": self.last_status_source,
                "frame_path": self._latest_frame(job_id, current), "frame_number": self._latest_frame_number,
                "mp4_path": self._existing_mp4(job_id), "error": str(self.last_error or "")}

    def _latest_frame(self, job_id, status):
        self._latest_frame_number = None
        if not job_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", job_id):
            return None
        start = int(status.get("frame_start") or 1)
        end = int(status.get("frame_end") or status.get("frames_total") or 0)
        completed = int(status.get("frames_completed") or 0)
        if completed < 1 or end < start:
            return None
        expected = min(end, start + completed - 1)
        frames_dir = self.workspace / "jobs" / job_id / "frames"
        safe_dir = resolve_under(frames_dir, self.workspace / "jobs")
        if safe_dir is None:
            return None
        # At most 12 likely finalized frame candidates; never enumerate the full frame directory.
        candidates = []
        low = max(start, expected - 7)
        high = min(end, expected + 4)
        for number in range(high, low - 1, -1):
            candidate = safe_dir / f"{job_id}_{number:04d}.png"
            if candidate.name.endswith(".partial.png"):
                continue
            try:
                info = safe_png_header(candidate)
                if info:
                    candidates.append((number, candidate, info))
            except OSError:
                continue
        if not candidates:
            return None
        number, path, info = candidates[0]
        self._latest_frame_number = number
        return str(path)

    def _existing_mp4(self, job_id):
        if not job_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", job_id):
            return None
        results = self.workspace / "results"
        path = results / f"{job_id}.mp4"
        safe = resolve_under(path, results)
        return str(safe) if safe and safe.is_file() else None

    @staticmethod
    def _device(status):
        device = status.get("render_device") or {}
        if isinstance(device, dict):
            return " ".join(str(device.get(k)) for k in ("backend", "name") if device.get(k)) or "—"
        return str(device or "—")

    def _age(self, value):
        if not value:
            return None
        try:
            text = str(value).replace("Z", "+00:00")
            stamp = datetime.fromisoformat(text)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return max(0, int(self.clock() - stamp.timestamp()))
        except (ValueError, TypeError, OverflowError):
            return None

    @staticmethod
    def _ist(value):
        if not value:
            return "—"
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.astimezone(IST).strftime("%d %b %Y, %I:%M:%S %p IST")
        except (ValueError, TypeError):
            return "—"

    @staticmethod
    def _age_text(age):
        if age is None:
            return "unknown"
        if age >= 3600:
            return f"{age // 3600}h {(age % 3600) // 60}m ago"
        if age >= 60:
            return f"{age // 60}m {age % 60}s ago"
        return f"{age}s ago"


class LinearProgressAnimator:
    """Linearly interpolates between five-second status samples and reports rolling frame speed."""

    def __init__(self, sample_window_seconds=60.0, animation_seconds=5.0):
        self.sample_window_seconds = sample_window_seconds
        self.animation_seconds = animation_seconds
        self.total = 0
        self.observed = 0
        self.start_value = 0.0
        self.target_value = 0.0
        self.animation_started = 0.0
        self.samples = deque()

    def observe(self, count, total, now):
        count = max(0, int(count))
        total = max(0, int(total))
        count = min(count, total) if total else count
        if total != self.total or count < self.observed:
            self.total = total
            self.observed = count
            self.start_value = self.target_value = float(count)
            self.animation_started = now
            self.samples.clear()
            self.samples.append((now, count))
            return
        if not self.samples:
            self.samples.append((now, count))
            self.observed = count
            self.start_value = self.target_value = float(count)
            self.animation_started = now
            return
        if count != self.observed:
            self.start_value = self.value(now)
            self.target_value = float(count)
            self.animation_started = now
            self.observed = count
            self.samples.append((now, count))
            cutoff = now - self.sample_window_seconds
            while len(self.samples) > 2 and self.samples[1][0] < cutoff:
                self.samples.popleft()

    def value(self, now):
        if self.target_value <= self.start_value or self.animation_seconds <= 0:
            return self.target_value
        fraction = max(0.0, min(1.0, (now - self.animation_started) / self.animation_seconds))
        return self.start_value + (self.target_value - self.start_value) * fraction

    def speed_per_minute(self):
        if len(self.samples) < 2:
            return None
        start_time, start_count = self.samples[0]
        end_time, end_count = self.samples[-1]
        elapsed = end_time - start_time
        if elapsed <= 0:
            return None
        return max(0.0, (end_count - start_count) * 60.0 / elapsed)


class MonitorWindow:
    def __init__(self, config_path: Path):
        self.config_path = config_path.resolve(strict=True)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        self.model = MonitorModel(self.config)
        self.root = tk.Tk()
        self.root.title("RenderBridge Monitor")
        self.root.geometry("960x640")
        self.root.minsize(820, 560)
        self.root.configure(bg="#10171f")
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._after_id = None
        self._image = None
        self._preview_signature = None
        self._preview_decode_time = 0.0
        self._candidate_preview = None
        self._latest_status = None
        self._latest_data = None
        self._encode_thread = None
        self._encode_process = None
        self._encode_lock = threading.Lock()
        self._closing = False
        self._progress_job_id = None
        self._progress_animators = {"render": LinearProgressAnimator(), "export": LinearProgressAnimator()}
        self._progress_animation_after_id = None
        self._progress_data = None
        self._build()
        self.refresh()

    def _build(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TProgressbar", troughcolor="#27313b", background="#39c77a", bordercolor="#27313b", lightcolor="#39c77a", darkcolor="#39c77a")
        canvas = tk.Canvas(self.root,bg="#10171f",highlightthickness=0)
        scroll = ttk.Scrollbar(self.root,orient="vertical",command=canvas.yview)
        scroll.pack(side="right",fill="y");canvas.pack(side="left",fill="both",expand=True)
        canvas.configure(yscrollcommand=scroll.set)
        outer = tk.Frame(canvas, bg="#10171f", padx=18, pady=12)
        inner=canvas.create_window((0,0),window=outer,anchor="nw")
        outer.bind("<Configure>",lambda e:canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",lambda e:canvas.itemconfigure(inner,width=e.width))
        canvas.bind_all("<MouseWheel>",lambda e:canvas.yview_scroll(int(-e.delta/120),"units"))
        self.header = tk.Label(outer, text="RenderBridge Monitor", fg="#f4f7fa", bg="#10171f", font=("Segoe UI", 23, "bold"), anchor="w")
        self.header.pack(fill="x")
        self.job_id_label = self._label(outer, "", 11, "#9baaba")
        self.job_id_label.pack(fill="x", pady=(2, 16))
        self.state_label = self._label(outer, "Starting…", 15, "#62d99a", bold=True)
        self.state_label.pack(fill="x", pady=3)
        self.stage_label = self._label(outer, "", 11, "#d8e0e8", wrap=920)
        self.stage_label.pack(fill="x", pady=(3, 13))
        progress_area = tk.Frame(outer, bg="#10171f")
        progress_area.pack(fill="x", pady=(0, 13))
        progress_area.grid_columnconfigure(0, weight=1, uniform="progress")
        progress_area.grid_columnconfigure(1, weight=1, uniform="progress")
        self._progress_ui = {}
        for column, (key, title) in enumerate((("render", "Render frames"), ("export", "Lossless export to Drive"))):
            card = tk.Frame(progress_area, bg="#18232d", padx=12, pady=9)
            card.grid(row=0, column=column, sticky="nsew", padx=(0, 7) if column == 0 else (7, 0))
            title_label = self._detail(card, title)
            title_label.configure(font=("Segoe UI", 10, "bold"))
            title_label.pack(fill="x")
            count_row = tk.Frame(card, bg="#18232d")
            count_row.pack(fill="x", pady=(3, 1))
            count_label = tk.Label(count_row, text="0 / 0", fg="#f4f7fa", bg="#18232d", font=("Segoe UI", 10), anchor="w")
            count_label.pack(side="left")
            percent_label = tk.Label(count_row, text="0.0%", fg="#39c77a", bg="#18232d", font=("Segoe UI", 10, "bold"), anchor="e")
            percent_label.pack(side="right")
            progress = ttk.Progressbar(card, maximum=100, mode="determinate")
            progress.pack(fill="x", pady=(2, 1))
            speed_label = tk.Label(card, text="Speed: measuring…", fg="#aebdca", bg="#18232d", font=("Segoe UI", 9), anchor="w")
            speed_label.pack(fill="x")
            self._progress_ui[key] = {"title":title_label,"count": count_label, "percent": percent_label, "bar": progress, "speed": speed_label}
        details = tk.Frame(outer, bg="#18232d", padx=14, pady=12)
        details.pack(fill="x")
        self.device_label = self._detail(details, "Render device: —")
        self.device_label.pack(fill="x", pady=2)
        self.update_label = self._detail(details, "Last update: —   |   age: —")
        self.update_label.pack(fill="x", pady=2)
        self.remote_label = self._detail(details, "Remote Drive verification: —")
        self.remote_label.pack(fill="x", pady=2)
        self.approval_label = self._detail(details, "Video approval: not reported by worker")
        self.approval_label.pack(fill="x", pady=2)
        self.source_label = self._detail(details, "Status source: local")
        self.source_label.pack(fill="x", pady=2)
        self.mode_label = self._detail(details, "Colab primary | Laptop rendering OFF: explicit backup approval required")
        self.mode_label.pack(fill="x", pady=2)
        self.eta_label = self._detail(details, "ETA: measuring actual progress")
        self.eta_label.pack(fill="x", pady=2)
        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill="both", expand=True, pady=(14, 0))
        self.tabs.configure(height=330)
        self.preview_tab = tk.Frame(self.tabs, bg="#10171f", padx=15, pady=13)
        self.latest_tab = tk.Frame(self.tabs, bg="#10171f", padx=15, pady=13)
        self.tabs.add(self.preview_tab, text="Preview")
        self.tabs.add(self.latest_tab, text="Latest Frame")

        self._label(self.preview_tab, "Rendered preview", 14, "#f4f7fa", bold=True).pack(fill="x")
        self.preview_info = self._label(self.preview_tab, "No completed frames are available yet.", 11, "#c5d0da", wrap=860)
        self.preview_info.pack(fill="x", pady=(9, 14))
        actions=tk.Frame(self.preview_tab,bg="#10171f");actions.pack(fill="x")
        self.play_button = tk.Button(actions, text="Play Preview", command=self.play_preview,
                                     state="disabled", bg="#19a866", fg="#ffffff",
                                     activebackground="#13834f", activeforeground="#ffffff",
                                     relief="flat", padx=18, pady=10, font=("Segoe UI", 11, "bold"))
        self.play_button.pack(side="left",padx=(0,8))
        self.save_preview_button = tk.Button(actions, text="Download preview MP4", command=self.download_preview, bg="#263f51", fg="white", padx=12, pady=10)
        self.save_preview_button.pack(side="left",padx=(0,8))
        self.save_final_button = tk.Button(actions, text="Download final MP4", command=self.download_final, bg="#263f51", fg="white", padx=12, pady=10)
        self.save_final_button.pack(side="left")
        self.download_info = self._label(self.preview_tab, "CPU-only downloads. No worker start or upload acknowledgement.", 10, "#c5d0da", wrap=850)
        self.download_info.pack(fill="x", pady=(7,0))
        self.play_message = self._label(self.preview_tab, "The preview MP4 is kept in this monitor's cache.", 10, "#9baaba", wrap=860)
        self.play_message.pack(fill="x", pady=(12, 0))
        self.preview_spec = self._label(self.preview_tab, "Playback opens only after you press the button. It uses completed frames and does not change the RenderBridge job.", 10, "#9baaba", wrap=860)
        self.preview_spec.pack(fill="x", pady=(7, 0))

        self._label(self.latest_tab, "Latest completed frame", 12, "#d8e0e8", bold=True).pack(fill="x", pady=(0, 5))
        preview_area = tk.Frame(self.latest_tab, bg="#0a0e12", height=255)
        preview_area.pack(fill="both", expand=True)
        preview_area.pack_propagate(False)
        self.frame_preview = tk.Label(preview_area, text="No preview available", fg="#91a0ae", bg="#0a0e12", font=("Segoe UI", 12))
        self.frame_preview.pack(fill="both", expand=True)
        self.preview_frame = self._label(self.latest_tab, "", 10, "#9baaba")
        self.preview_frame.pack(fill="x", pady=(5, 0))

    @staticmethod
    def _label(parent, text, size, color, bold=False, wrap=0):
        return tk.Label(parent, text=text, fg=color, bg=parent.cget("bg"), font=("Segoe UI", size, "bold" if bold else "normal"), anchor="w", justify="left", wraplength=wrap)

    @staticmethod
    def _detail(parent, text):
        return tk.Label(parent, text=text, fg="#d8e0e8", bg="#18232d", font=("Segoe UI", 10), anchor="w", justify="left", wraplength=900)

    def refresh(self):
        if self._closing:
            return
        data = self.model.refresh()
        self._latest_data = data
        is_mp4=str((self.model.last_valid_status or {}).get('output_type') or (self.model.last_valid_status or {}).get('output_mode') or '')=='preview_mp4'
        self._progress_ui['export']['title'].configure(text='MP4 delivery' if is_mp4 else 'Legacy lossless export to Drive')
        job_id = data.get("job_id")
        status = self.model.last_valid_status if job_id else None
        if status and status.get("job_id") == job_id:
            self._latest_status = status
        if job_id != self._progress_job_id:
            self._progress_job_id = job_id
            self._progress_animators = {"render": LinearProgressAnimator(), "export": LinearProgressAnimator()}
        now = time.monotonic()
        self._progress_data = data
        self._progress_animators["render"].observe(data["render_count"], data["render_total"], now)
        self._progress_animators["export"].observe(data["export_count"], data["export_total"], now)
        self.header.configure(text=data["header"])
        self.job_id_label.configure(text=(f"job_id: {data['job_id']}" if data["job_id"] else "No active job"))
        color = "#f4bf65" if "Stale" in data["state_label"] or "Waiting" in data["state_label"] else ("#f06f72" if data["state_label"] == "Failed" else "#62d99a")
        self.state_label.configure(text=data["state_label"], fg=color)
        self.stage_label.configure(text=f"Current stage: {data['stage']}")
        self._animate_progress()
        self.device_label.configure(text=f"Render device: {data['device']}")
        self.update_label.configure(text=f"Last update: {data['last_update']}   |   age: {data['age']}")
        self.remote_label.configure(text=data["remote"])
        self.approval_label.configure(text=data["approval"])
        self.source_label.configure(text=f"Status source: {data['source']}")
        self.save_final_button.configure(state="normal" if data.get("mp4_path") else "disabled")
        self.save_preview_button.configure(state="normal" if job_id and int((status or {}).get('frames_completed') or 0)>0 else "disabled")
        self._refresh_preview(data.get("frame_path"), data.get("frame_number"))
        completed = int((status or {}).get("frames_completed") or 0)
        total = int((status or {}).get("frames_total") or 0)
        if data.get('mp4_path'):
            self.preview_info.configure(text="Native MP4 available. Download verifies full decode, count, dimensions and worker SHA before copying original bytes. Remote approval stays separate.")
            self.play_button.configure(state='disabled')
            self.play_message.configure(text='GPU is reserved for rendering. Downloads and encoding use CPU only.')
        elif job_id and completed > 0:
            self.play_button.configure(state="normal")
            self.preview_info.configure(text=f"{job_id}: {completed:,} of {total:,} locally completed frames are available for an MP4 preview. The preview is reduced to 540×960 to keep encoding light while the render runs.")
            path = self._preview_output_path(job_id, completed)
            ready = path is not None and path.is_file()
            if self._encode_process is not None:
                self.play_message.configure(text="Preparing the preview from finalized local frames…")
                self.play_button.configure(state="disabled")
            elif ready:
                self.play_message.configure(text=f"Preview ready: {path.name}. Press Play Preview to open it.")
            else:
                self.play_message.configure(text="Press Play Preview to create this snapshot, then open it in your default video player.")
        else:
            self.play_button.configure(state="disabled")
            self.preview_info.configure(text="No completed frames are available yet.")
            self.play_message.configure(text="A preview becomes available after the first local frame is finalized.")
        self._after_id = self.root.after(5000, self.refresh)

    def _animate_progress(self):
        if self._closing:
            return
        data = self._progress_data or {}
        now = time.monotonic()
        for key, label in (("render", "Render"), ("export", "Export")):
            animator = self._progress_animators[key]
            ui = self._progress_ui[key]
            total = animator.total
            value = min(float(total), animator.value(now)) if total else animator.value(now)
            shown = min(total, int(value)) if total else int(value)
            percent = max(0.0, min(100.0, value * 100.0 / total)) if total else 0.0
            ui["count"].configure(text=f"{shown:,} / {total:,}")
            ui["percent"].configure(text=f"{percent:.1f}%")
            ui["bar"].configure(value=percent)
            state = data.get("export_state") if key == "export" else None
            rate = animator.speed_per_minute()
            prefix = "Render speed" if key == "render" else "Delivery speed"
            if key == "export" and state == "Not started":
                speed_text = f"{prefix}: waiting for render"
            elif key == "export" and state == "Starting":
                speed_text = f"{prefix}: starting"
            elif rate is not None:
                speed_text = f"{prefix}: ~{rate:.1f} frames/min"
            elif total > 0 and shown >= total:
                speed_text = f"{prefix}: complete"
            else:
                speed_text = f"{prefix}: measuring…"
            ui["speed"].configure(text=speed_text)
        self.eta_label.configure(text=eta_text(self._progress_animators['render'],now,paused=any(x in data.get('state_label','').lower() for x in ('stale','failed','paused','idle'))))
        if self._progress_animation_after_id is not None:
            try:self.root.after_cancel(self._progress_animation_after_id)
            except tk.TclError:pass
        self._progress_animation_after_id = self.root.after(1000, self._animate_progress)

    def _refresh_preview(self, path_text, number):
        if not path_text:
            if self._image is None:
                self.frame_preview.configure(image="", text="No preview available")
            return
        workspace = Path(self.config["local_workspace"])
        path = resolve_under(Path(path_text), workspace / "jobs")
        if path is None or path.suffix.lower() != ".png" or ".partial" in path.name.lower():
            return
        try:
            header = safe_png_header(path)
            if header is None:
                return
        except OSError:
            return
        signature = (str(path), header[0], header[1])
        self._candidate_preview = (path, number, signature)
        if signature == self._preview_signature:
            return
        if time.monotonic() - self._preview_decode_time < 10:
            return
        try:
            image = tk.PhotoImage(file=str(path))
            # Fit the portrait preview into the available area without external image packages.
            target_w, target_h = 650, 240
            factor = max(1, (image.width() + target_w - 1) // target_w, (image.height() + target_h - 1) // target_h)
            if factor > 1:
                image = image.subsample(factor, factor)
            self._image = image
            self._preview_signature = signature
            self._preview_decode_time = time.monotonic()
            self.frame_preview.configure(image=self._image, text="")
            self.preview_frame.configure(text=f"Frame {number}  •  {path.name}")
        except (tk.TclError, OSError):
            # Keep the last good preview on a transient partial write or file lock.
            return

    def _preview_output_path(self, job_id, completed):
        if not job_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", job_id) or completed < 1:
            return
        cache = self.config_path.parent / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        path = cache / f"{job_id}_through_{completed:06d}_preview.mp4"
        return resolve_under(path, cache) if path.exists() else path.resolve()

    def _validated_encode_inputs(self):
        status = self._latest_status or {}
        job_id = str(status.get("job_id") or "")
        completed = int(status.get("frames_completed") or 0)
        start = int(status.get("frame_start") or 1)
        total = int(status.get("frames_total") or 0)
        fps = int(status.get("fps") or 0)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", job_id) or completed < 1 or fps < 1:
            raise ValueError("No valid completed frame range is available")
        if start != 1:
            # v1.1 frame numbering may start elsewhere; use its explicit frame_start.
            end = start + completed - 1
        else:
            end = min(int(status.get("frame_end") or total or completed), start + completed - 1)
        count = end - start + 1
        if count < 1:
            raise ValueError("No complete frame range is available")
        workspace = Path(self.config["local_workspace"]).resolve(strict=True)
        frames_dir = resolve_under(workspace / "jobs" / job_id / "frames", workspace / "jobs")
        if frames_dir is None or not frames_dir.is_dir():
            raise ValueError("The local frame directory is unavailable")
        first = frames_dir / f"{job_id}_{start:04d}.png"
        last = frames_dir / f"{job_id}_{end:04d}.png"
        if not first.is_file() or not last.is_file():
            raise ValueError("The status range does not have finalized first and last frames yet")
        worker_config_path = Path(self.config["active_worker_config"]).resolve(strict=True)
        worker_config, error = read_json_retry(worker_config_path, attempts=2, pause=0.05)
        if worker_config is None:
            raise ValueError("The installed worker FFmpeg path could not be read")
        ffmpeg = Path(worker_config.get("ffmpeg_executable", "")).resolve(strict=True)
        if ffmpeg.name.lower() != "ffmpeg.exe" or not ffmpeg.is_file():
            raise ValueError("The configured FFmpeg executable is unavailable")
        output = self._preview_output_path(job_id, end)
        cache = (self.config_path.parent / "cache").resolve(strict=True)
        safe_output = resolve_under(output, cache) if output.exists() else output.resolve()
        if safe_output is None or safe_output.suffix.lower() != ".mp4":
            raise ValueError("The preview path failed cache validation")
        return {"job_id": job_id, "start": start, "end": end, "count": count, "fps": fps,
                "frames_dir": frames_dir, "ffmpeg": ffmpeg, "output": safe_output, "cache": cache}

    def play_preview(self):
        if self._encode_process is not None or self._closing:
            return
        try:
            item = self._validated_encode_inputs()
        except (OSError, ValueError, KeyError):
            self.play_message.configure(text="Preview unavailable: local completed frames or configured FFmpeg could not be validated.")
            return
        output = item["output"]
        if output.is_file() and output.stat().st_size > 0:
            if getattr(self,'_save_preview_requested',False):
                self._save_preview_requested=False;self._save_ready_preview(output)
            else:self._open_preview(output)
            return
        temp = item["cache"] / f".{item['job_id']}_through_{item['end']:06d}.partial.mp4"
        command = [str(item["ffmpeg"]), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-hwaccel", "none", "-threads", "1", "-framerate", str(item["fps"]), "-start_number", str(item["start"]),
                   "-i", str(item["frames_dir"] / f"{item['job_id']}_%04d.png"),
                   "-frames:v", str(item["count"]), "-vf", "scale=540:960:flags=fast_bilinear",
                   "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "25", "-threads", "1",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(temp)]
        self.play_button.configure(state="disabled")
        self.play_message.configure(text=f"Encoding frames {item['start']}–{item['end']} for the preview; this may take a little while.")
        self._encode_thread = threading.Thread(target=self._encode_then_play, args=(item, temp, command), daemon=True)
        self._encode_thread.start()

    def _encode_then_play(self, item, temp, command):
        error_text = None
        process = None
        try:
            if self._closing:
                return
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, shell=False,
                                       creationflags=cpu_flags())
            with self._encode_lock:
                self._encode_process = process
            _, stderr = process.communicate()
            if self._closing:
                return
            if process.returncode != 0 or not temp.is_file() or temp.stat().st_size == 0:
                error_text = "Preview encoding failed; the render worker and its files were left unchanged."
            else:
                probe_path = Path(self.config["active_worker_config"]).resolve(strict=True)
                worker_config, _ = read_json_retry(probe_path, attempts=2, pause=0.05)
                ffprobe = Path(worker_config["ffprobe_executable"]).resolve(strict=True) if worker_config else None
                if not ffprobe or ffprobe.name.lower() != "ffprobe.exe":
                    error_text = "Preview was encoded, but its frame count could not be verified."
                else:
                    verify = subprocess.run([str(ffprobe), "-v", "error", "-select_streams", "v:0",
                                             "-count_frames", "-show_entries", "stream=nb_read_frames",
                                             "-of", "default=nokey=1:noprint_wrappers=1", str(temp)],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, text=True, timeout=30, shell=False,
                                            creationflags=cpu_flags())
                    if verify.returncode != 0 or int(verify.stdout.strip() or "0") != item["count"]:
                        error_text = "Preview frame-count verification failed; the incomplete preview was discarded."
                    elif self._closing:
                        return
                    else:
                        os.replace(temp, item["output"])
        except (OSError, ValueError, subprocess.SubprocessError):
            error_text = "Preview could not be prepared; no production files were changed."
        finally:
            with self._encode_lock:
                self._encode_process = None
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass
        if not self._closing:
            self.root.after(0, self._finish_preview, item.get("output"), error_text)

    def _finish_preview(self, path, error_text):
        if self._closing:
            return
        if error_text or path is None or not path.is_file():
            self.play_message.configure(text=error_text or "Preview unavailable.")
            self.play_button.configure(state="normal" if self._latest_status and self._latest_status.get("frames_completed", 0) else "disabled")
            return
        self.play_message.configure(text=f"Preview ready: {path.name}. Opening the default video player…")
        self.play_button.configure(state="normal")
        if getattr(self,'_save_preview_requested',False):
            self._save_preview_requested=False;self._save_ready_preview(path)
        else:self._open_preview(path)

    def download_preview(self):
        if self._encode_process is not None or self._closing:return
        if self._latest_data and self._latest_data.get('mp4_path'):
            self.download_final(kind='preview');return
        self._save_preview_requested=True
        self._preview_save_job=(self._latest_status or {}).get('job_id')
        self.play_preview()

    def _download_root(self):
        return self.config.get('downloads_root',str(Path.home()/'Downloads'/'RenderBridge'))

    def _save_ready_preview(self,path):
        try:
            target=save_copy(path,self._download_root(),getattr(self,'_preview_save_job',None) or self._latest_status['job_id'],'preview',{'quality':'540x960 lightweight preview, not native final'})
            self.download_info.configure(text='Saved preview: '+str(target))
        except Exception as e:self.download_info.configure(text='Preview download failed: '+str(e))

    def download_final(self,kind='final'):
        if getattr(self,'_download_busy',False):return
        status=dict(self._latest_status or {});data=dict(self._latest_data or {});path=data.get('mp4_path')
        if not path:
            self.download_info.configure(text='Native MP4 not yet available. Production files unchanged.');return
        self._download_busy=True
        self.download_info.configure(text='CPU: checking full MP4, then copying exact original bytes...')
        def work():
            try:
                cfg,_=read_json_retry(Path(self.config['active_worker_config']))
                p=resolve_under(Path(path),Path(self.config['local_workspace'])/'results')
                if p is None:raise ValueError('MP4 outside finalized local results')
                record=validate_mp4(p,status,cfg['ffmpeg_executable'],cfg['ffprobe_executable'])
                target=save_copy(p,self._download_root(),status['job_id'],kind,record)
                note='Saved original-quality MP4: '+str(target)+' | Remote verification: '+('verified' if record['remote_verified'] else 'pending')
            except Exception as e:note='MP4 download failed safely: '+str(e)
            self._download_busy=False
            if not self._closing:self.root.after(0,lambda:self.download_info.configure(text=note))
        threading.Thread(target=work,daemon=True).start()

    def _open_preview(self, path):
        cache = (self.config_path.parent / "cache").resolve(strict=True)
        safe = resolve_under(path, cache)
        if safe and safe.is_file() and safe.suffix.lower() == ".mp4":
            try:
                os.startfile(str(safe))
            except OSError:
                self.play_message.configure(text="Preview is ready, but Windows could not open the default video player.")

    def close(self):
        self._closing = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        if self._progress_animation_after_id is not None:
            try:
                self.root.after_cancel(self._progress_animation_after_id)
            except tk.TclError:
                pass
            self._progress_animation_after_id = None
        with self._encode_lock:
            process = self._encode_process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    MonitorWindow(args.config).run()


if __name__ == "__main__":
    main()
