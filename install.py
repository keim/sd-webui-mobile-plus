# Mobile Plus installer: WebUI's launcher runs this file with
# the venv's Python before the UI starts. It makes sure the
# backend's in-process libraries are present: rembg (pinned,
# below) and dghs-imgutils for face detection (further
# below). The rembg section: the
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

# The face-detection action runs dghs-imgutils in-process
# (since 2026-12-03). Its metadata pins numpy <2 (Forge runs
# numpy 2.x — the detect path works with it in practice) and
# its full dependency set would drag in a CPU onnxruntime
# over the GPU build, so everything goes in with --no-deps:
# the package itself plus the small modules its detect
# import chain actually touches (list verified on illu,
# 2026-12-03). Failures degrade to "imgutils_unavailable".
_IMGUTILS_VERSION = "0.19.0"
_IMGUTILS_DEPS = [
    "hbutils", "hfutils", "deprecation", "urlobject",
    "pyrfc6266", "wcmatch", "bracex", "bitmath",
    "pytimeparse", "natsort", "random_user_agent",
]

try:
    _installed = None
    if launch.is_installed("dghs-imgutils"):
        import importlib.metadata

        try:
            _installed = importlib.metadata.version("dghs-imgutils")
        except Exception:  # noqa: BLE001 - treat as missing
            _installed = None
    if _installed != _IMGUTILS_VERSION:
        launch.run_pip(
            f"install dghs-imgutils=={_IMGUTILS_VERSION} --no-deps",
            "imgutils for sd-webui-mobile-plus")
    for _dep in _IMGUTILS_DEPS:
        if not launch.is_installed(_dep):
            launch.run_pip(
                f"install {_dep} --no-deps",
                f"{_dep} for sd-webui-mobile-plus")
except Exception as e:  # noqa: BLE001 - never break WebUI startup
    print(f"[Mobile+] imgutils install failed: {e}")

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
