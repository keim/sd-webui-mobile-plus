#!/usr/bin/env python3
"""Standalone Mobile+ app (keim 2027-01-02).

Runs the exact same workbench backend + built frontend as the
Forge extension, without Forge: a plain Starlette app (no
FastAPI / pydantic-core, so it installs cleanly in Termux)
serving /mobileplus/ from this repository's workbench/ folder.

The only differences from extension mode are configuration:
where the SD API lives (a remote illu is fine — generation
works whenever it is reachable), where state is stored, and
which feature groups are enabled. AI helpers, model-file
management and Civitai import need Forge's local GPU stack /
filesystem, so they default to disabled here and the client
greys them out; manga, process editing, archive, stamps,
fonts and history all work offline.

Termux quick start:

    pkg install python python-pillow git
    pip install starlette uvicorn
    git clone https://github.com/keim/sd-webui-mobile-plus
    cd sd-webui-mobile-plus
    python standalone.py --sdapi http://<illu-host>:7860

then open http://127.0.0.1:7861/mobileplus/ in the phone
browser (localhost is a secure context, so PWA install and
the service worker work). Update with `git pull` — the
frontend ships prebuilt, no bun build on the phone.

Configuration, in increasing precedence: defaults, a JSON
file (mobile-plus.json next to this script, or
$MOBILE_PLUS_CONFIG), environment variables, CLI flags.
JSON keys mirror the CLI: host, port, sdapi, data_dir,
model_dirs {checkpoint, lora}, features {ai,
modelManagement, civitai}.
"""

import argparse
import importlib.util
import json
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))


def _load_backend():
    path = os.path.join(ROOT, "scripts", "workbench_backend.py")
    spec = importlib.util.spec_from_file_location(
        "mobile_plus_workbench_backend", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _env_bool(name):
    value = os.environ.get(name)
    if value is None:
        return None
    return value.strip().lower() in ("1", "true", "yes", "on")


def load_config(argv=None):
    config = {
        "host": "127.0.0.1",
        "port": 7861,
        "sdapi": "http://127.0.0.1:7860",
        "data_dir": os.path.join(
            os.path.expanduser("~"), ".mobile-plus",
            "workbench-data"),
        "model_dirs": {},
        "features": {"ai": False, "modelManagement": False,
                     "civitai": False},
    }
    config_path = os.environ.get("MOBILE_PLUS_CONFIG") or os.path.join(
        ROOT, "mobile-plus.json")
    if os.path.isfile(config_path):
        with open(config_path, encoding="utf-8") as f:
            file_config = json.load(f)
        for key, value in file_config.items():
            if key == "features" and isinstance(value, dict):
                config["features"].update(value)
            elif key in config:
                config[key] = value
    if os.environ.get("MOBILE_PLUS_HOST"):
        config["host"] = os.environ["MOBILE_PLUS_HOST"]
    if os.environ.get("MOBILE_PLUS_PORT"):
        config["port"] = int(os.environ["MOBILE_PLUS_PORT"])
    if os.environ.get("MOBILE_PLUS_SDAPI"):
        config["sdapi"] = os.environ["MOBILE_PLUS_SDAPI"]
    if os.environ.get("MOBILE_PLUS_DATA_DIR"):
        config["data_dir"] = os.environ["MOBILE_PLUS_DATA_DIR"]
    for env_name, feature in (
            ("MOBILE_PLUS_AI", "ai"),
            ("MOBILE_PLUS_MODEL_MANAGEMENT", "modelManagement"),
            ("MOBILE_PLUS_CIVITAI", "civitai")):
        value = _env_bool(env_name)
        if value is not None:
            config["features"][feature] = value

    parser = argparse.ArgumentParser(
        description="Mobile+ standalone app")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--sdapi", default=None,
        help="SD API base URL (remote illu is fine)")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--checkpoint-dir", default=None)
    parser.add_argument("--lora-dir", default=None)
    parser.add_argument("--enable-ai", action="store_true")
    parser.add_argument("--enable-model-management",
                        action="store_true")
    parser.add_argument("--enable-civitai", action="store_true")
    args = parser.parse_args(argv)
    if args.host:
        config["host"] = args.host
    if args.port:
        config["port"] = args.port
    if args.sdapi:
        config["sdapi"] = args.sdapi
    if args.data_dir:
        config["data_dir"] = args.data_dir
    if args.checkpoint_dir:
        config["model_dirs"]["checkpoint"] = args.checkpoint_dir
        config["features"]["modelManagement"] = True
    if args.lora_dir:
        config["model_dirs"]["lora"] = args.lora_dir
        config["features"]["modelManagement"] = True
    if args.enable_ai:
        config["features"]["ai"] = True
    if args.enable_model_management:
        config["features"]["modelManagement"] = True
    if args.enable_civitai:
        config["features"]["civitai"] = True
    config["data_dir"] = os.path.expanduser(config["data_dir"])
    return config


def create_app(config):
    from starlette.applications import Starlette
    from starlette.responses import RedirectResponse
    from starlette.routing import Mount, Route
    from starlette.staticfiles import StaticFiles

    async def root_redirect(request):
        return RedirectResponse(url="/mobileplus/")

    app = Starlette(routes=[
        Route("/", root_redirect),
        Route("/mobileplus", root_redirect),
    ])
    backend = _load_backend()
    # Registered BEFORE the static mount so the api/files
    # routes win over it (same order as the extension).
    backend.register_workbench(app, ROOT, config={
        "mode": "standalone",
        "sdapi_base": config["sdapi"],
        "data_dir": config["data_dir"],
        "model_dirs": config["model_dirs"] or None,
        "features": config["features"],
    })
    app.router.routes.append(Mount(
        "/mobileplus",
        app=StaticFiles(directory=os.path.join(ROOT, "workbench"),
                        html=True),
        name="mobileplus-workbench"))
    return app


def main(argv=None):
    config = load_config(argv)
    try:
        import uvicorn
    except ImportError:
        print("uvicorn is required: pip install starlette uvicorn",
              file=sys.stderr)
        return 1
    if config["host"] not in ("127.0.0.1", "localhost", "::1"):
        print("[Mobile+] WARNING: binding beyond localhost "
              "exposes the app (no authentication) to the "
              "network.", file=sys.stderr)
    print(f"[Mobile+] standalone: http://{config['host']}:"
          f"{config['port']}/mobileplus/ "
          f"(sdapi: {config['sdapi']}, "
          f"data: {config['data_dir']})")
    uvicorn.run(create_app(config), host=config["host"],
                port=config["port"], log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
