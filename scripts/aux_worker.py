"""Auxiliary inference worker for the Mobile+ workbench.

Spawned and owned by scripts/workbench_backend.py. The
backend's AI features — auto-select (rembg), focus
depth (Depth Anything), face detection (imgutils) and
LaMa inpainting (simple-lama-inpainting, added 2026-12-06) — used
to run in the WebUI process itself, where onnxruntime's
CUDA arena and the cached sessions held their peak VRAM
until the WebUI restarted (~10 GB across a session,
measured 2026-12-03), eventually starving generation into
CUDA out-of-memory. They now run HERE, in one child
process the backend keeps alive for the client's
process-pane session: when the client leaves the pane the
backend sends {"kind": "shutdown"} and this process exits,
returning all of its VRAM to the OS at once.

Protocol: JSON lines on stdin/stdout, one request and one
response per line. Requests carry "kind" plus the action's
args and an "id" the response echoes. The actual inference
implementations are imported from workbench_backend (same
directory) so there is exactly one copy of each; their
caches live and die with this process.

Lifetime safety nets: stdin EOF (the WebUI process died and
the pipe closed) exits the loop, and so does 15 minutes
without a request — a leaked worker must never hold VRAM
forever.
"""

import json
import os
import select
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import workbench_backend as wb  # noqa: E402

_IDLE_LIMIT_SECONDS = 900
_READ_CHUNK = 65536


def _handle(req):
    kind = req.get("kind")
    try:
        if kind == "removeBackground":
            return {
                "ok": True,
                "imageBase64": wb._rembg_mask(
                    req.get("imageBase64") or "", req.get("model") or "u2net"
                ),
            }
        if kind == "estimateDepth":
            return {
                "ok": True,
                "imageBase64": wb._depth_map(req.get("imageBase64") or ""),
            }
        if kind == "detectFaces":
            return {
                "ok": True,
                "faces": wb._detect_faces(req.get("imageBase64") or ""),
            }
        if kind == "lamaInpaint":
            return {
                "ok": True,
                "imageBase64": wb._lama_inpaint(
                    req.get("imageBase64") or "",
                    req.get("maskBase64") or "",
                ),
            }
        return {"ok": False, "error": f"unknown kind: {kind}"}
    except ImportError:
        return {
            "ok": False,
            "error": {
                "removeBackground": "rembg_unavailable",
                "estimateDepth": "depth_unavailable",
                "detectFaces": "imgutils_unavailable",
                "lamaInpaint": "lama_unavailable",
            }.get(kind, "unavailable"),
        }
    except Exception as e:  # noqa: BLE001 - reported to the client
        prefix = {
            "removeBackground": "rembg failed",
            "estimateDepth": "depth failed",
            "detectFaces": "face detection failed",
            "lamaInpaint": "lama failed",
        }.get(kind, "aux failed")
        return {"ok": False, "error": f"{prefix}: {e}"}


def main():
    buf = b""
    last_request = time.monotonic()
    while True:
        if buf.find(b"\n") < 0:
            idle_for = time.monotonic() - last_request
            if idle_for >= _IDLE_LIMIT_SECONDS:
                return
            ready, _, _ = select.select(
                [sys.stdin.buffer], [], [],
                min(30.0, _IDLE_LIMIT_SECONDS - idle_for),
            )
            if not ready:
                continue
            chunk = os.read(0, _READ_CHUNK)
            if not chunk:  # parent gone: the pipe closed
                return
            buf += chunk
            # A request line (base64 image) is usually much
            # larger than one read: loop back and keep
            # reading until a full line has arrived.
            continue
        line, buf = buf.split(b"\n", 1)
        line = line.strip()
        if not line:
            continue
        last_request = time.monotonic()
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if req.get("kind") == "shutdown":
            sys.stdout.write(json.dumps({"ok": True}) + "\n")
            sys.stdout.flush()
            return
        res = _handle(req)
        res["id"] = req.get("id")
        sys.stdout.write(json.dumps(res) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
