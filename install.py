# Mobile Plus installer: WebUI's launcher runs this file with
# the venv's Python before the UI starts. It makes sure the
# rembg library is present at the pinned version: the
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
