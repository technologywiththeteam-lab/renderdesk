"""RenderDesk Three.js worker v1.0.0

Renders Three.js scene jobs alongside the existing Blender RenderBridge worker.
Inbox:    <drive_root>\\jobs_threejs\\<job_id>\\   (job.json + project bundle zip + READY marker)
Results:  <drive_root>\\results\\<job_id>\\frames\\ (+ frames_manifest.json)
Status:   <drive_root>\\status\\<job_id>.json      (RenderBridge v1.1 job-status shape)
Heartbeat:<drive_root>\\status\\heartbeat_threejs.json  (separate file; never touches the
          Blender worker's heartbeat.json)

A job renders via node server.mjs + render.mjs (puppeteer-core + local Chrome).
The page contract comes from the job bundle's index.html + src/:
  window.__ready === true once loaded
  window.__renderFrame(T_seconds, spp) -> base64 RGBA (w*h*4)
Raw .rgba frames are converted to <job_id>_XXXX.png with ffmpeg and kept LOCAL
(50-frame checkpoints are local only; frames are never uploaded, only the final MP4 and manifest).
When all frames are done, a high-quality MP4 is assembled on the laptop and only
the MP4 + frames_manifest.json + status json are uploaded to Drive. Local frames
are retained until independent remote verification and explicit cleanup.

job.json fields:
  job_id, channel, version, fps, resolution_x, resolution_y,
  project_bundle            zip filename inside the job folder
  frames                    explicit frame list (optional)
  frame_start, frame_end,   range mode (optional when frames given)
  frame_step                default 1
  samples_per_pixel         default from config
  angle                     default from config ("" = Chrome default backend)
  encode_preview            default true when frame_step == 1 and >1 frame
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

import hidden_process
hidden_process.install(globals())

WORKER_VERSION = "threejs-1.0.3-qa"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class Worker:
    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.drive = Path(self.config["drive_root"])
        self.local = Path(self.config["local_workspace"])
        self.runtime = Path(self.config["runtime_dir"])
        self.chrome = self.config["chrome_executable"]
        self.ffmpeg = self.config["ffmpeg_executable"]
        self.poll = int(self.config.get("poll_seconds", 20))
        self.hb_interval = int(self.config.get("heartbeat_interval_seconds", 15))
        self.checkpoint_every = int(self.config.get("checkpoint_every_frames", 50))
        self.inbox_name = self.config.get("inbox_name", "jobs_threejs")
        for name in ("jobs", "status", "logs"):
            (self.local / name).mkdir(parents=True, exist_ok=True)
        self.stop = False
        self.state = "idle"
        self.job_id = None
        self.stage = None
        self.job = None

    # ---- status + heartbeat -------------------------------------------------
    def heartbeat(self) -> None:
        value = {"worker": "renderdesk-threejs", "worker_version": WORKER_VERSION,
                 "state": self.state, "job_id": self.job_id, "current_stage": self.stage,
                 "last_update_utc": utc_now(), "pid": os.getpid()}
        write_json(self.local / "status" / "heartbeat_threejs.json", value)
        try:
            write_json(self.drive / "status" / "heartbeat_threejs.json", value)
        except OSError:
            pass

    def heartbeat_loop(self) -> None:
        while not self.stop:
            try:
                self.heartbeat()
            except OSError:
                pass
            time.sleep(self.hb_interval)

    def publish(self, job: dict) -> None:
        job["last_update_utc"] = utc_now()
        write_json(self.local / "status" / f"{job['job_id']}.json", job)
        try:
            write_json(self.drive / "status" / f"{job['job_id']}.json", job)
        except OSError:
            pass

    def log(self, job_id: str, line: str) -> None:
        with (self.local / "logs" / f"{job_id}.log").open("a", encoding="utf-8") as stream:
            stream.write(line.rstrip("\n") + "\n")

    # ---- drive io ------------------------------------------------------------
    def copy_to_drive(self, source: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        expected = sha256(source)
        if destination.exists() and sha256(destination) == expected:
            return
        partial = destination.with_name(destination.name + ".partial")
        partial.unlink(missing_ok=True)
        shutil.copy2(source, partial)
        if sha256(partial) != expected:
            partial.unlink(missing_ok=True)
            raise RuntimeError(f"Drive copy hash mismatch for {destination.name}")
        os.replace(partial, destination)

    # ---- job handling ---------------------------------------------------------
    def _is_completed(self, job_id: str) -> bool:
        try:
            p = self.local / "status" / (job_id + ".json")
            return p.is_file() and json.loads(p.read_text(encoding="utf-8")).get("state") == "completed"
        except Exception:
            return False

    def queue_jobs(self) -> list:
        inbox = self.drive / self.inbox_name
        if not inbox.is_dir():
            return []
        jobs = [p for p in inbox.iterdir()
                if p.is_dir() and (p / "READY").is_file() and not self._is_completed(p.name)]
        jobs.sort(key=lambda p: (p / "READY").stat().st_mtime_ns)
        return jobs

    @staticmethod
    def frame_list(spec: dict) -> list:
        if spec.get("frames"):
            return [int(f) for f in spec["frames"]]
        start, end = int(spec["frame_start"]), int(spec["frame_end"])
        step = int(spec.get("frame_step", 1))
        return list(range(start, end + 1, step))

    def validate_job(self, folder: Path) -> dict:
        manifest = folder / "job.json"
        if not manifest.is_file():
            raise ValueError("READY folder is missing job.json")
        spec = json.loads(manifest.read_text(encoding="utf-8"))
        for key in ("job_id", "fps", "resolution_x", "resolution_y", "project_bundle"):
            if key not in spec:
                raise ValueError(f"job.json is missing {key}")
        job_id = spec["job_id"].replace("-", "_")
        if not job_id.replace("_", "").isalnum():
            raise ValueError("job_id may contain only letters, digits, underscores and hyphens")
        spec["job_id"] = job_id
        frames = self.frame_list(spec)
        if not frames or min(frames) < 0 or max(frames) > 1000000:
            raise ValueError("empty or out-of-range frame list")
        spec["_frames"] = frames
        if not (folder / spec["project_bundle"]).is_file():
            raise ValueError(f"project bundle missing: {spec['project_bundle']}")
        return spec

    def prepare_project(self, spec: dict, folder: Path) -> Path:
        job_dir = self.local / "jobs" / spec["job_id"]
        project = job_dir / "project"
        if not (project / "index.html").is_file():
            if project.exists():
                shutil.rmtree(project)
            project.mkdir(parents=True)
            with zipfile.ZipFile(folder / spec["project_bundle"]) as zf:
                zf.extractall(project)
            if not (project / "index.html").is_file():
                raise RuntimeError("project bundle has no index.html at its root")
        # share the runtime's node_modules via a directory junction
        link = project / "node_modules"
        if not link.exists():
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.runtime / "node_modules")],
                           check=True, capture_output=True)
        for helper in ("server.mjs", "render.mjs"):
            shutil.copy2(self.runtime / helper, project / helper)
        return project

    def wait_for_server(self, timeout_s: int = 90) -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                with urlopen("http://localhost:5216/", timeout=5) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(2)
        raise RuntimeError("scene server did not come up on port 5216")

    def render_frames(self, spec: dict, project: Path, frames_dir: Path, log) -> None:
        frames = spec["_frames"]
        w, h = int(spec["resolution_x"]), int(spec["resolution_y"])
        spp = int(spec.get("samples_per_pixel", self.config.get("samples_per_pixel", 4)))
        fps = int(spec["fps"])
        angle = str(spec.get("angle", self.config.get("angle", "")))
        raw_dir = frames_dir / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["ROOT"] = str(project)
        env["CHROME"] = self.chrome
        env["ANGLE"] = angle
        env["OUTDIR"] = str(raw_dir)
        chunk = int(self.config.get("render_chunk_frames", 25))
        for i in range(0, len(frames), chunk):
            part = frames[i:i + chunk]
            todo = [f for f in part
                    if not (frames_dir / f"{spec['job_id']}_{f:04d}.png").is_file()]
            if not todo:
                continue
            cmd = ["node", "render.mjs", "--w", str(w), "--h", str(h),
                   "--spp", str(spp), "--fps", str(fps),
                   "--frames", ",".join(str(f) for f in todo)]
            self.log(spec["job_id"], f"[{utc_now()}] render chunk {todo[0]}..{todo[-1]} ({len(todo)} frames)")
            proc = subprocess.run(cmd, cwd=project, env=env, stdout=log, stderr=subprocess.STDOUT)
            if proc.returncode != 0:
                raise RuntimeError(f"render.mjs exited {proc.returncode} on chunk starting {todo[0]}")
            for f in todo:
                raw = raw_dir / f"f_{f:04d}.rgba"
                png = frames_dir / f"{spec['job_id']}_{f:04d}.png"
                if not raw.is_file():
                    raise RuntimeError(f"missing rendered frame {f}")
                conv = subprocess.run([self.ffmpeg, "-y", "-f", "rawvideo", "-pix_fmt", "rgba",
                                       "-s", f"{w}x{h}", "-i", str(raw), "-vf", "vflip", str(png)],
                                      stdout=log, stderr=subprocess.STDOUT)  # WebGL readPixels is bottom-up; vflip matches the Colab assembly
                if conv.returncode != 0 or not png.is_file():
                    raise RuntimeError(f"ffmpeg rgba->png conversion failed for frame {f}")
                raw.unlink()
                done = len([p for p in frames_dir.glob(f"{spec['job_id']}_*.png")])
                self.job.update(frames_completed=done,
                                progress_percent=round(100 * done / len(frames), 1),
                                current_stage=f"rendering frame {f} ({done}/{len(frames)})")
                if done % self.checkpoint_every == 0 or done == len(frames):
                    self.log(spec["job_id"], f"[{utc_now()}] local checkpoint at {done}/{len(frames)} frames")
                    self.publish(self.job)

    def encode_mp4(self, spec: dict, frames_dir: Path, log) -> Path:
        """Assemble a high-quality MP4 from the local frames (concat demuxer, so
        sparse frame lists work too)."""
        job_id = spec["job_id"]
        fps = int(spec["fps"])
        mp4 = self.local / "jobs" / job_id / f"{job_id}.mp4"
        frames = spec['_frames']
        if frames != list(range(frames[0],frames[0]+len(frames))):
            raise ValueError('MP4 delivery requires a contiguous frame range')
        crf = str(self.config.get('crf',14))
        cmd = [self.ffmpeg,'-y','-framerate',str(fps),'-start_number',str(frames[0]),
               '-i',str(frames_dir / (job_id+'_%04d.png')),'-frames:v',str(len(frames)),
               '-an','-c:v','libx264','-preset','slow','-pix_fmt','yuv420p',
               '-crf',crf,'-r',str(fps),'-movflags','+faststart',str(mp4)]
        proc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)
        if proc.returncode != 0 or not mp4.is_file():
            raise RuntimeError("MP4 assembly failed")
        probe = Path(self.ffmpeg).with_name('ffprobe.exe')
        info=json.loads(subprocess.check_output([str(probe),'-v','error','-count_frames','-show_streams','-of','json',str(mp4)]))['streams']
        if len(info)!=1:raise RuntimeError('Expected one silent video stream')
        v=info[0];num,den=map(int,v['avg_frame_rate'].split('/'))
        if int(v.get('nb_read_frames',0))!=len(frames) or num/den!=fps or v.get('width')!=int(spec['resolution_x']) or v.get('height')!=int(spec['resolution_y']):
            raise RuntimeError('MP4 exact frame count/fps/resolution check failed; original frames retained')
        subprocess.run([self.ffmpeg,'-v','error','-xerror','-i',str(mp4),'-f','null','-'],stdout=log,stderr=log,check=True)
        return mp4

    def process(self, folder: Path) -> None:
        spec = self.validate_job(folder)
        job_id = spec["job_id"]
        frames = spec["_frames"]
        status_path = self.local / "status" / f"{job_id}.json"
        previous = {}
        if status_path.is_file():
            try:
                previous = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                previous = {}
        if previous.get("state") == "completed":
            return
        attempts = int(previous.get("attempts", 0)) + (0 if previous.get("state") == "rendering" else 1)
        self.job = {"job_id": job_id, "channel": spec.get("channel", "unknown"),
                    "version": spec.get("version", "1"), "worker_version": WORKER_VERSION,
                    "engine": "threejs", "state": "rendering", "frames_total": len(frames),
                    "frames_completed": 0, "progress_percent": 0,
                    "current_stage": "preparing project", "error_message": None,
                    "attempts": attempts, "last_update_utc": utc_now(),
                    "output_path": None, "output_type": "mp4", "fps":int(spec["fps"]), "resolution_x":int(spec["resolution_x"]), "resolution_y":int(spec["resolution_y"]), "frame_start":int(spec["frame_start"]), "frame_end":int(spec["frame_end"])}
        self.job_id, self.state = job_id, "rendering"
        self.publish(self.job)
        log_path = self.local / "logs" / f"{job_id}.log"
        server = None
        try:
            with log_path.open("a", encoding="utf-8", buffering=1) as log:
                log.write(f"\n[{utc_now()}] Attempt {attempts}; source bundle {folder}\n")
                project = self.prepare_project(spec, folder)
                env = dict(os.environ); env["ROOT"] = str(project)
                server = subprocess.Popen(["node", "server.mjs"], cwd=project, env=env,
                                          stdout=log, stderr=subprocess.STDOUT,
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.wait_for_server()
                frames_dir = self.local / "jobs" / job_id / "frames"
                frames_dir.mkdir(parents=True, exist_ok=True)
                self.job["current_stage"] = "rendering frames"
                self.publish(self.job)
                self.render_frames(spec, project, frames_dir, log)
                self.state,self.stage="encoding","assembling MP4"
                self.job.update(state="encoding",current_stage="assembling MP4")
                self.publish(self.job)
                mp4 = self.encode_mp4(spec, frames_dir, log)
                # Additive QA exports. A QA-export failure never deletes/invalidates the master.
                try:
                    from qa_exports import export_qa
                    qa_dir = self.local / "jobs" / job_id / "qa"
                    export_qa(mp4, qa_dir, self.ffmpeg, Path(self.ffmpeg).with_name("ffprobe.exe"))
                    for artifact in qa_dir.iterdir():
                        if artifact.is_file():
                            self.copy_to_drive(artifact, self.drive / "results" / job_id / "qa" / artifact.name)
                    self.job["qa_exports"] = "available"
                except Exception as qa_error:
                    self.job["qa_exports"] = "failed"
                    self.job["qa_export_error"] = str(qa_error)
                    log.write("QA export failed: " + str(qa_error) + "\n")
                remote_mp4 = self.drive / "results" / f"{job_id}.mp4"
                self.state,self.stage="uploading","copying MP4 to Drive"
                self.job.update(state="uploading",current_stage=self.stage);self.publish(self.job)
                self.copy_to_drive(mp4, remote_mp4)
                self.state,self.stage="verifying","verifying mounted MP4 SHA256"
                self.job.update(state="verifying",current_stage=self.stage);self.publish(self.job)
                if sha256(remote_mp4) != sha256(mp4):
                    raise RuntimeError("Drive MP4 hash mismatch after upload")
                self.job["frames_retained_pending_remote_verification"] = True  # cleanup requires independent cloud verification
                manifest = {"job_id": job_id, "engine": "threejs", "worker_version": WORKER_VERSION,
                            "fps": int(spec["fps"]), "resolution_x": int(spec["resolution_x"]),
                            "resolution_y": int(spec["resolution_y"]),
                            "samples_per_pixel": int(spec.get("samples_per_pixel",
                                                              self.config.get("samples_per_pixel", 4))),
                            "frames": spec["_frames"],
                            "mp4_file": f"{job_id}.mp4", "mp4_sha256": sha256(mp4),
                            "created_utc": utc_now()}
                manifest_path = self.local / "jobs" / job_id / "frames_manifest.json"
                write_json(manifest_path, manifest)
                self.copy_to_drive(manifest_path, self.drive / "results" / job_id / "frames_manifest.json")
                try:
                    (folder / "READY").unlink(missing_ok=True)  # retire marker so the queue advances
                except OSError:
                    pass
                self.job.update(state="completed", current_stage="MP4 copied to Drive; local frames retained pending remote verification",
                                progress_percent=100,
                                output_path=str(remote_mp4),
                                output_type="mp4",
                                output_sha256=sha256(mp4),
                                completed_utc=utc_now())
                self.publish(self.job)
        except Exception as exc:
            self.log(job_id, traceback.format_exc())
            self.job.update(state="failed", current_stage="failed",
                            error_message=f"{type(exc).__name__}: {exc}")
            self.publish(self.job)
        finally:
            if server is not None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
            self.job_id, self.state, self.stage, self.job = None, "idle", None, None
            self.heartbeat()

    def run(self) -> None:
        hb = threading.Thread(target=self.heartbeat_loop, daemon=True)
        hb.start()
        while not self.stop:
            try:
                jobs = self.queue_jobs() if self.drive.is_dir() else []
                if not self.drive.is_dir():
                    self.state, self.stage = "drive_unavailable", "Waiting for Google Drive mount"
            except OSError:
                jobs, self.state, self.stage = [], "drive_unavailable", None
            for folder in jobs:
                self.process(folder)
                break
            else:
                if self.state not in ("drive_unavailable",):
                    self.state, self.stage = "idle", None
            time.sleep(self.poll)


def main() -> int:
    config = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("config.json")
    try:
        Worker(config).run()
    except Exception as exc:
        print(f"threejs worker startup error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
