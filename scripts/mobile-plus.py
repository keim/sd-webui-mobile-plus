from modules import script_callbacks, shared, api
from modules.api import models
import gradio as gr
import os
import glob
import re
import json
from urllib.parse import quote
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from PIL import Image


PWA_SERVICE_WORKER_PATH = "/mobile-plus-sw.js"
PWA_ICON_PATH_TEMPLATE = "/mobile-plus-icon-{size}.png"
FAVICON_ICO_PATH = "/mobile-plus-favicon.ico"
FAVICON_16_PATH = "/mobile-plus-favicon-16x16.png"
FAVICON_32_PATH = "/mobile-plus-favicon-32x32.png"
WORKBENCH_PATH = "/mobileplus"


def _extension_root():
    return os.path.dirname(os.path.dirname(__file__))


def _service_worker_file_path():
    return os.path.join(_extension_root(), "mobile-plus-sw.js")


def _workbench_dir():
    return os.path.join(_extension_root(), "workbench")


def _pwa_asset_version():
    candidates = [
        os.path.join(_extension_root(), "responsive.css"),
        os.path.join(_extension_root(), "style.css"),
        os.path.join(_extension_root(), "javascript", "responsive_design.js"),
        os.path.join(os.path.dirname(__file__), "panel.html"),
        _service_worker_file_path(),
        os.path.join(_extension_root(), "icons", "favicon.ico"),
        os.path.join(_extension_root(), "icons", "icon-16.png"),
        os.path.join(_extension_root(), "icons", "icon-32.png"),
        os.path.join(_extension_root(), "icons", "icon-192.png"),
        os.path.join(_extension_root(), "icons", "icon-512.png"),
    ]
    mtimes = [str(int(os.path.getmtime(path))) for path in candidates if os.path.exists(path)]
    return "-".join(mtimes) or "1"


def _icon_file_path(filename: str):
    return os.path.join(_extension_root(), "icons", filename)


def _binary_file_response(path: str, media_type: str):
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"Missing asset: {os.path.basename(path)}")
    with open(path, "rb") as f:
        return Response(content=f.read(), media_type=media_type)


def _pwa_icon_response(size: int):
    return _binary_file_response(_icon_file_path(f"icon-{size}.png"), "image/png")


def _favicon_response(filename: str, media_type: str):
    return _binary_file_response(_icon_file_path(filename), media_type)


def _service_worker_response():
    return _binary_file_response(_service_worker_file_path(), "application/javascript")


def on_ui_settings():
    section = ("mobile_plus", "Mobile+")
    shared.opts.add_option(
        "mobile_plus_replace_favicon",
        shared.OptionInfo(True, "Setup a1111 favicon", section=section))
    shared.opts.add_option(
        "mobile_plus_client_width_threshold",
        shared.OptionInfo(768, "Client width threshold (px)", section=section))
script_callbacks.on_ui_settings(on_ui_settings)


def on_ui_tabs():
    # Load HTML panel from external file
    panel_html_path = os.path.join(os.path.dirname(__file__), "panel.html")
    with open(panel_html_path, "r", encoding="utf-8") as f:
        panel_html = f.read()
    
    # Cache busting: Add version parameter to asset references
    version = _pwa_asset_version()
    panel_html = re.sub(
        r'((?:href|src)="(?!(?:https?:|data:)[^"]*\.(?:png|jpg|jpeg))([^"]+(\.(css|js|webmanifest)))")(?!\?v=)',
        rf'\1?v={version}"',
        panel_html
    )

    with gr.Blocks() as interface:
        gr.Markdown("## Mobile Plus")
        gr.Markdown("[Open the Mobile+ Workbench](mobileplus/)")
        gr.HTML(panel_html)

        gr.Textbox(
            value=lambda: "true" if shared.opts.mobile_plus_replace_favicon else "false",
            visible=False,
            elem_id="sspp_replace_favicon"
        )
        gr.Textbox(
            value=lambda: str(int(shared.opts.mobile_plus_client_width_threshold)),
            visible=False,
            elem_id="sspp_client_width_threshold"
        )

        # Gradio 4+ renamed the `_js` argument to `js` (old A1111 uses Gradio 3).
        if int(gr.__version__.split(".")[0]) >= 4:
            interface.load(
                fn=None,
                inputs=None,
                outputs=None,
                js="insertPanel"
            )
        else:
            interface.load(
                fn=None,
                inputs=None,
                outputs=None,
                _js="insertPanel"
            )
    
    return [(interface, "Mobile+", "mobile_plus")]
script_callbacks.on_ui_tabs(on_ui_tabs)




def fetch_remote_image(url: str, timeout: int = 10, max_bytes: int = 20 * 1024 * 1024):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http/https URLs are allowed")

    req = Request(url, headers={"User-Agent": "sd-webui-mobile-plus"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "application/octet-stream")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise HTTPException(status_code=413, detail="Image too large")
            if not content_type.startswith("image/"):
                raise HTTPException(status_code=400, detail="Target URL is not an image")
            return data, content_type
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch image: {e}")


# API routes
def on_app_started(demo, app: FastAPI):
    @app.get(FAVICON_ICO_PATH)
    async def favicon_ico():
        return _favicon_response("favicon.ico", "image/x-icon")

    @app.get(FAVICON_16_PATH)
    async def favicon_16():
        return _favicon_response("icon-16.png", "image/png")

    @app.get(FAVICON_32_PATH)
    async def favicon_32():
        return _favicon_response("icon-32.png", "image/png")

    @app.get(PWA_SERVICE_WORKER_PATH)
    async def pwa_service_worker():
        response = _service_worker_response()
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["X-Asset-Version"] = _pwa_asset_version()
        return response

    @app.get(PWA_ICON_PATH_TEMPLATE.format(size=192))
    async def pwa_icon_192():
        return _pwa_icon_response(192)

    @app.get(PWA_ICON_PATH_TEMPLATE.format(size=512))
    async def pwa_icon_512():
        return _pwa_icon_response(512)

    @app.get("/api/mobile-plus/proxy-image")
    async def proxy_image(url: str = Query(..., min_length=8, max_length=2048)):
        data, content_type = fetch_remote_image(url)
        return Response(content=data, media_type=content_type)

    # Workbench actions backend: registered BEFORE the static mount
    # below so POST /mobileplus/api/<action> and GET /mobileplus/files/*
    # win over the /mobileplus mount. A backend failure must never
    # break WebUI startup.
    try:
        import importlib.util

        _backend_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "workbench_backend.py",
        )
        _spec = importlib.util.spec_from_file_location(
            "mobile_plus_workbench_backend", _backend_path)
        _backend = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_backend)
        _backend.register_workbench(app, _extension_root())
    except Exception as e:  # noqa: BLE001 - never break WebUI startup
        print(f"[Mobile+] Workbench backend failed to start: {e}")

    # SD Workbench UI, served from the extension's workbench/
    # folder; the UI calls the actions endpoint registered above
    # (/mobileplus/api/<action>).
    @app.get(WORKBENCH_PATH)
    async def workbench_redirect():
        return RedirectResponse(url="mobileplus/")

    workbench_dir = _workbench_dir()
    if os.path.isdir(workbench_dir):
        app.mount(
            WORKBENCH_PATH,
            StaticFiles(directory=workbench_dir, html=True),
            name="mobileplus-workbench",
        )
    else:
        print(f"[Mobile+] Workbench UI folder not found, skipping: {workbench_dir}")
script_callbacks.on_app_started(on_app_started)


print("[Mobile+] Mobile+ extension loaded.")
