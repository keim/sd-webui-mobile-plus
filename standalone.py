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

Server control (keim 2027-01-02): this script supervises
itself. The first process spawns the server as a child and
reads its exit code: 0 = complete stop (supervisor exits
too; restart from Termux), 42 = restart, 43 = update
(`git pull --ff-only` after the child is down, then restart
— on the old version if the pull fails; no auto-rollback,
manual recovery is `git reset --hard <pre-pull commit>`).
The UI buttons next to リロード (standalone only) drive
this through the backend controlServer action. The update /
restart outcome is written to <data_dir>/server-status.json
and toasted by the client after reload.

Configuration, in increasing precedence: defaults, a JSON
file (mobile-plus.json next to this script, or
$MOBILE_PLUS_CONFIG), environment variables, CLI flags.
JSON keys mirror the CLI: host, port, sdapi, data_dir,
model_dirs {checkpoint, lora}, features {ai,
modelManagement, civitai}.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time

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
    parser.add_argument(
        "--no-supervise", action="store_true",
        help="run the server directly (no stop/restart/update "
             "buttons)")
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
    config["supervise"] = not args.no_supervise
    return config


def create_app(config, server_control=None):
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
        "server_control": server_control,
        "server_status_path": os.path.join(
            config["data_dir"], "server-status.json"),
    })
    app.router.routes.append(Mount(
        "/mobileplus",
        app=StaticFiles(directory=os.path.join(ROOT, "workbench"),
                        html=True),
        name="mobileplus-workbench"))
    return app


EXIT_STOP = 0
EXIT_RESTART = 42
EXIT_UPDATE = 43
_SUPERVISED_ENV = "MOBILE_PLUS_SUPERVISED"


def _status_path(config):
    return os.path.join(config["data_dir"], "server-status.json")


def _write_status(config, ok, message):
    try:
        os.makedirs(config["data_dir"], exist_ok=True)
        with open(_status_path(config), "w", encoding="utf-8") as f:
            json.dump({"id": str(time.time_ns()), "ok": ok,
                       "message": message}, f, ensure_ascii=False)
    except OSError as e:
        print(f"[Mobile+] status write failed: {e}",
              file=sys.stderr)


def _git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True,
        text=True, timeout=300)


def _head_short():
    try:
        result = _git("rev-parse", "--short", "HEAD")
        return result.stdout.strip() or "?"
    except Exception:  # noqa: BLE001 - display only
        return "?"


def _requirements_digest():
    path = os.path.join(ROOT, "requirements-standalone.txt")
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _run_update(config):
    """git pull --ff-only with the child down, so a new
    frontend never mixes with an old backend. Any failure
    restarts on the old version (no auto-rollback: the
    pre-pull commit is in the status message / log for
    manual `git reset --hard`)."""
    before = _head_short()
    try:
        dirty = _git("status", "--porcelain").stdout.strip()
    except Exception as e:  # noqa: BLE001 - surfaced in status
        _write_status(config, False,
                      f"更新できませんでした（git確認失敗: {e}）。"
                      f"旧版 {before} で再起動しました。")
        return
    if dirty:
        _write_status(config, False,
                      "作業ツリーに未コミットの変更があるため"
                      f"更新を中止しました。旧版 {before} で"
                      "再起動しました。")
        print("[Mobile+] update aborted: dirty tree",
              file=sys.stderr)
        return
    req_before = _requirements_digest()
    try:
        pull = _git("pull", "--ff-only")
    except Exception as e:  # noqa: BLE001 - surfaced in status
        _write_status(config, False,
                      f"更新に失敗しました（{e}）。旧版 {before} "
                      "で再起動しました。")
        return
    after = _head_short()
    if pull.returncode != 0:
        detail = (pull.stderr or pull.stdout).strip().splitlines()
        _write_status(config, False,
                      "更新に失敗しました"
                      + (f"（{detail[-1]}）" if detail else "")
                      + f"。旧版 {before} で再起動しました。")
        print(f"[Mobile+] git pull failed:\n{pull.stderr}",
              file=sys.stderr)
        return
    if _requirements_digest() != req_before:
        print("[Mobile+] requirements changed; pip install")
        pip = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r",
             os.path.join(ROOT, "requirements-standalone.txt")],
            timeout=900)
        if pip.returncode != 0:
            _write_status(config, False,
                          f"更新は {before} → {after} まで進み"
                          "ましたが、依存のインストールに失敗"
                          "しました。")
            return
    if before == after:
        _write_status(config, True,
                      f"既に最新です（{after}）。再起動しました。")
    else:
        _write_status(config, True,
                      f"更新しました（{before} → {after}）。")


def _supervise(argv, config):
    env = dict(os.environ)
    env[_SUPERVISED_ENV] = "1"
    while True:
        child = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__),
             *(argv or [])], env=env)
        try:
            code = child.wait()
        except KeyboardInterrupt:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
            return 130
        if code == EXIT_STOP:
            print("[Mobile+] stopped.")
            return 0
        if code == EXIT_RESTART:
            _write_status(config, True, "再起動しました。")
            print("[Mobile+] restarting...")
            continue
        if code == EXIT_UPDATE:
            print("[Mobile+] updating...")
            _run_update(config)
            continue
        # Crash / unexpected exit: do not loop-restart; the
        # operator recovers manually in Termux.
        print(f"[Mobile+] server exited with code {code}; "
              "not restarting.", file=sys.stderr)
        return code


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    config = load_config(argv)
    if config["supervise"] and not os.environ.get(_SUPERVISED_ENV):
        return _supervise(argv, config)
    try:
        import uvicorn
    except ImportError:
        print("uvicorn is required: pip install starlette uvicorn",
              file=sys.stderr)
        return 1
    if config["host"] not in ("127.0.0.1", "localhost", "::1"):
        print("[Mobile+] WARNING: binding beyond localhost "
              "exposes the app (no authentication) to the "
              "network. Server control stays loopback-only.",
              file=sys.stderr)
    print(f"[Mobile+] standalone: http://{config['host']}:"
          f"{config['port']}/mobileplus/ "
          f"(sdapi: {config['sdapi']}, "
          f"data: {config['data_dir']})")
    supervised = bool(os.environ.get(_SUPERVISED_ENV))
    exit_code = {"value": EXIT_STOP}
    server_holder = {}

    def server_control(command):
        exit_code["value"] = {
            "stop": EXIT_STOP,
            "restart": EXIT_RESTART,
            "update": EXIT_UPDATE,
        }[command]
        server = server_holder.get("server")
        if server is not None:
            server.should_exit = True

    app = create_app(
        config,
        server_control=server_control if supervised else None)
    server = uvicorn.Server(uvicorn.Config(
        app, host=config["host"], port=config["port"],
        log_level="info"))
    server_holder["server"] = server
    server.run()
    return exit_code["value"]


if __name__ == "__main__":
    raise SystemExit(main())
