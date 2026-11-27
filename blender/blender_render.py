"""Trusted helper passed by worker.py to Blender (never taken from a submitted job)."""
import json
import os
import struct
import sys
import zlib
from pathlib import Path

import bpy


def fail(message):
    print("RENDERBRIDGE_ERROR: " + message, file=sys.stderr)
    raise RuntimeError(message)


def check_assets(settings):
    bundle = Path(settings["bundle_root"]).resolve()
    allowed = [bundle, *(Path(item).resolve() for item in settings.get("asset_roots", []))]
    missing = []
    escaped = []
    for image in bpy.data.images:
        if image.packed_file or not image.filepath:
            continue
        path = Path(bpy.path.abspath(image.filepath)).resolve()
        if not path.is_file():
            missing.append(str(path))
        elif not any(path == root or root in path.parents for root in allowed):
            escaped.append(str(path))
    for collection_name in ("libraries", "movieclips", "fonts", "sounds", "volumes", "cache_files"):
        for datablock in getattr(bpy.data, collection_name, []):
            raw_path = getattr(datablock, "filepath", "")
            if not raw_path:
                continue
            if getattr(datablock, "packed_file", None) is not None:
                continue
            if collection_name == "fonts" and raw_path == "<builtin>":
                continue
            path = Path(bpy.path.abspath(raw_path)).resolve()
            if not path.is_file():
                missing.append(str(path))
            elif not any(path == root or root in path.parents for root in allowed):
                escaped.append(str(path))
    if missing:
        fail("Missing referenced assets: " + "; ".join(missing[:20]))
    if escaped:
        fail("Asset references escape the submitted bundle/asset_directories allowlist: " + "; ".join(escaped[:20]))


def enable_cycles_gpu(settings):
    addon = bpy.context.preferences.addons.get("cycles")
    if addon is None:
        try:
            bpy.ops.preferences.addon_enable(module="cycles")
            addon = bpy.context.preferences.addons.get("cycles")
        except Exception as exc:
            fail("Cycles GPU support could not be enabled: " + str(exc))
    if addon is None:
        fail("Cycles add-on is unavailable")
    preferences = addon.preferences
    name_hint = settings.get("gpu_device_name_contains", "NVIDIA GeForce RTX 3050")
    backends = settings.get("gpu_backends", ["OPTIX", "CUDA"])
    selected = None
    for backend in backends:
        try:
            preferences.compute_device_type = backend
            preferences.get_devices()
            devices = list(getattr(preferences, "devices", []))
        except Exception as exc:
            print(f"RENDERBRIDGE_GPU_BACKEND_UNAVAILABLE: {backend}: {exc}")
            continue
        candidates = [device for device in devices if device.type == backend and
                      (not name_hint or name_hint.casefold() in device.name.casefold())]
        for device in devices:
            device.use = device in candidates
        if candidates:
            selected = (backend, candidates[0])
            break
    if selected is None:
        fail(f"No requested Cycles GPU found for backends {backends} and name filter {name_hint!r}")
    scene = bpy.context.scene
    if scene.render.engine == "CYCLES":
        scene.cycles.device = "GPU"
    backend, device = selected
    print(f"RENDERBRIDGE_GPU_SELECTED: backend={backend}; device={device.name}; type={device.type}")
    return {"backend": backend, "device_name": device.name, "device_type": device.type}


def write_device_report(settings, details):
    report_path = settings.get("report_path")
    if not report_path:
        return
    report = {"blender_version": bpy.app.version_string, "render_engine": bpy.context.scene.render.engine, **details}
    Path(report_path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def validate_png(path, width, height):
    try:
        with Path(path).open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            got_width = got_height = 0
            saw_data = False
            while True:
                header = stream.read(8)
                if len(header) != 8:
                    return False
                length, kind = struct.unpack(">I4s", header)
                if length > 2**31:
                    return False
                body = stream.read(length)
                stored = stream.read(4)
                if len(body) != length or len(stored) != 4:
                    return False
                if struct.unpack(">I", stored)[0] != (zlib.crc32(body, zlib.crc32(kind)) & 0xffffffff):
                    return False
                if kind == b"IHDR":
                    got_width, got_height = struct.unpack(">II", body[:8])
                elif kind == b"IDAT":
                    saw_data = True
                elif kind == b"IEND":
                    return length == 0 and saw_data and got_width == width and got_height == height and stream.read(1) == b""
    except (OSError, ValueError, struct.error):
        return False


def durable_frame(temp_path, final_path, width, height):
    temp_path, final_path = Path(temp_path), Path(final_path)
    if not validate_png(temp_path, width, height):
        fail("batch frame failed PNG validation before finalization: " + str(temp_path))
    with temp_path.open("r+b") as stream:
        stream.flush()
        os.fsync(stream.fileno())
        if os.name == "nt":
            import ctypes
            import msvcrt
            handle = msvcrt.get_osfhandle(stream.fileno())
            if not ctypes.windll.kernel32.FlushFileBuffers(ctypes.c_void_p(handle)):
                fail("FlushFileBuffers failed before frame rename: " + str(temp_path))
    if final_path.exists():
        import hashlib
        def digest(path):
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()
        if digest(final_path) != digest(temp_path):
            fail("finalized frame conflict; preserving existing file: " + str(final_path))
        temp_path.unlink(missing_ok=True)
        return
    os.replace(temp_path, final_path)


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
        if os.name == "nt":
            import ctypes, msvcrt
            handle = msvcrt.get_osfhandle(stream.fileno())
            if not ctypes.windll.kernel32.FlushFileBuffers(ctypes.c_void_p(handle)):
                fail("FlushFileBuffers failed for batch progress metadata")
    os.replace(temp, path)


def main():
    try:
        settings_path = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
    except (ValueError, IndexError):
        fail("Worker settings path is missing")
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    if settings.get("action") == "validate":
        check_assets(settings)
        print("RENDERBRIDGE_VALIDATION_OK")
        return
    if settings.get("action") == "render_batch":
        scene = bpy.context.scene
        check_assets(settings)
        device_info = {"backend": "engine-managed", "device_name": "engine-managed GPU", "device_type": "GPU"}
        if settings.get("device") == "GPU":
            if scene.render.engine == "CYCLES":
                device_info = enable_cycles_gpu(settings)
            else:
                print("RENDERBRIDGE_GPU_MODE: Blender engine manages GPU selection")
        elif scene.render.engine == "CYCLES":
            scene.cycles.device = "CPU"
            device_info = {"backend": "CPU", "device_name": "CPU", "device_type": "CPU"}
        else:
            fail("CPU fallback is supported only for Cycles projects")
        write_device_report(settings, device_info)
        finalized = []
        for item in settings.get("frames", []):
            frame = int(item["frame"])
            scene.frame_set(frame)
            scene.render.resolution_x = int(settings["width"])
            scene.render.resolution_y = int(settings["height"])
            scene.render.resolution_percentage = 100
            scene.render.fps = int(settings["fps"])
            scene.render.image_settings.file_format = "PNG"
            scene.render.filepath = str(Path(item["temporary_output"]).resolve())
            scene.render.use_file_extension = False
            try:
                bpy.ops.render.render(write_still=True)
                durable_frame(item["temporary_output"], item["final_output"], settings["width"], settings["height"])
                report = {"blender_version": bpy.app.version_string, "render_engine": scene.render.engine, **device_info,
                          "frame": frame, "checkpoint_state": "local_finalized"}
                Path(item["report_path"]).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                import hashlib
                h = hashlib.sha256()
                with Path(item["final_output"]).open("rb") as completed:
                    for block in iter(lambda: completed.read(1024 * 1024), b""):
                        h.update(block)
                finalized.append({"frame": frame, "filename": Path(item["final_output"]).name,
                                  "bytes": Path(item["final_output"]).stat().st_size, "sha256": h.hexdigest(),
                                  "width": settings["width"], "height": settings["height"], "state": "local_finalized"})
                if settings.get("progress_path"):
                    atomic_json(settings["progress_path"], {"schema": "renderbridge.batch-progress.v1", "job_id": settings["job_id"],
                                "frames": list(finalized), "updated_utc": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})
                print(f"RENDERBRIDGE_FRAME_FINALIZED: {frame}")
            except Exception as exc:
                print(f"RENDERBRIDGE_BATCH_FRAME_ERROR: frame={frame}; {type(exc).__name__}: {exc}", file=sys.stderr)
                raise
        print("RENDERBRIDGE_BATCH_OK")
        return
    scene = bpy.context.scene
    check_assets(settings)
    device_info = {"backend": "engine-managed", "device_name": "engine-managed GPU", "device_type": "GPU"}
    if settings.get("device") == "GPU":
        if scene.render.engine == "CYCLES":
            device_info = enable_cycles_gpu(settings)
        else:
            print("RENDERBRIDGE_GPU_MODE: Blender engine manages GPU selection")
    elif scene.render.engine == "CYCLES":
        scene.cycles.device = "CPU"
        device_info = {"backend": "CPU", "device_name": "CPU", "device_type": "CPU"}
    else:
        fail("CPU fallback is supported only for Cycles projects; this Blender render engine needs a working GPU")
    scene.frame_set(int(settings["frame"]))
    scene.render.resolution_x = int(settings["width"])
    scene.render.resolution_y = int(settings["height"])
    scene.render.resolution_percentage = 100
    scene.render.fps = int(settings["fps"])
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = str(Path(settings["output"]).resolve())
    scene.render.use_file_extension = True
    write_device_report(settings, device_info)
    bpy.ops.render.render(write_still=True)
    target = Path(settings["output"]).resolve()
    if not target.is_file() or target.stat().st_size == 0:
        fail("Blender returned without creating a non-empty frame")
    print("RENDERBRIDGE_FRAME_OK: " + str(target))


main()
