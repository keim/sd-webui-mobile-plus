# Mobile Plus installer: WebUI's launcher runs this file with
# the venv's Python before the UI starts. It makes sure the
# backend's in-process libraries are present: rembg (pinned,
# below) and simple-lama-inpainting (further below). The
# rembg section: the
# workbench backend's auto-select runs rembg in-process
# (since 2026-12-02; the sd-webui-rembg extension is no
# longer involved). The style mirrors sd-webui-rembg's own
# install.py: --no-deps so the shared venv's torch stack is
# never touched, and the few runtime deps rembg needs are
# installed only when missing (an existing onnxruntime —
# CPU or GPU build, same module name — is respected as-is).
# Failures are reported but never raised: the backend
# degrades to a "rembg_unavailable" error and the rest of
# Mobile Plus keeps working.
import launch

_REMBG_VERSION = "2.0.71"

try:
    _installed = None
    if launch.is_installed("rembg"):
        import importlib.metadata

        try:
            _installed = importlib.metadata.version("rembg")
        except Exception:  # noqa: BLE001 - treat as missing
            _installed = None
    if _installed != _REMBG_VERSION:
        launch.run_pip(
            f"install rembg=={_REMBG_VERSION} --no-deps",
            "rembg for sd-webui-mobile-plus")

    for _dep in ["onnxruntime", "pymatting", "pooch"]:
        if not launch.is_installed(_dep):
            launch.run_pip(
                f"install {_dep}", f"{_dep} for sd-webui-mobile-plus")
except Exception as e:  # noqa: BLE001 - never break WebUI startup
    print(f"[Mobile+] rembg install failed: {e}")

# The LaMa inpainting action （消しゴム filter, 2026-12-06)
# runs simple-lama-inpainting in the aux worker. Its
# metadata pins numpy <2 and pillow <10 (Forge runs numpy
# 2.x / pillow 13 — the inference path works with them in
# practice) and its declared deps would drag in a second
# opencv build, so the package goes in with --no-deps: its
# runtime imports (torch, numpy, cv2, PIL) are all part of
# Forge's stack, and the `fire` package is only used by its
# CLI entry point, which is never imported here. The model
# file (~200 MB) downloads on first use into the torch hub
# cache. Failures degrade to "lama_unavailable".
_LAMA_VERSION = "0.1.2"

try:
    _installed = None
    if launch.is_installed("simple-lama-inpainting"):
        import importlib.metadata

        try:
            _installed = importlib.metadata.version(
                "simple-lama-inpainting")
        except Exception:  # noqa: BLE001 - treat as missing
            _installed = None
    if _installed != _LAMA_VERSION:
        launch.run_pip(
            f"install simple-lama-inpainting=={_LAMA_VERSION} --no-deps",
            "simple-lama-inpainting for sd-webui-mobile-plus")
except Exception as e:  # noqa: BLE001 - never break WebUI startup
    print(f"[Mobile+] simple-lama-inpainting install failed: {e}")
