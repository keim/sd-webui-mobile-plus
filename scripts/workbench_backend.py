"""Workbench actions backend for the Mobile+ extension.

Implements the workbench action contract (50 client-facing
actions) directly inside Forge's FastAPI app:

  POST /mobileplus/api/<action>   the action's args as the JSON body
  GET  /mobileplus/files/<key>    stored image files (jobs/uploads/manga/pages)

State lives in the extension's own workbench-data/ directory: a
SQLite database (jobs, upload library, archive pages, editor source,
workspace state, word dictionary, text snippets, save counter,
generation stats) plus image files under workbench-data/files/.
Generation runs against Forge's own SD API on loopback
(127.0.0.1:7860) from a worker thread per job: the client composes
the full sdapi payload and the worker POSTs it verbatim; the
backend only syncs Forge's additional-modules state to the
payload's declared modules first (see _sync_additional_modules)
and records the outcome.

Loaded by scripts/mobile-plus.py via importlib; registering must
never break WebUI startup, so the caller wraps it in try/except.
"""

import base64
import contextvars
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import zlib
from datetime import datetime, timezone

SDAPI_BASE = "http://127.0.0.1:7860"
# Runtime configuration (keim 2027-01-02): the SAME backend
# code serves two entry points — the Forge extension
# (scripts/mobile-plus.py, defaults below) and the standalone
# Starlette app (standalone.py at the extension root, for
# Termux-local use without Forge). Only this config differs:
# where the SD API lives (loopback in the extension, a remote
# illu URL standalone), where state is stored, where model
# files live, and which feature groups are enabled. The
# standalone defaults disable the groups that need Forge's
# local filesystem / GPU stack (AI aux worker, model-file
# management, Civitai import); generation still works
# against a reachable remote sdapi.
_CONFIG = {
    "mode": "extension",
    "sdapi_base": SDAPI_BASE,
    "data_dir": None,  # None = <extension_root>/workbench-data
    "model_dirs": None,  # None = forge-relative models/...
    "features": {"ai": True, "modelManagement": True,
                 "civitai": True},
    # Standalone server control (keim 2027-01-02): the
    # standalone entry point registers a callback that exits
    # the child server with a supervisor code (stop / restart
    # / update). The extension never registers one, so the
    # control action stays disabled there.
    "server_control": None,
    "server_status_path": None,
}


def _sdapi_base():
    return (_CONFIG.get("sdapi_base") or SDAPI_BASE).rstrip("/")


def _feature(name):
    return bool((_CONFIG.get("features") or {}).get(name, True))
# Relative to the workbench page (/mobileplus/), so a
# subpath deployment (e.g. /sdwebui/mobileplus/) keeps
# working (keim 2026-12-16).
FILES_PREFIX = "files/"
MAX_IMAGE_BYTES = 25 * 1024 * 1024
JOB_TIMEOUT_SECONDS = 300

PNG_SIG = b"\x89PNG\r\n\x1a\n"
JPEG_SIG = b"\xff\xd8\xff"

# rembg (auto-select) keeps its model files with the other
# background-removal models in <forge>/models/u2net. Point
# U2NET_HOME there before rembg is ever imported — the import
# itself is lazy (inside _rembg_mask), so setting it at module
# load is early enough. This file lives at
# <forge>/extensions/<ext>/scripts/workbench_backend.py.
os.environ.setdefault("U2NET_HOME", os.path.realpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "..", "models", "u2net")))

_STATE = {"root": None, "data_dir": None, "db_path": None}
# Startup auto-delete counts (keim 2026-12-20): the retention
# sweeps record how many downloaded-history / trash items they
# removed; getWorkspaceState reports them once at client
# startup and ackAutoDeleted clears them after the popup.
_AUTO_DELETED = {"downloaded": 0, "trash": 0}
_DB_LOCK = threading.RLock()
_THREADS = {}
_THREADS_LOCK = threading.Lock()


def _now_iso():
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _db():
    conn = sqlite3.connect(_STATE["db_path"], timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db():
    os.makedirs(os.path.join(_STATE["data_dir"], "files"), exist_ok=True)
    os.makedirs(os.path.join(_STATE["data_dir"], "masks"), exist_ok=True)
    conn = _db()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              kind TEXT NOT NULL DEFAULT 'generate',
              status TEXT NOT NULL DEFAULT 'running',
              phase TEXT,
              phase_updated_at TEXT,
              model TEXT, prompt TEXT,
              negative_prompt TEXT,
              width INTEGER, height INTEGER,
              seed_mode TEXT, seed_input INTEGER,
              steps INTEGER, cfg REAL, sampler TEXT, scheduler TEXT,
              mode TEXT, denoising_strength REAL, resize_mode INTEGER,
              result_seed INTEGER,
              image_key TEXT, display_key TEXT, host_path TEXT,
              used_params TEXT, lora_hashes TEXT,
              error TEXT,
              stats_recorded INTEGER NOT NULL DEFAULT 0,
              generating_since REAL,
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS upload_images (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              file_name TEXT, stored_name TEXT NOT NULL,
              mime_type TEXT NOT NULL, byte_size INTEGER NOT NULL,
              host_path TEXT NOT NULL, image_key TEXT NOT NULL,
              display_key TEXT,
              prompt TEXT,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS downloaded_files (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              file_name TEXT NOT NULL,
              source_key TEXT,
              image_key TEXT NOT NULL,
              byte_size INTEGER NOT NULL DEFAULT 0,
              width INTEGER, height INTEGER,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS editor_source (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              kind TEXT NOT NULL, job_id INTEGER, upload_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS source_image (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              kind TEXT NOT NULL, job_id INTEGER, upload_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS workspace_state (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              settings TEXT NOT NULL DEFAULT '',
              prompt TEXT NOT NULL DEFAULT '',
              downloaded_retention_days INTEGER NOT NULL DEFAULT 30,
              trash_retention_days INTEGER NOT NULL DEFAULT 30,
              prompt_history_cap INTEGER NOT NULL DEFAULT 200
            );
            CREATE TABLE IF NOT EXISTS word_dictionary (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              data TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS text_snippets (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              data TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS save_counter (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              value INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trashed_items (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              kind TEXT NOT NULL,
              file_name TEXT,
              prompt TEXT,
              payload TEXT NOT NULL,
              deleted_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS prompt_history (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              prompt TEXT NOT NULL,
              thumb_key TEXT,
              job_id INTEGER,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS generation_stats (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              job_id INTEGER, model TEXT,
              width INTEGER, height INTEGER, steps INTEGER,
              duration_ms INTEGER, created_at TEXT NOT NULL
            );
            """
        )
        conn.commit()
        # Column migrations for databases created before the
        # column existed (CREATE TABLE IF NOT EXISTS never adds
        # columns to an existing table).
        ws_cols = [r[1] for r in
                   conn.execute("PRAGMA table_info(workspace_state)")]
        if "civitai_api_key" not in ws_cols:
            conn.execute(
                "ALTER TABLE workspace_state ADD COLUMN"
                " civitai_api_key TEXT")
        for col in ("downloaded_retention_days", "trash_retention_days"):
            if col not in ws_cols:
                conn.execute(
                    f"ALTER TABLE workspace_state ADD COLUMN {col}"
                    " INTEGER NOT NULL DEFAULT 30")
        if "prompt_history_cap" not in ws_cols:
            conn.execute(
                "ALTER TABLE workspace_state ADD COLUMN"
                " prompt_history_cap INTEGER NOT NULL DEFAULT 200")
        if "color_palette" not in ws_cols:
            conn.execute(
                "ALTER TABLE workspace_state ADD COLUMN"
                " color_palette TEXT")
        # Settings guard (2027-01-02 template-reset incident):
        # an explicit initialized flag (fresh install is never
        # inferred from an empty settings value alone) plus a
        # one-generation backup of the previous settings.
        if "settings_backup" not in ws_cols:
            conn.execute(
                "ALTER TABLE workspace_state ADD COLUMN"
                " settings_backup TEXT")
        if "settings_backup_at" not in ws_cols:
            conn.execute(
                "ALTER TABLE workspace_state ADD COLUMN"
                " settings_backup_at TEXT")
        if "settings_initialized" not in ws_cols:
            conn.execute(
                "ALTER TABLE workspace_state ADD COLUMN"
                " settings_initialized INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "UPDATE workspace_state SET settings_initialized = 1"
                " WHERE settings <> ''")
        conn.commit()
        job_cols = [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]
        # Four prompt kinds (keim 2026-12-17): prompt = positive
        # actually sent, negative_prompt = composed negative
        # actually sent, generation_prompt = raw text-pane input,
        # extra_negative_prompt = raw extra negative.
        for col in ("generation_prompt", "extra_negative_prompt"):
            if col not in job_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
        conn.commit()
        if "resize_mode" not in job_cols:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN resize_mode INTEGER")
            conn.commit()
        # Lineage columns (2026-12-05): parent_ref / root_ref
        # hold image identities ("job:<id>" / "upload:<id>").
        # A txt2img job is its own root; an img2img / edited
        # job's parent is its source image and it inherits the
        # parent's root. Backfill once, when the columns are
        # first added: every existing job becomes its own root
        # (pre-existing img2img jobs stay roots — their source
        # was never recorded), then edited jobs recover their
        # parent from used_params (which has carried the source
        # since the edited-job flow exists), in id order so an
        # edited parent already has its final root.
        if "parent_ref" not in job_cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN parent_ref TEXT")
            conn.execute("ALTER TABLE jobs ADD COLUMN root_ref TEXT")
            conn.commit()
            conn.execute(
                "UPDATE jobs SET root_ref = 'job:' || id "
                "WHERE root_ref IS NULL")
            conn.commit()
            edited_rows = conn.execute(
                "SELECT id, used_params FROM jobs "
                "WHERE used_params IS NOT NULL ORDER BY id").fetchall()
            for erow in edited_rows:
                try:
                    up = json.loads(erow["used_params"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(up, dict) or not up.get("edited"):
                    continue
                parent_ref = None
                root_ref = None
                if up.get("sourceKind") == "job" and up.get("sourceJobId"):
                    parent_ref = f"job:{up['sourceJobId']}"
                    prow = conn.execute(
                        "SELECT root_ref FROM jobs WHERE id = ?",
                        (up["sourceJobId"],)).fetchone()
                    root_ref = (prow["root_ref"]
                                if prow and prow["root_ref"]
                                else parent_ref)
                elif (up.get("sourceKind") == "upload"
                        and up.get("sourceUploadId")):
                    parent_ref = f"upload:{up['sourceUploadId']}"
                    root_ref = parent_ref
                if parent_ref is None:
                    continue
                conn.execute(
                    "UPDATE jobs SET parent_ref = ?, root_ref = ? "
                    "WHERE id = ?",
                    (parent_ref, root_ref, erow["id"]))
            conn.commit()
        # Legacy columns (the style weights, job_key and
        # extra_negative, removed 2026-11-26): drop them from
        # databases created while they existed. A failed drop is
        # harmless — nothing reads them any more.
        for legacy_col in ("base_enabled", "photorealistic_weight",
                           "comiclo_weight", "job_key",
                           "extra_negative"):
            if legacy_col in job_cols:
                try:
                    conn.execute(
                        f"ALTER TABLE jobs DROP COLUMN {legacy_col}")
                    conn.commit()
                except Exception:  # noqa: BLE001 - see above
                    pass
        upload_cols = [r[1] for r in conn.execute(
            "PRAGMA table_info(upload_images)")]
        if "prompt" not in upload_cols:
            conn.execute(
                "ALTER TABLE upload_images ADD COLUMN prompt TEXT")
            conn.commit()
        if "width" not in upload_cols:
            conn.execute(
                "ALTER TABLE upload_images ADD COLUMN width INTEGER")
            conn.execute(
                "ALTER TABLE upload_images ADD COLUMN height INTEGER")
            conn.commit()
        # Generation-metadata columns, filled from a PNG's
        # embedded infotext at upload time when present.
        for col, decl in (
            ("negative_prompt", "TEXT"), ("result_seed", "INTEGER"),
            ("steps", "INTEGER"), ("cfg", "REAL"),
            ("sampler", "TEXT"), ("scheduler", "TEXT"),
            ("model", "TEXT"), ("mode", "TEXT"),
            ("denoising_strength", "REAL"), ("lora_hashes", "TEXT"),
            ("infotext", "TEXT"),
        ):
            if col not in upload_cols:
                conn.execute(
                    f"ALTER TABLE upload_images ADD COLUMN {col} {decl}")
        conn.commit()
        # Downloaded copies carry their pixel dimensions for
        # the list row (2026-12-13); older rows stay null.
        downloaded_cols = [r[1] for r in conn.execute(
            "PRAGMA table_info(downloaded_files)")]
        if "width" not in downloaded_cols:
            conn.execute(
                "ALTER TABLE downloaded_files ADD COLUMN width INTEGER")
            conn.execute(
                "ALTER TABLE downloaded_files ADD COLUMN height INTEGER")
            conn.commit()
    finally:
        conn.close()


def _trash_dir():
    # Beside the data dir: <extension>/trashbox in extension
    # mode (data_dir is <extension>/workbench-data), and beside
    # the standalone data dir in standalone mode — never inside
    # the git checkout there.
    return os.path.join(os.path.dirname(_STATE["data_dir"]),
                        "trashbox")


def _file_path(key):
    if key and key.startswith("trashbox/"):
        base = os.path.realpath(_trash_dir())
        path = os.path.realpath(os.path.join(base, key[len("trashbox/"):]))
        if path != base and not path.startswith(base + os.sep):
            return None
        return path
    base = os.path.realpath(os.path.join(_STATE["data_dir"], "files"))
    path = os.path.realpath(os.path.join(base, key))
    if path != base and not path.startswith(base + os.sep):
        return None
    return path


def _file_url(key):
    return (FILES_PREFIX + key) if key else None


def _write_file(key, data):
    path = _file_path(key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _read_file(key):
    path = _file_path(key)
    if not path or not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def _delete_file(key):
    if not key:
        return
    path = _file_path(key)
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _make_display_jpeg(image_bytes, max_px=1280, quality=82):
    """Display JPEG (max 1280px, quality 82) from PNG/JPEG bytes."""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes))
        img = img.convert("RGB")
        img.thumbnail((max_px, max_px))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality)
        return out.getvalue()
    except Exception:  # noqa: BLE001 - display copy is best-effort
        return None


def _thumb_key_for(image_key):
    """Thumbnail file key for an image key (stem + .thumb.jpg)."""
    return image_key.rsplit(".", 1)[0] + ".thumb.jpg"


def _write_thumb(image_key, image_bytes):
    """Write the 128px thumbnail next to an image file (best-effort)."""
    thumb = _make_display_jpeg(image_bytes, max_px=128, quality=80)
    if thumb:
        _write_file(_thumb_key_for(image_key), thumb)


def _thumb_url(image_key):
    """Thumbnail URL when the thumbnail file exists, else None
    (older images predate thumbnails; clients fall back to the
    display image)."""
    if not image_key:
        return None
    key = _thumb_key_for(image_key)
    path = _file_path(key)
    if path and os.path.isfile(path):
        return _file_url(key)
    return None


# --- Word dictionary learning (port of learnPromptWords) ------------

def _split_prompt_words(prompt):
    parts = re.split(r"[\s,()]+|:\s*[\d.]+\s*\)", prompt)
    return [w.strip().lower() for w in parts if w.strip() != ""]


def _learn_prompt_words(dictionary, prompt):
    for word in list(dictionary.keys()):
        contexts = dictionary[word]
        for ctx in list(contexts.keys()):
            decayed = contexts[ctx] * 0.95
            if decayed < 0.01:
                del contexts[ctx]
            else:
                contexts[ctx] = decayed
    dictionary.setdefault("__first__", {})
    words = _split_prompt_words(prompt)

    def add(a, b, points):
        dictionary.setdefault(a, {})[b] = dictionary[a].get(b, 0) + points

    for i, a in enumerate(words):
        dictionary.setdefault(a, {})
        for d in range(1, 6):
            if i + d >= len(words):
                break
            b = words[i + d]
            dictionary.setdefault(b, {})
            add(a, b, 6 - d)
            add(b, a, 6 - d)
    for i in range(min(5, len(words))):
        first = dictionary["__first__"]
        first[words[i]] = first.get(words[i], 0) + (5 - i)


def _learn_from_prompt(prompt):
    with _DB_LOCK:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT data FROM word_dictionary WHERE id = 1").fetchone()
            try:
                dictionary = json.loads(row["data"]) if row else {}
            except ValueError:
                dictionary = {}
            _learn_prompt_words(dictionary, prompt)
            data = json.dumps(dictionary, ensure_ascii=False)
            conn.execute(
                "INSERT INTO word_dictionary (id, data) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (data,),
            )
            conn.commit()
        finally:
            conn.close()


# --- Job helpers ------------------------------------------------------

def _get_job(job_id):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _update_job(job_id, **fields):
    if not fields:
        return
    fields["updated_at"] = _now_iso()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                f"UPDATE jobs SET {cols} WHERE id = ?",
                (*fields.values(), job_id),
            )
            conn.commit()
        finally:
            conn.close()


def _set_phase(job_id, phase):
    fields = {"phase": phase, "phase_updated_at": _now_iso()}
    if phase == "generating":
        fields["generating_since"] = time.time()
    _update_job(job_id, **fields)


def _job_flags(row):
    # Markers that only exist inside used_params: edited jobs
    # (edited in the process pane) carry "edited": true, and
    # an inpaint run's payload copy carries a "mask" entry.
    try:
        up = json.loads(row["used_params"]) if row["used_params"] else {}
    except Exception:
        up = {}
    if not isinstance(up, dict):
        up = {}
    return bool(up.get("edited")), "mask" in up


def _job_view(row):
    edited, has_mask = _job_flags(row)
    completed = row["status"] == "completed"
    host_path = row["host_path"]
    can_send = bool(
        completed and host_path and os.path.isfile(host_path))
    byte_size = None
    if completed and row["image_key"]:
        img_path = _file_path(row["image_key"])
        if img_path and os.path.isfile(img_path):
            byte_size = os.path.getsize(img_path)
    return {
        "id": row["id"],
        "kind": row["kind"],
        "status": row["status"],
        "phase": row["phase"],
        "phaseUpdatedAt": row["phase_updated_at"],
        "model": row["model"],
        "prompt": row["prompt"],
        "negativePrompt": row["negative_prompt"],
        "generationPrompt": row["generation_prompt"]
        if "generation_prompt" in row.keys() else None,
        "extraNegativePrompt": row["extra_negative_prompt"]
        if "extra_negative_prompt" in row.keys() else None,
        "width": row["width"],
        "height": row["height"],
        "seedMode": row["seed_mode"],
        "seedInput": row["seed_input"],
        "steps": row["steps"],
        "cfg": row["cfg"],
        "sampler": row["sampler"],
        "scheduler": row["scheduler"],
        "mode": row["mode"],
        "edited": edited,
        "hasMask": has_mask,
        "denoisingStrength": row["denoising_strength"],
        "resizeMode": row["resize_mode"],
        "canSendToEditor": can_send,
        "resultSeed": row["result_seed"],
        "byteSize": byte_size,
        "imageUrl": _file_url(row["image_key"]) if completed else None,
        "displayUrl": _file_url(row["display_key"]) if completed else None,
        "thumbUrl": _thumb_url(row["image_key"]) if completed else None,
        "loraHashes": row["lora_hashes"],
        "parentRef": row["parent_ref"],
        "rootRef": row["root_ref"],
        "error": row["error"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _sweep_timeouts():
    """Fail stale running jobs whose worker thread is gone (e.g. the
    WebUI restarted mid-generation). A 5-minute sweep +
    reconciliation, simplified: our worker threads always
    write a terminal state themselves, so a live thread is proof of
    life and a dead one means the run is gone."""
    cutoff = time.time() - JOB_TIMEOUT_SECONDS
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT id, created_at FROM jobs WHERE status IN ('queued', 'running')"
        ).fetchall()
    finally:
        conn.close()
    for row in rows:
        with _THREADS_LOCK:
            alive = row["id"] in _THREADS
        if alive:
            continue
        try:
            created = datetime.strptime(
                row["created_at"], "%Y-%m-%dT%H:%M:%S.%fZ"
            ).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if created < cutoff:
            _update_job(
                row["id"],
                status="failed",
                error="生成がタイムアウトしました"
                "（実行が中断された可能性があります）。",
            )


# --- Generation worker ------------------------------------------------

def _sdapi_post(path, payload, timeout=960):
    req = urllib.request.Request(
        _sdapi_base() + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sdapi_get(path, timeout=30):
    req = urllib.request.Request(_sdapi_base() + path)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sync_additional_modules(payload):
    """Match Forge's global additional-modules state to the payload
    before a generation.

    Forge loads VAE / text-encoder modules from the global
    `forge_additional_modules` option, and the txt2img/img2img
    request field of the same name is inert: it neither loads the
    modules a model needs (Anima then fails with "You do not have
    VAE state dict!") nor clears ones a previous model left behind
    (every later model decodes through the wrong VAE and comes
    out black). Verified 2026-11-25. So the state is
    synchronized here from the payload's declared modules,
    resolved to absolute paths through /sdapi/v1/sd-modules.
    A payload without modules means the state must be empty.
    """
    wanted = payload.get("additional_modules") or []
    desired = []
    if wanted:
        catalog = {}
        for entry in _sdapi_get("/sdapi/v1/sd-modules"):
            filename = entry.get("filename")
            name = entry.get("model_name")
            if filename:
                catalog[filename] = filename
                if name:
                    catalog[name] = filename
        for item in wanted:
            if not isinstance(item, str):
                continue
            path = catalog.get(item) or catalog.get(
                item + ".safetensors")
            if path is None:
                raise RuntimeError(
                    f"additional module not found: {item}")
            if path not in desired:
                desired.append(path)
    options = _sdapi_get("/sdapi/v1/options")
    current = options.get("forge_additional_modules") or []
    if sorted(current) != sorted(desired):
        _sdapi_post("/sdapi/v1/options",
                    {"forge_additional_modules": desired})


def _fetch_sd_progress():
    try:
        req = urllib.request.Request(
            _sdapi_base() + "/sdapi/v1/progress?skip_current_image=true")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        state = data.get("state") or {}
        step = state.get("sampling_step")
        steps = state.get("sampling_steps")
        fraction = data.get("progress")
        job_count = state.get("job_count") or 0
        if not (job_count > 0 or (fraction or 0) > 0 or (step or 0) > 0):
            return None
        return {
            "step": step or 0,
            "steps": steps if isinstance(steps, int) and steps > 0 else None,
            "fraction": fraction,
        }
    except Exception as e:  # noqa: BLE001 - progress is display-only, soft-fail
        print(f"[Mobile+] progress fetch failed: "
              f"{type(e).__name__}: {e}", flush=True)
        return None


# --- Capabilities + sdapi list proxy (keim 2027-01-02) ------
# The client used to read the sdapi lists directly from the
# WebUI origin (../sdapi/v1/...). That only works inside the
# extension; the standalone app has no ../sdapi, and its sdapi
# may be a remote illu. The lists therefore go through the
# backend now, in both modes (one code path, no drift).
# Capabilities ride on getWorkspaceState so the client can
# grey out what this deployment cannot do (generation when
# the sdapi is unreachable, AI / model management / Civitai
# when the feature group is disabled) instead of failing on
# tap. Reachability is probed with a short timeout and
# cached briefly; a refused loopback connection fails fast,
# a dead remote tunnel costs at most the timeout once per
# cache window.
_SDAPI_REACHABLE = {"at": 0.0, "ok": None}
_SDAPI_REACHABLE_TTL = 10.0


def _sdapi_reachable():
    now = time.time()
    if (_SDAPI_REACHABLE["ok"] is not None
            and now - _SDAPI_REACHABLE["at"] < _SDAPI_REACHABLE_TTL):
        return _SDAPI_REACHABLE["ok"]
    ok = False
    try:
        req = urllib.request.Request(
            _sdapi_base()
            + "/sdapi/v1/progress?skip_current_image=true")
        with urllib.request.urlopen(req, timeout=2) as resp:
            ok = 200 <= resp.status < 300
    except Exception:  # noqa: BLE001 - unreachable is a state
        ok = False
    _SDAPI_REACHABLE["at"] = now
    _SDAPI_REACHABLE["ok"] = ok
    return ok


def _server_status():
    """Last supervisor result (update / restart outcome),
    written by standalone.py's supervisor to a status file in
    the data dir; the client toasts it once after reload."""
    path = _CONFIG.get("server_status_path")
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            status = json.load(f)
    except Exception:  # noqa: BLE001 - absent/corrupt = none
        return None
    if not isinstance(status, dict) or not status.get("id"):
        return None
    return {"id": str(status["id"]),
            "ok": bool(status.get("ok")),
            "message": str(status.get("message") or "")}


def _server_control_enabled():
    return (_CONFIG.get("mode") == "standalone"
            and callable(_CONFIG.get("server_control")))


def _capabilities():
    return {
        "mode": _CONFIG.get("mode") or "extension",
        "sdapiReachable": _sdapi_reachable(),
        "ai": _feature("ai"),
        "modelManagement": _feature("modelManagement"),
        "civitai": _feature("civitai"),
        "serverControl": _server_control_enabled(),
        "serverStatus": _server_status(),
    }


# Request metadata for the server-control guard (loopback +
# custom header + Origin). Set by workbench_api per request;
# handlers otherwise only see args.
_REQUEST_META = contextvars.ContextVar(
    "mobile_plus_request_meta", default=None)


def _running_job_count():
    with _THREADS_LOCK:
        return sum(1 for t in _THREADS.values() if t.is_alive())


def _act_control_server(args):
    """Stop / restart / update the standalone server (keim
    2027-01-02). Complete stop, no auto-rollback; running
    generation jobs warn first and proceed only on explicit
    confirmation. The actual exit is delegated to the
    standalone supervisor via the registered callback, fired
    on a timer so this response reaches the client first."""
    if not _server_control_enabled():
        return {"ok": False,
                "error": "サーバー制御は standalone でのみ有効です。"}
    meta = _REQUEST_META.get() or {}
    headers = meta.get("headers") or {}
    # CSRF guard: a cross-site simple POST cannot set a custom
    # header (preflight would fail), and loopback-only keeps
    # LAN exposure from becoming remote code execution.
    if headers.get("x-mobile-plus-control") != "1":
        return {"ok": False, "error": "不正なリクエストです。"}
    if meta.get("client") not in ("127.0.0.1", "::1", "localhost"):
        return {"ok": False,
                "error": "サーバー制御は localhost からのみ有効です。"}
    origin = headers.get("origin") or ""
    if origin:
        from urllib.parse import urlparse
        if urlparse(origin).netloc != (headers.get("host") or ""):
            return {"ok": False, "error": "不正なリクエストです。"}
    command = args.get("command") or ""
    if command not in ("stop", "restart", "update"):
        return {"ok": False,
                "error": f"unknown server command: {command}"}
    running = _running_job_count()
    if running > 0 and not args.get("confirmed"):
        return {"ok": False, "needsConfirm": True,
                "runningJobs": running, "error": None}
    callback = _CONFIG["server_control"]
    threading.Timer(0.3, callback, args=(command,)).start()
    return {"ok": True, "needsConfirm": False,
            "runningJobs": running, "error": None}


_SD_LIST_PATHS = {
    "models": "/sdapi/v1/sd-models",
    "loras": "/sdapi/v1/loras",
    "samplers": "/sdapi/v1/samplers",
    "schedulers": "/sdapi/v1/schedulers",
}


def _act_get_sd_list(args):
    kind = args.get("kind") or ""
    path = _SD_LIST_PATHS.get(kind)
    if not path:
        return {"ok": False, "error": f"unknown sd list: {kind}",
                "entries": []}
    try:
        entries = _sdapi_get(path, timeout=15)
    except Exception as e:  # noqa: BLE001 - surfaced to client
        return {"ok": False, "error": f"sdapi unreachable: {e}",
                "entries": []}
    return {"ok": True, "entries": entries if isinstance(
        entries, list) else []}


def _act_refresh_sd_lists(args):
    # Rescan checkpoint / LoRA folders on the sdapi side after
    # a model-tab download or deletion. Best-effort per list.
    results = {}
    for name, path in (("checkpoints",
                        "/sdapi/v1/refresh-checkpoints"),
                       ("loras", "/sdapi/v1/refresh-loras")):
        try:
            _sdapi_post(path, {}, timeout=60)
            results[name] = True
        except Exception:  # noqa: BLE001 - best-effort
            results[name] = False
    return {"ok": all(results.values()), "results": results}


def _blob_ref(b64):
    """A stored reference for one base64 blob in used_params: the
    payload is never persisted with image bytes inlined."""
    try:
        raw = base64.b64decode(b64)
        return {"bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest()}
    except Exception:  # noqa: BLE001 - a ref is bookkeeping only
        return {"bytes": 0, "sha256": None}


def _elide_payload(payload):
    """The used_params copy of the client's payload, with the
    bulky base64 image fields replaced by byte/hash references."""
    used = dict(payload)
    inits = used.get("init_images")
    if isinstance(inits, list):
        used["init_images"] = [
            _blob_ref(x) if isinstance(x, str) else x for x in inits]
    if isinstance(used.get("mask"), str):
        used["mask"] = _blob_ref(used["mask"])
    return used


def _run_generation(job_id, payload):
    try:
        job = _get_job(job_id)
        if job is None:
            return
        _set_phase(job_id, "connecting")
        # Payload passthrough: the payload arrived complete from
        # the client and goes to the API exactly as received. The
        # endpoint is the only choice made here, from the job's
        # recorded mode.
        endpoint = ("/sdapi/v1/img2img" if job["mode"] == "img2img"
                    else "/sdapi/v1/txt2img")
        used_params = _elide_payload(payload)

        _sync_additional_modules(payload)
        _set_phase(job_id, "generating")
        started = time.time()
        result = _sdapi_post(endpoint, payload)
        _set_phase(job_id, "saving")

        images = result.get("images") or []
        if not images:
            raise RuntimeError("SD API returned no images")
        raw = images[0]
        raw = raw.split(",", 1)[1] if "," in raw[:40] else raw
        png_bytes = base64.b64decode(raw)
        if not png_bytes.startswith(PNG_SIG):
            raise RuntimeError("generated image failed the PNG check")

        image_key = f"jobs/{job_id}.png"
        host_path = _write_file(image_key, png_bytes)
        display_key = None
        display = _make_display_jpeg(png_bytes)
        if display:
            display_key = f"jobs/{job_id}.display.jpg"
            _write_file(display_key, display)
        _write_thumb(image_key, png_bytes)
        try:
            _attach_prompt_history_thumb(job_id, png_bytes)
        except Exception:  # noqa: BLE001 - history is best-effort
            pass

        result_seed = None
        lora_hashes = None
        try:
            info = json.loads(result.get("info") or "{}")
            # Forge Neo's info carries all_seeds / seed (not "seeds").
            all_seeds = info.get("all_seeds") or []
            if all_seeds:
                result_seed = int(all_seeds[0])
            elif info.get("seed") is not None:
                result_seed = int(info["seed"])
            infotexts = info.get("infotexts") or []
            if infotexts:
                m = re.search(r'Lora hashes: ((?:"[^"]+"\s*,?\s*)+)',
                              infotexts[0])
                if m:
                    lora_hashes = m.group(1).strip().rstrip(",")
        except Exception:  # noqa: BLE001 - info parsing is best-effort
            pass

        duration_ms = int((time.time() - started) * 1000)
        with _DB_LOCK:
            conn = _db()
            try:
                conn.execute(
                    "INSERT INTO generation_stats "
                    "(job_id, model, width, height, steps, duration_ms, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (job_id, job["model"], job["width"], job["height"],
                     job["steps"],
                     duration_ms, _now_iso()),
                )
                conn.commit()
            finally:
                conn.close()

        _update_job(
            job_id,
            status="completed",
            phase=None,
            result_seed=result_seed,
            image_key=image_key,
            display_key=display_key,
            host_path=host_path,
            used_params=json.dumps(used_params, ensure_ascii=False),
            lora_hashes=lora_hashes,
            stats_recorded=1,
            error=None,
        )
        # The Editor's current image is client-managed (2026-12-01
        # rework): the server does not point any slot at the
        # finished job; the client selects it locally when its
        # completion watcher fires.
    except Exception as e:  # noqa: BLE001 - recorded on the job row
        _update_job(job_id, status="failed", error=str(e)[:800])
    finally:
        with _THREADS_LOCK:
            _THREADS.pop(job_id, None)


def _start_generation(job_id, payload):
    thread = threading.Thread(
        target=_run_generation,
        args=(job_id, payload),
        daemon=True,
    )
    with _THREADS_LOCK:
        _THREADS[job_id] = thread
    thread.start()


def _get_upload(upload_id):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT * FROM upload_images WHERE id = ?",
            (upload_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _png_text_chunks(data):
    """The PNG's text chunks as {keyword: text} (tEXt / zTXt /
    iTXt). WebUI-generated PNGs carry their infotext under the
    "parameters" keyword."""
    texts = {}
    if not data.startswith(PNG_SIG):
        return texts
    pos = len(PNG_SIG)
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        if len(chunk) < length:
            break
        pos += 8 + length + 4
        if ctype == b"IEND":
            break
        if ctype not in (b"tEXt", b"zTXt", b"iTXt"):
            continue
        try:
            if ctype == b"tEXt":
                key, _, value = chunk.partition(b"\x00")
                texts[key.decode("latin-1")] = value.decode(
                    "utf-8", "replace")
            elif ctype == b"zTXt":
                key, _, rest = chunk.partition(b"\x00")
                if rest[:1] == b"\x00":
                    texts[key.decode("latin-1")] = zlib.decompress(
                        rest[1:]).decode("utf-8", "replace")
            else:  # iTXt: key \0 flag method lang \0 translated \0 text
                key, _, rest = chunk.partition(b"\x00")
                if len(rest) < 2:
                    continue
                compressed = rest[0]
                rest = rest[2:]
                _lang, _, rest = rest.partition(b"\x00")
                _translated, _, text = rest.partition(b"\x00")
                if compressed == 1:
                    text = zlib.decompress(text)
                texts[key.decode("utf-8", "replace")] = text.decode(
                    "utf-8", "replace")
        except Exception:
            continue
    return texts


def _prompt_from_infotext(text):
    """The positive prompt of a WebUI infotext: everything before
    the "Negative prompt:" line, minus the trailing "Steps: ..."
    parameter line."""
    lines = text.split("\n")
    if lines and lines[-1].startswith("Steps: "):
        lines = lines[:-1]
    out = []
    for line in lines:
        if line.startswith("Negative prompt:"):
            break
        out.append(line)
    prompt = "\n".join(out).strip()
    return prompt or None


def _extract_png_prompt(data):
    """The positive prompt embedded in an uploaded PNG's
    metadata, or None. A "parameters" chunk (WebUI infotext) is
    parsed; a bare "prompt" chunk is taken as-is."""
    texts = _png_text_chunks(data)
    if texts.get("parameters"):
        return _prompt_from_infotext(texts["parameters"])
    if texts.get("prompt"):
        return texts["prompt"].strip() or None
    return None


_INFOTEXT_KEYS = (
    "Steps", "Sampler", "CFG scale", "Seed", "Size", "Model hash",
    "Model", "VAE hash", "VAE", "Clip skip", "Denoising strength",
    "Schedule type", "Lora hashes", "Hires upscale", "Hires upscaler",
    "ENSD", "Eta",
)
_INFOTEXT_SCHEDULERS = (
    "SGM Uniform", "DDIM Uniform", "Align Your Steps", "Karras",
    "Exponential", "Uniform", "Normal", "Simple", "Beta",
)


def _parse_infotext(text):
    """Parse a WebUI infotext ("parameters" chunk) into the
    generation fields it carries (2026-12-01: uploads fill every
    column the metadata can provide). Best-effort — fields the
    infotext does not carry stay absent from the result."""
    out = {}
    if not text:
        return out
    lines = text.split("\n")
    steps_at = next(
        (i for i, ln in enumerate(lines) if ln.startswith("Steps: ")),
        None)
    if steps_at is None:
        prompt = _prompt_from_infotext(text)
        if prompt:
            out["prompt"] = prompt
        return out
    head = lines[:steps_at]
    prompt_lines = []
    negative_lines = []
    in_negative = False
    for ln in head:
        if ln.startswith("Negative prompt:"):
            in_negative = True
            negative_lines.append(ln[len("Negative prompt:"):].strip())
        elif in_negative:
            negative_lines.append(ln)
        else:
            prompt_lines.append(ln)
    prompt = "\n".join(prompt_lines).strip()
    if prompt:
        out["prompt"] = prompt
    negative = "\n".join(negative_lines).strip()
    if negative:
        out["negativePrompt"] = negative
    # The parameter line: "Key: Value, Key: Value, ..." — values
    # may themselves contain ", " (quoted Lora hashes), so slice
    # between known key positions instead of splitting.
    params_line = lines[steps_at]
    marks = []
    for key in _INFOTEXT_KEYS:
        m = re.search(r"(?:^|, )" + re.escape(key) + r": ", params_line)
        if m:
            marks.append((m.start(), m.end(), key))
    marks.sort()
    params = {}
    for i, (_start, end, key) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(params_line)
        value = params_line[end:stop].strip()
        if value.endswith(","):
            value = value[:-1].strip()
        params[key] = value

    def as_int(key):
        try:
            return int(params[key])
        except (KeyError, ValueError):
            return None

    def as_float(key):
        try:
            return float(params[key])
        except (KeyError, ValueError):
            return None

    if as_int("Steps") is not None:
        out["steps"] = as_int("Steps")
    if as_float("CFG scale") is not None:
        out["cfg"] = as_float("CFG scale")
    if as_int("Seed") is not None:
        out["resultSeed"] = as_int("Seed")
    if params.get("Model"):
        out["model"] = params["Model"]
    if as_float("Denoising strength") is not None:
        out["denoisingStrength"] = as_float("Denoising strength")
        out["mode"] = "img2img"
    else:
        out["mode"] = "txt2img"
    if params.get("Lora hashes"):
        out["loraHashes"] = params["Lora hashes"]
    sampler = params.get("Sampler") or None
    scheduler = params.get("Schedule type") or None
    if sampler and not scheduler:
        # Older infotexts fold the scheduler into the sampler
        # name ("DPM++ 2M Karras").
        for suffix in _INFOTEXT_SCHEDULERS:
            if sampler.endswith(" " + suffix):
                scheduler = suffix
                sampler = sampler[: -len(suffix) - 1]
                break
    if sampler:
        out["sampler"] = sampler
    if scheduler:
        out["scheduler"] = scheduler
    return out


def _upload_view(row):
    width, height = row["width"], row["height"]
    if width is None or height is None:
        # Legacy rows predate the dimension columns: read the size
        # from the image file itself.
        try:
            from PIL import Image

            path = _file_path(row["image_key"])
            if path and os.path.isfile(path):
                with Image.open(path) as img:
                    width, height = img.size
        except Exception:  # noqa: BLE001 - dimensions are best-effort
            width, height = None, None
    return {
        "id": row["id"],
        "fileName": row["file_name"],
        "storedName": row["stored_name"],
        "mimeType": row["mime_type"],
        "byteSize": row["byte_size"],
        "width": width,
        "height": height,
        "imageUrl": _file_url(row["image_key"]),
        "displayUrl": _file_url(row["display_key"] or row["image_key"]),
        "thumbUrl": _thumb_url(row["image_key"]),
        "prompt": row["prompt"],
        # Generation metadata recovered from the PNG's infotext
        # at upload time; each field is null when the metadata
        # did not carry it (or there was none).
        "negativePrompt": row["negative_prompt"],
        "resultSeed": row["result_seed"],
        "steps": row["steps"],
        "cfg": row["cfg"],
        "sampler": row["sampler"],
        "scheduler": row["scheduler"],
        "model": row["model"],
        "mode": row["mode"],
        "denoisingStrength": row["denoising_strength"],
        "loraHashes": row["lora_hashes"],
        "infotext": row["infotext"],
        "createdAt": row["created_at"],
    }


def _store_save_index(value):
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO save_counter (id, value) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET value = excluded.value",
                (int(value),))
            conn.commit()
        finally:
            conn.close()


def _stored_save_index():
    """The latest save index the server holds. The counter is
    managed by the client (2026-11-23): the server only remembers
    the newest value it received — via a save action or
    setSaveIndex — and hands it back as the client's initial
    value at startup. A fresh install starts at 0."""
    conn = _db()
    try:
        row = conn.execute(
            "SELECT value FROM save_counter WHERE id = 1").fetchone()
        return row["value"] if row else 0
    finally:
        conn.close()


def _index_from_args(args):
    """The save index for a save action: the value the client
    incremented and passed. A missing or invalid value falls
    back to the stored latest + 1 so the save still lands."""
    raw = args.get("index")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return _stored_save_index() + 1


def _save_image_response_fail(error):
    return {"ok": False, "error": error, "name": None,
            "counter": None, "seed": None}


def _params_snapshot(row, edited=False, has_mask=False):
    """The generation parameters of a job / upload row as a
    JSON-able dict (camelCase keys, mirroring the job view).
    Stored in an archive page's page.json at archive time so
    the parameters survive the origin record's deletion."""
    if row is None:
        return None
    def _g(key):
        try:
            return row[key]
        except (KeyError, IndexError):
            return None
    return {
        "prompt": _g("prompt"),
        "negativePrompt": _g("negative_prompt"),
        "generationPrompt": _g("generation_prompt"),
        "extraNegativePrompt": _g("extra_negative_prompt"),
        "model": _g("model"),
        "steps": _g("steps"),
        "cfg": _g("cfg"),
        "sampler": _g("sampler"),
        "scheduler": _g("scheduler"),
        "mode": _g("mode"),
        "denoisingStrength": _g("denoising_strength"),
        "width": _g("width"),
        "height": _g("height"),
        "loraHashes": _g("lora_hashes"),
        "edited": bool(edited),
        "hasMask": bool(has_mask),
    }


# --- Action handlers ----------------------------------------------------

def _act_get_word_dictionary(args):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT data FROM word_dictionary WHERE id = 1").fetchone()
        return {"dictionary": row["data"] if row else "{}"}
    finally:
        conn.close()


def _act_get_text_snippets(args):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT data FROM text_snippets WHERE id = 1").fetchone()
        return {"snippets": row["data"] if row else "[]"}
    finally:
        conn.close()


def _act_save_text_snippets(args):
    snippets = args.get("snippets")
    if not isinstance(snippets, list):
        raise ValueError("snippets must be an array")
    data = json.dumps(snippets, ensure_ascii=False)
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO text_snippets (id, data) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (data,),
            )
            conn.commit()
        finally:
            conn.close()
    return {"ok": True}


def _retention_days():
    conn = _db()
    try:
        row = conn.execute(
            "SELECT downloaded_retention_days, trash_retention_days"
            " FROM workspace_state WHERE id = 1").fetchone()
        if not row:
            return 30, 30
        return (row["downloaded_retention_days"] or 30,
                row["trash_retention_days"] or 30)
    finally:
        conn.close()


def _act_set_retention(args):
    values = {}
    for key, col in (("downloadedDays", "downloaded_retention_days"),
                     ("trashDays", "trash_retention_days")):
        raw = args.get(key)
        if raw is None:
            continue
        if (not isinstance(raw, int) or isinstance(raw, bool)
                or raw < 1 or raw > 3650):
            return {"ok": False,
                    "error": "保存期間は 1 以上の整数（日）で指定してください。"}
        values[col] = raw
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO workspace_state (id) VALUES (1)")
            for col, value in values.items():
                conn.execute(
                    f"UPDATE workspace_state SET {col} = ? WHERE id = 1",
                    (value,))
            conn.commit()
        finally:
            conn.close()
    downloaded, trash = _retention_days()
    return {"ok": True, "error": None,
            "downloadedDays": downloaded, "trashDays": trash}


# --- Generation prompt history (keim 2026-12-20) -------------------
# Recorded at generation start (the same timing as word
# prediction learning) when the generation prompt differs
# from the latest entry. Only the prompt and a thumbnail
# copy are kept — no template / positive / negative. The
# thumbnail is a real file under files/prompt-history/,
# copied at completion so deleting the job keeps the
# history entry intact. Cap is a workspace_state setting
# (default 200); overflow deletes oldest row + file.

def _prompt_history_cap():
    conn = _db()
    try:
        row = conn.execute(
            "SELECT prompt_history_cap FROM workspace_state"
            " WHERE id = 1").fetchone()
        if not row:
            return 200
        return row["prompt_history_cap"] or 200
    finally:
        conn.close()


def _trim_prompt_history(conn):
    cap = _prompt_history_cap()
    rows = conn.execute(
        "SELECT id, thumb_key FROM prompt_history"
        " ORDER BY id DESC LIMIT -1 OFFSET ?", (cap,)).fetchall()
    for r in rows:
        _delete_file(r["thumb_key"])
        conn.execute(
            "DELETE FROM prompt_history WHERE id = ?", (r["id"],))
    return len(rows)


def _record_prompt_history(job_id, prompt):
    prompt = (prompt or "").strip()
    if not prompt:
        return
    with _DB_LOCK:
        conn = _db()
        try:
            latest = conn.execute(
                "SELECT prompt FROM prompt_history"
                " ORDER BY id DESC LIMIT 1").fetchone()
            if latest and latest["prompt"] == prompt:
                return
            conn.execute(
                "INSERT INTO prompt_history"
                " (prompt, thumb_key, job_id, created_at)"
                " VALUES (?, NULL, ?, ?)",
                (prompt, job_id, _now_iso()))
            _trim_prompt_history(conn)
            conn.commit()
        finally:
            conn.close()


def _attach_prompt_history_thumb(job_id, png_bytes):
    with _DB_LOCK:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT id FROM prompt_history"
                " WHERE job_id = ? AND thumb_key IS NULL"
                " ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
            if not row:
                return
            thumb = _make_display_jpeg(png_bytes, max_px=128, quality=80)
            if not thumb:
                return
            key = f"prompt-history/{row['id']}.thumb.jpg"
            _write_file(key, thumb)
            conn.execute(
                "UPDATE prompt_history SET thumb_key = ? WHERE id = ?",
                (key, row["id"]))
            conn.commit()
        finally:
            conn.close()


def _act_list_prompt_history(args):
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT * FROM prompt_history ORDER BY id DESC").fetchall()
        return {"items": [{
            "id": r["id"],
            "prompt": r["prompt"],
            "thumbUrl": _file_url(r["thumb_key"]),
            "createdAt": r["created_at"],
        } for r in rows]}
    finally:
        conn.close()


def _act_delete_prompt_history(args):
    deleted = 0
    with _DB_LOCK:
        conn = _db()
        try:
            for item_id in args.get("ids") or []:
                row = conn.execute(
                    "SELECT thumb_key FROM prompt_history WHERE id = ?",
                    (int(item_id),)).fetchone()
                if not row:
                    continue
                _delete_file(row["thumb_key"])
                conn.execute(
                    "DELETE FROM prompt_history WHERE id = ?",
                    (int(item_id),))
                deleted += 1
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "deleted": deleted}


def _act_set_prompt_history_cap(args):
    raw = args.get("cap")
    if (not isinstance(raw, int) or isinstance(raw, bool)
            or raw < 1 or raw > 100000):
        return {"ok": False,
                "error": "プロンプト履歴の上限は 1 以上の整数（件）で指定してください。"}
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO workspace_state (id) VALUES (1)")
            conn.execute(
                "UPDATE workspace_state SET prompt_history_cap = ?"
                " WHERE id = 1", (raw,))
            conn.commit()
            _trim_prompt_history(conn)
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "error": None, "cap": _prompt_history_cap()}


def _act_get_workspace_state(args):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT settings, prompt, settings_initialized,"
            " settings_backup FROM workspace_state WHERE id = 1"
        ).fetchone()
        downloaded_days, trash_days = _retention_days()
        auto_deleted = dict(_AUTO_DELETED)
        prompt_history_cap = _prompt_history_cap()
        if not row:
            return {"settings": "", "settingsInitialized": False,
                    "prompt": "",
                    "saveIndex": _stored_save_index(),
                    "downloadedRetentionDays": downloaded_days,
                    "trashRetentionDays": trash_days,
                    "promptHistoryCap": prompt_history_cap,
                    "autoDeleted": auto_deleted,
                    "capabilities": _capabilities()}
        return {"settings": row["settings"],
                "settingsInitialized": bool(
                    row["settings_initialized"]
                    or (row["settings"] or "").strip()),
                "settingsBackupAvailable": bool(
                    (row["settings_backup"] or "").strip()),
                "prompt": row["prompt"],
                "saveIndex": _stored_save_index(),
                "downloadedRetentionDays": downloaded_days,
                "trashRetentionDays": trash_days,
                "promptHistoryCap": prompt_history_cap,
                "autoDeleted": auto_deleted,
                "capabilities": _capabilities()}
    finally:
        conn.close()


def _act_ack_auto_deleted(args):
    """The client showed the startup auto-delete popup;
    clear the counts so it does not reappear on reload."""
    _AUTO_DELETED["downloaded"] = 0
    _AUTO_DELETED["trash"] = 0
    return {"ok": True}


def _act_set_save_index(args):
    raw = args.get("index")
    if (not isinstance(raw, int) or isinstance(raw, bool)
            or raw < 0 or raw > 999999999):
        return {"ok": False,
                "error": "保存インデクスは 0 以上の整数で指定してください。"}
    _store_save_index(raw)
    return {"ok": True, "error": None}


def _save_workspace_field(field, value):
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO workspace_state (id, settings, prompt) "
                "VALUES (1, '', '') ON CONFLICT(id) DO NOTHING"
            )
            conn.execute(
                f"UPDATE workspace_state SET {field} = ? WHERE id = 1",
                (value,),
            )
            conn.commit()
        finally:
            conn.close()


def _settings_template_count(raw):
    """Template count of a settings bundle, or None when the
    value is not a valid v2 bundle with at least one titled
    template."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("version") != 2:
        return None
    templates = data.get("templates")
    if not isinstance(templates, list):
        return None
    count = sum(
        1 for t in templates
        if isinstance(t, dict)
        and isinstance(t.get("title"), str) and t["title"] != "")
    return count if count > 0 else None


def _act_save_settings(args):
    # Guard (2027-01-02): empty / malformed bundles are refused
    # outright, and the previous settings are backed up before
    # every overwrite. The backup is only replaced by a bundle
    # with at least as many templates, so a reset bundle (and
    # its follow-up saves) can never evict the pre-reset backup.
    raw = args.get("settings")
    if _settings_template_count(raw) is None:
        return {"ok": False,
                "error": "設定が不正なため保存しませんでした。"}
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO workspace_state (id, settings, prompt) "
                "VALUES (1, '', '') ON CONFLICT(id) DO NOTHING"
            )
            row = conn.execute(
                "SELECT settings, settings_backup"
                " FROM workspace_state WHERE id = 1").fetchone()
            current = row["settings"] or ""
            backup = row["settings_backup"] or ""
            if current and current != raw:
                cur_count = _settings_template_count(current) or 0
                bak_count = _settings_template_count(backup) or 0
                if cur_count >= bak_count:
                    conn.execute(
                        "UPDATE workspace_state"
                        " SET settings_backup = ?,"
                        " settings_backup_at = ? WHERE id = 1",
                        (current, _now_iso()))
            conn.execute(
                "UPDATE workspace_state SET settings = ?,"
                " settings_initialized = 1 WHERE id = 1", (raw,))
            conn.commit()
        finally:
            conn.close()
    return {"ok": True}


def _act_save_prompt(args):
    _save_workspace_field("prompt", str(args.get("prompt") or ""))
    return {"ok": True}


# Registered color palette (keim 2026-12-31): one shared
# set of 8 slots above every color selector, stored as a
# JSON array in workspace_state. Entries are "#rrggbb"
# strings or null (empty slot).
def _normalize_color_palette(raw):
    colors = []
    if isinstance(raw, list):
        for entry in raw[:8]:
            if (isinstance(entry, str)
                    and re.fullmatch(r"#[0-9a-fA-F]{6}", entry)):
                colors.append(entry.lower())
            else:
                colors.append(None)
    while len(colors) < 8:
        colors.append(None)
    return colors


def _act_get_color_palette(args):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT color_palette FROM workspace_state WHERE id = 1"
        ).fetchone()
    finally:
        conn.close()
    colors = None
    if row and row["color_palette"]:
        try:
            colors = json.loads(row["color_palette"])
        except (TypeError, ValueError):
            colors = None
    return {"colors": _normalize_color_palette(colors)}


def _act_save_color_palette(args):
    colors = _normalize_color_palette(args.get("colors"))
    _save_workspace_field("color_palette", json.dumps(colors))
    return {"ok": True}


def _act_list_jobs(args):
    # The client manages the full image list locally (2026-12-01
    # client-managed selection rework): all jobs, no limit.
    _sweep_timeouts()
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC").fetchall()
        return {"jobs": [_job_view(dict(r)) for r in rows]}
    finally:
        conn.close()


def _decode_base64_image(value):
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("data:"):
        value = value.split(",", 1)[1] if "," in value else ""
    try:
        return base64.b64decode(value)
    except Exception:  # noqa: BLE001
        return None


def _act_upload_editor_image(args):
    def fail(error):
        return {"ok": False, "error": error, "upload": None}

    data = _decode_base64_image(args.get("dataBase64"))
    if data is None:
        return fail("画像データを読み取れませんでした。")
    if len(data) > MAX_IMAGE_BYTES:
        return fail("画像が大きすぎます（25 MB まで）。")
    if data.startswith(PNG_SIG):
        mime, ext = "image/png", "png"
    elif data.startswith(JPEG_SIG):
        mime, ext = "image/jpeg", "jpg"
    else:
        return fail("画像の形式が PNG でも JPEG でもありません。")

    # A PNG's embedded WebUI infotext fills every generation
    # column it carries (prompt, negative, seed, steps, sampler,
    # model, ...); the raw infotext is kept on the record too.
    # Without metadata the fields simply stay empty.
    prompt = None
    meta = {}
    infotext = None
    if ext == "png":
        texts = _png_text_chunks(data)
        if texts.get("parameters"):
            infotext = texts["parameters"]
            meta = _parse_infotext(infotext)
            prompt = meta.get("prompt")
        if prompt is None:
            prompt = _extract_png_prompt(data)

    width = height = None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
    except Exception:  # noqa: BLE001 - dimensions are best-effort
        pass

    # File names are unified on the record id (2026-12-01 rework):
    # the row is inserted first so its id can name the files —
    # uploads/<id>.<ext>, uploads/<id>.display.jpg,
    # uploads/<id>.thumb.jpg. (Pre-rework uploads keep their
    # timestamp names; their keys live in the record.)
    with _DB_LOCK:
        conn = _db()
        try:
            cur = conn.execute(
                "INSERT INTO upload_images (file_name, stored_name, "
                "mime_type, byte_size, host_path, image_key, display_key, "
                "prompt, width, height, negative_prompt, result_seed, "
                "steps, cfg, sampler, scheduler, model, mode, "
                "denoising_strength, lora_hashes, infotext, created_at) "
                "VALUES (?, '', ?, ?, '', '', NULL, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?)",
                (args.get("fileName") or "", mime, len(data), prompt,
                 width, height, meta.get("negativePrompt"),
                 meta.get("resultSeed"), meta.get("steps"),
                 meta.get("cfg"), meta.get("sampler"),
                 meta.get("scheduler"), meta.get("model"),
                 meta.get("mode"), meta.get("denoisingStrength"),
                 meta.get("loraHashes"), infotext, _now_iso()),
            )
            upload_id = cur.lastrowid
            stored_name = f"{upload_id}.{ext}"
            image_key = f"uploads/{stored_name}"
            host_path = _write_file(image_key, data)
            display_key = None
            client_display = _decode_base64_image(
                args.get("displayDataBase64"))
            if client_display and client_display.startswith(JPEG_SIG):
                display_key = f"uploads/{upload_id}.display.jpg"
                _write_file(display_key, client_display)
            else:
                display = _make_display_jpeg(data)
                if display:
                    display_key = f"uploads/{upload_id}.display.jpg"
                    _write_file(display_key, display)
            _write_thumb(image_key, data)
            conn.execute(
                "UPDATE upload_images SET stored_name = ?, "
                "host_path = ?, image_key = ?, display_key = ? "
                "WHERE id = ?",
                (stored_name, host_path, image_key, display_key,
                 upload_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM upload_images WHERE id = ?",
                (upload_id,)).fetchone()
        finally:
            conn.close()
    return {"ok": True, "error": None,
            "upload": _upload_view(dict(row))}


def _act_list_upload_images(args):
    # Full list, like listJobs (client-managed image info).
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT * FROM upload_images ORDER BY id DESC").fetchall()
        return {"uploads": [_upload_view(dict(r)) for r in rows]}
    finally:
        conn.close()


def _move_to_trash(conn, kind, row, file_name, prompt, keys):
    """Move a deleted image's files into ./trashbox/<id>/
    (keim 2026-12-15) and record enough to restore it."""
    payload = {"row": row, "files": {}}
    cur = conn.execute(
        "INSERT INTO trashed_items (kind, file_name, prompt, payload,"
        " deleted_at) VALUES (?, ?, ?, ?, ?)",
        (kind, file_name, prompt, json.dumps(payload), _now_iso()))
    trash_id = cur.lastrowid
    dest_dir = os.path.join(_trash_dir(), str(trash_id))
    os.makedirs(dest_dir, exist_ok=True)
    for key in keys:
        if not key:
            continue
        src = _file_path(key)
        if src and os.path.isfile(src):
            name = os.path.basename(key)
            try:
                os.replace(src, os.path.join(dest_dir, name))
                payload["files"][key] = name
            except OSError:
                pass
    conn.execute("UPDATE trashed_items SET payload = ? WHERE id = ?",
                 (json.dumps(payload), trash_id))
    return trash_id


def _act_list_trash(args):
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT * FROM trashed_items ORDER BY id DESC").fetchall()
        items = []
        for r in rows:
            try:
                payload = json.loads(r["payload"]) or {}
            except (TypeError, ValueError):
                payload = {}
            files = payload.get("files") or {}
            thumb = None
            for key, name in files.items():
                if ".thumb." in name or ".display." in name:
                    thumb = f"trashbox/{r['id']}/{name}"
                    break
            if thumb is None and files:
                name = next(iter(files.values()))
                thumb = f"trashbox/{r['id']}/{name}"
            items.append({
                "id": r["id"],
                "kind": r["kind"],
                "fileName": r["file_name"],
                "prompt": r["prompt"],
                "thumbUrl": _file_url(thumb),
                "deletedAt": r["deleted_at"],
            })
        return {"items": items}
    finally:
        conn.close()


def _restore_trash_item(conn, trash_id):
    r = conn.execute("SELECT * FROM trashed_items WHERE id = ?",
                     (trash_id,)).fetchone()
    if not r:
        return False
    try:
        payload = json.loads(r["payload"]) or {}
    except (TypeError, ValueError):
        payload = {}
    row = payload.get("row") or {}
    table = {"job": "jobs", "upload": "upload_images"}.get(r["kind"])
    if table and row:
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]
        use = [c for c in cols if c in row]
        if "id" in use:
            exists = conn.execute(
                f"SELECT 1 FROM {table} WHERE id = ?",
                (row["id"],)).fetchone()
            if exists:
                use.remove("id")
        conn.execute(
            f"INSERT INTO {table} ({', '.join(use)})"
            f" VALUES ({', '.join('?' * len(use))})",
            [row[c] for c in use])
    for key, name in (payload.get("files") or {}).items():
        src = os.path.join(_trash_dir(), str(trash_id), name)
        dest = _file_path(key)
        if dest and os.path.isfile(src):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            try:
                os.replace(src, dest)
            except OSError:
                pass
    conn.execute("DELETE FROM trashed_items WHERE id = ?", (trash_id,))
    try:
        os.rmdir(os.path.join(_trash_dir(), str(trash_id)))
    except OSError:
        pass
    return True


def _delete_trash_item(conn, trash_id):
    r = conn.execute("SELECT payload FROM trashed_items WHERE id = ?",
                     (trash_id,)).fetchone()
    if not r:
        return False
    try:
        payload = json.loads(r["payload"]) or {}
    except (TypeError, ValueError):
        payload = {}
    for name in (payload.get("files") or {}).values():
        path = os.path.join(_trash_dir(), str(trash_id), name)
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass
    conn.execute("DELETE FROM trashed_items WHERE id = ?", (trash_id,))
    try:
        os.rmdir(os.path.join(_trash_dir(), str(trash_id)))
    except OSError:
        pass
    return True


def _act_restore_trash(args):
    restored = 0
    with _DB_LOCK:
        conn = _db()
        try:
            for item_id in args.get("ids") or []:
                if _restore_trash_item(conn, int(item_id)):
                    restored += 1
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "restored": restored}


def _act_delete_trash(args):
    deleted = 0
    with _DB_LOCK:
        conn = _db()
        try:
            for item_id in args.get("ids") or []:
                if _delete_trash_item(conn, int(item_id)):
                    deleted += 1
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "deleted": deleted}


def _cleanup_trash():
    """Startup sweep: trash older than a week is deleted
    permanently (keim 2026-12-15), like downloaded copies."""
    from datetime import timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(
        days=_retention_days()[1])
    removed = 0
    with _DB_LOCK:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT id, deleted_at FROM trashed_items").fetchall()
            for r in rows:
                try:
                    deleted = datetime.strptime(
                        r["deleted_at"], "%Y-%m-%dT%H:%M:%S.%fZ"
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    deleted = None
                if deleted is not None and deleted < cutoff:
                    if _delete_trash_item(conn, r["id"]):
                        removed += 1
            conn.commit()
        finally:
            conn.close()
    _AUTO_DELETED["trash"] = removed
    if removed:
        print(f"[Mobile+] Trash: removed {removed} expired at startup")


def _act_delete_upload_image(args):
    upload = _get_upload(int(args["uploadId"]))
    if not upload:
        return {"ok": True, "deleted": 0}
    # The client's selections are client-managed: if the deleted
    # upload was being displayed or used as the inpaint source,
    # the client drops its own selection when it reconciles.
    with _DB_LOCK:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT * FROM upload_images WHERE id = ?",
                (upload["id"],)).fetchone()
            if row:
                _move_to_trash(
                    conn, "upload", dict(row),
                    row["file_name"] or row["stored_name"],
                    row["prompt"],
                    [row["image_key"], row["display_key"],
                     _thumb_key_for(row["image_key"])])
            conn.execute("DELETE FROM upload_images WHERE id = ?",
                         (upload["id"],))
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "deleted": 1}


def _act_create_job(args):
    _sweep_timeouts()
    # Payload passthrough: the client composes the complete sdapi
    # payload and the worker hands it to the API verbatim — no
    # composition, no fixed inpaint values, no guardrails on this
    # side. The only requirement here is transport shape.
    payload = args.get("payload")
    if not isinstance(payload, dict):
        return {"ok": False, "jobId": None,
                "error": "payload が必要です。"}

    now = _now_iso()
    with _DB_LOCK:
        conn = _db()
        try:
            cur = conn.execute(
                "INSERT INTO jobs (kind, status, phase, phase_updated_at, "
                "model, prompt, negative_prompt, generation_prompt, "
                "extra_negative_prompt, width, "
                "height, seed_mode, seed_input, steps, cfg, sampler, "
                "scheduler, mode, denoising_strength, resize_mode, created_at, "
                "updated_at) VALUES ('generate', 'running', "
                "'agent_starting', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?)",
                (
                    now,
                    args.get("model"), args.get("prompt"),
                    args.get("negativePrompt"),
                    args.get("generationPrompt"),
                    args.get("extraNegativePrompt"),
                    args.get("width"), args.get("height"),
                    args.get("seedMode"), args.get("seed"),
                    args.get("steps"), args.get("cfg"),
                    args.get("sampler"), args.get("scheduler"),
                    args.get("mode") or "txt2img",
                    args.get("denoisingStrength"),
                    args.get("resizeMode"),
                    now, now,
                ),
            )
            job_id = cur.lastrowid
            # Lineage: a txt2img job is its own root; an
            # img2img job's parent is the source image (the
            # client names it via sourceJobId / sourceUploadId)
            # and it inherits the parent's root (an upload is
            # its own root).
            parent_ref = None
            root_ref = f"job:{job_id}"
            if (args.get("mode") or "txt2img") == "img2img":
                if args.get("sourceJobId"):
                    parent_ref = f"job:{int(args['sourceJobId'])}"
                    prow = conn.execute(
                        "SELECT root_ref FROM jobs WHERE id = ?",
                        (int(args["sourceJobId"]),)).fetchone()
                    if prow and prow["root_ref"]:
                        root_ref = prow["root_ref"]
                    else:
                        root_ref = parent_ref
                elif (args.get("initSource") == "upload"
                        and args.get("sourceUploadId")):
                    parent_ref = f"upload:{int(args['sourceUploadId'])}"
                    root_ref = parent_ref
            conn.execute(
                "UPDATE jobs SET parent_ref = ?, root_ref = ? "
                "WHERE id = ?",
                (parent_ref, root_ref, job_id))
            conn.commit()
        finally:
            conn.close()

    try:
        _learn_from_prompt(args.get("generationPrompt") or args.get("prompt") or "")
    except Exception:  # noqa: BLE001 - learning must not block generation
        pass
    try:
        _record_prompt_history(
            job_id, args.get("generationPrompt") or args.get("prompt") or "")
    except Exception:  # noqa: BLE001 - history must not block generation
        pass

    _start_generation(job_id, payload)
    return {"ok": True, "jobId": job_id, "error": None}


def _act_create_edited_job(args):
    """画像加工の保存： bake the processing pane's adjustments
    (brightness / saturation / contrast / temperature, -100..100
    percent) into the source image with PIL and record the result
    as a new completed job, which becomes the Editor's image —
    the same end state as a finished generation, without a
    generation. The factors are 1 + v/100 applied in brightness,
    contrast, color order, then the temperature channel gains
    (mirroring temperatureGains in the client), matching the
    pane's preview."""
    def _fail(msg):
        return {"ok": False, "jobId": None, "error": msg}

    def _pct(name):
        try:
            v = int(round(float(args.get(name) or 0)))
        except (TypeError, ValueError):
            v = 0
        return max(-100, min(100, v))

    brightness = _pct("brightness")
    saturation = _pct("saturation")
    contrast = _pct("contrast")
    temperature = _pct("temperature")
    source_kind = args.get("sourceKind")
    src_job = None
    src_upload = None
    conn = _db()
    try:
        if source_kind == "job":
            row = conn.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (args.get("jobId"),)).fetchone()
            if row is None or not row["image_key"]:
                return _fail("加工元の生成画像が見つかりません。")
            src_job = dict(row)
            image_key = src_job["image_key"]
        elif source_kind == "page":
            # Manga 統合登録 (keim 2027-01-02): the flattened
            # page rides in as drawingFull; no source image.
            image_key = None
        elif source_kind == "upload":
            row = conn.execute(
                "SELECT * FROM upload_images WHERE id = ?",
                (args.get("uploadId"),)).fetchone()
            if row is None:
                return _fail("加工元のアップロード画像が見つかりません。")
            src_upload = dict(row)
            image_key = f"uploads/{src_upload['stored_name']}"
        else:
            return _fail("加工元の画像が指定されていません。")
    finally:
        conn.close()

    if source_kind == "page" and not (
            args.get("drawingFull")
            and isinstance(args.get("drawing"), str)
            and args.get("drawing")):
        return _fail("統合登録するページ画像が指定されていません。")
    img = None
    if image_key is not None:
        path = _file_path(image_key)
        if not path or not os.path.isfile(path):
            return _fail("加工元の画像ファイルが見つかりません。")
    try:
        from PIL import Image, ImageEnhance
        if image_key is not None:
            with open(path, "rb") as f:
                src_bytes = f.read()
            img = Image.open(io.BytesIO(src_bytes)).convert("RGB")
        drawing_b64 = args.get("drawing")
        drew = False
        if args.get("drawingFull") and isinstance(drawing_b64, str) \
                and drawing_b64:
            # The drawing is the complete flattened image (the
            # source image itself is one of the layers): take it
            # as the result as-is — no tone (suspended) and no
            # compositing over the source. Transparency survives
            # into the PNG; a fully opaque result is stored
            # as RGB like before.
            layer = Image.open(
                io.BytesIO(base64.b64decode(drawing_b64))).convert("RGBA")
            # drawingFull is the complete image at its current
            # logical size: outpaint expands it past the source
            # size, so never resize back to the source (that
            # squashed the aspect ratio, keim 2026-12-30).
            if layer.getchannel("A").getextrema()[0] == 255:
                img = layer.convert("RGB")
            else:
                img = layer
            drew = True
        else:
            if brightness != 0:
                img = ImageEnhance.Brightness(img).enhance(1 + brightness / 100)
            if contrast != 0:
                img = ImageEnhance.Contrast(img).enhance(1 + contrast / 100)
            if saturation != 0:
                img = ImageEnhance.Color(img).enhance(1 + saturation / 100)
            if temperature != 0:
                k = temperature / 100
                gains = (1 + 0.25 * k, 1 + 0.05 * k, 1 - 0.25 * k)
                img = Image.merge("RGB", tuple(
                    ch.point([max(0, min(255, round(i * g))) for i in range(256)])
                    for ch, g in zip(img.split(), gains)
                ))
            if isinstance(drawing_b64, str) and drawing_b64:
                layer = Image.open(
                    io.BytesIO(base64.b64decode(drawing_b64))).convert("RGBA")
                if layer.size != img.size:
                    layer = layer.resize(img.size)
                base_rgba = img.convert("RGBA")
                base_rgba.alpha_composite(layer)
                img = base_rgba.convert("RGB")
                drew = True
        out = io.BytesIO()
        img.save(out, "PNG")
        png_bytes = out.getvalue()
        width, height = img.size
    except Exception as e:  # noqa: BLE001 - surfaced to the client
        return _fail(f"画像の加工に失敗しました: {e}"[:800])

    now = _now_iso()
    with _DB_LOCK:
        conn = _db()
        try:
            meta = src_job if src_job is not None else src_upload

            def _inh(key, snap_key=None):
                if meta is not None:
                    try:
                        v = meta[key]
                    except (KeyError, IndexError):
                        v = None
                    if v is not None:
                        return v
                return None

            cur = conn.execute(
                "INSERT INTO jobs (kind, status, phase, phase_updated_at, "
                "model, prompt, negative_prompt, generation_prompt, "
                "extra_negative_prompt, width, "
                "height, seed_mode, seed_input, steps, cfg, sampler, "
                "scheduler, mode, denoising_strength, resize_mode, "
                "lora_hashes, created_at, "
                "updated_at) VALUES ('generate', 'running', "
                "'saving', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?)",
                (
                    now,
                    _inh("model") or ("page" if source_kind == "page" else None),
                    _inh("prompt") or ("" if source_kind == "page" else None),
                    _inh("negative_prompt", "negativePrompt")
                    or ("" if source_kind == "page" else None),
                    _inh("generation_prompt", "generationPrompt"),
                    _inh("extra_negative_prompt", "extraNegativePrompt"),
                    width, height,
                    src_job["seed_mode"] if src_job else None,
                    src_job["seed_input"] if src_job else None,
                    _inh("steps"),
                    _inh("cfg"),
                    _inh("sampler"),
                    _inh("scheduler"),
                    _inh("mode") or "txt2img",
                    _inh("denoising_strength", "denoisingStrength"),
                    src_job["resize_mode"] if src_job else None,
                    _inh("lora_hashes", "loraHashes"),
                    now, now,
                ),
            )
            job_id = cur.lastrowid
            # Lineage: the edited job's parent is the image
            # that was processed; it inherits the parent's
            # root (an upload is its own root).
            if src_job is not None:
                parent_ref = f"job:{src_job['id']}"
                root_ref = src_job["root_ref"] or parent_ref
            elif src_upload is not None:
                parent_ref = f"upload:{src_upload['id']}"
                root_ref = parent_ref
            else:
                # Manga page 統合登録: its own root.
                parent_ref = f"job:{job_id}"
                root_ref = parent_ref
            conn.execute(
                "UPDATE jobs SET parent_ref = ?, root_ref = ? "
                "WHERE id = ?",
                (parent_ref, root_ref, job_id))
            conn.commit()
        finally:
            conn.close()

    image_key = f"jobs/{job_id}.png"
    host_path = _write_file(image_key, png_bytes)
    display_key = None
    display = _make_display_jpeg(png_bytes)
    if display:
        display_key = f"jobs/{job_id}.display.jpg"
        _write_file(display_key, display)
    _write_thumb(image_key, png_bytes)
    used_params = {
        "edited": True,
        "sourceKind": source_kind,
        "sourceJobId": src_job["id"] if src_job else None,
        "sourceUploadId": src_upload["id"] if src_upload else None,
        "brightness": brightness,
        "saturation": saturation,
        "contrast": contrast,
        "temperature": temperature,
        "drawing": drew,
        "drawingFull": bool(args.get("drawingFull")),
    }
    inherited_seed = None
    for _cand in (src_job, src_upload):
        if _cand is not None and _cand.get("result_seed") is not None:
            inherited_seed = _cand["result_seed"]
            break
    if inherited_seed is None:
        # No seed to inherit (e.g. a non-SD upload): carry the
        # edited job's own id so the processed image stays
        # saveable (keim 2026-12-13).
        inherited_seed = job_id
    _update_job(
        job_id,
        status="completed",
        phase=None,
        result_seed=inherited_seed,
        image_key=image_key,
        display_key=display_key,
        host_path=host_path,
        used_params=json.dumps(used_params, ensure_ascii=False),
        error=None,
    )
    # Client-managed selection: the client points its Editor at
    # the returned jobId itself.
    return {"ok": True, "jobId": job_id, "error": None}


def _act_poll_generation_job(args):
    job = _get_job(int(args["jobId"]))
    if job is None:
        return {"state": "missing", "error": None, "progress": None}
    if job["status"] == "completed":
        return {"state": "completed", "error": None, "progress": None}
    if job["status"] == "failed":
        return {"state": "failed", "error": job["error"], "progress": None}
    progress = None
    if job["phase"] == "generating":
        progress = _fetch_sd_progress()
    return {"state": "running", "error": None, "progress": progress}


def _act_delete_jobs(args):
    # Selections are client-managed: the client drops its own
    # selection of a deleted job when it reconciles the list.
    deleted = 0
    with _DB_LOCK:
        conn = _db()
        try:
            for job_id in args.get("jobIds") or []:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?",
                    (int(job_id),)).fetchone()
                if not row:
                    continue
                keys = [row["image_key"], row["display_key"]]
                if row["image_key"]:
                    keys.append(_thumb_key_for(row["image_key"]))
                _move_to_trash(
                    conn, "job", dict(row),
                    os.path.basename(row["image_key"])
                    if row["image_key"] else f"{int(job_id)}.png",
                    row["prompt"], keys)
                conn.execute("DELETE FROM jobs WHERE id = ?",
                             (int(job_id),))
                mask = os.path.join(
                    _STATE["data_dir"], "masks", f"{int(job_id)}.png")
                if os.path.isfile(mask):
                    try:
                        os.remove(mask)
                    except OSError:
                        pass
                deleted += 1
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "deleted": deleted}


# Auto-select models (2026-12-02 rework): all seven run
# LOCALLY in this backend through the rembg library — the
# sd-webui-rembg extension is no longer involved. rembg is
# installed into the WebUI venv by the extension's install.py
# (pinned at 2.0.71, --no-deps, mirroring how sd-webui-rembg
# installs it); model files download on first use into
# <forge>/models/u2net (U2NET_HOME, set at the top of this
# module) — the files rembg 2.0.71 expects for BiRefNet are
# byte-identical to the ones earlier placed there for the
# previous hand-rolled inference, so they are reused as-is
# (verified on illu 2026-12-02). The import is lazy so a
# missing rembg degrades to the "rembg_unavailable" error
# instead of breaking the backend. Sessions are cached per
# model — EXCEPT birefnet-general, whose session peaks at
# ~7.4GB of VRAM next to the WebUI's own usage on a 16GB
# card (measured on illu 2026-12-02): it is built per call
# and dropped. All inference is serialized on one lock: the
# client is a single-user mobile pane, and concurrent
# predicts would only multiply the VRAM peak.
_AUTO_SELECT_MODELS = {
    "birefnet-general",
    "birefnet-general-lite",
    "u2net",
    "isnet-general-use",
    "silueta",
    "u2net_human_seg",
    "isnet-anime",
}
_PER_CALL_MODELS = {"birefnet-general"}
_REMBG_SESSIONS = {}
_REMBG_LOCK = threading.Lock()


def _rembg_mask(data_b64, model):
    """Run a rembg session locally; returns the mask as a
    base64 grayscale PNG."""
    import rembg
    from PIL import Image

    img = Image.open(io.BytesIO(base64.b64decode(data_b64)))
    with _REMBG_LOCK:
        if model in _PER_CALL_MODELS:
            session = rembg.new_session(model)
            try:
                masks = session.predict(img)
            finally:
                del session
        else:
            session = _REMBG_SESSIONS.get(model)
            if session is None:
                session = rembg.new_session(model)
                _REMBG_SESSIONS[model] = session
            masks = session.predict(img)
    mask = masks[0].convert("L")
    buf = io.BytesIO()
    mask.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _act_remove_background(args):
    """Auto-select mask for the process pane: run the chosen
    rembg model in the aux worker (see the worker section
    below) and return the grayscale MASK — the client turns
    it into the crop selection. The model comes from the
    client's popup, restricted to _AUTO_SELECT_MODELS. The
    first call for a model downloads it, which can take a
    while; the action runs on a threadpool thread, so the
    WebUI event loop stays free."""
    if not _feature("ai"):
        return {"ok": False, "error": "ai_unavailable"}
    data_b64 = args.get("imageBase64") or ""
    if not data_b64:
        return {"ok": False, "error": "image required"}
    model = args.get("model") or "u2net"
    if model not in _AUTO_SELECT_MODELS:
        return {"ok": False, "error": f"unknown rembg model: {model}"}
    try:
        return _aux_call(
            {"kind": "removeBackground", "imageBase64": data_b64,
             "model": model}
        )
    except Exception as e:  # noqa: BLE001 - worker failure
        return {"ok": False, "error": f"rembg failed: {e}"}


# --- Depth estimation （焦点深度， 2026-12-02) -------------------
# Depth Anything V2 Small via transformers (already part of
# Forge's stack — torch + transformers, no new dependency and
# nothing for install.py to add). The HF model
# (depth-anything/Depth-Anything-V2-Small-hf, Apache-2.0)
# downloads on first use into the shared HF cache. The model
# and processor are cached after the first load; inference is
# serialized on one lock like rembg's. The result is the
# relative depth min-max normalized to a grayscale PNG at the
# input's size (bright = near, per the model's convention of
# larger values closer — the client only uses DIFFERENCES
# against a picked focal value, so the sign convention does
# not matter to the blur).
_DEPTH_MODEL_ID = "depth-anything/Depth-Anything-V2-Small-hf"
_DEPTH_STATE = {}
_DEPTH_LOCK = threading.Lock()


def _depth_map(data_b64):
    """Estimate depth; returns the depth map as a base64
    grayscale PNG at the input image's size."""
    import torch
    from PIL import Image
    from transformers import AutoImageProcessor, AutoModelForDepthEstimation

    img = Image.open(io.BytesIO(base64.b64decode(data_b64))).convert("RGB")
    with _DEPTH_LOCK:
        if "model" not in _DEPTH_STATE:
            device = "cuda" if torch.cuda.is_available() else "cpu"
            processor = AutoImageProcessor.from_pretrained(_DEPTH_MODEL_ID)
            model = AutoModelForDepthEstimation.from_pretrained(_DEPTH_MODEL_ID)
            model = model.to(device)
            model.eval()
            _DEPTH_STATE["processor"] = processor
            _DEPTH_STATE["model"] = model
            _DEPTH_STATE["device"] = device
        processor = _DEPTH_STATE["processor"]
        model = _DEPTH_STATE["model"]
        device = _DEPTH_STATE["device"]
        inputs = processor(images=img, return_tensors="pt")
        inputs = {k: v.to(device) for k, v in inputs.items()}
        with torch.no_grad():
            depth = model(**inputs).predicted_depth
        depth = torch.nn.functional.interpolate(
            depth.unsqueeze(1),
            size=(img.height, img.width),
            mode="bicubic",
            align_corners=False,
        )[0, 0]
        lo = float(depth.min())
        hi = float(depth.max())
        if hi > lo:
            depth = (depth - lo) / (hi - lo)
        else:
            depth = torch.zeros_like(depth)
        arr = (depth.clamp(0, 1) * 255).to(torch.uint8).cpu().numpy()
    out = Image.fromarray(arr, mode="L")
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _act_estimate_depth(args):
    """Focus-depth depth map for the process pane: run Depth
    Anything V2 Small in the aux worker and return the
    grayscale depth PNG — the client picks a focal depth from
    it and composites the blur itself. The first call
    downloads the model, which can take a while; the action
    runs on a threadpool thread, so the WebUI event loop
    stays free."""
    if not _feature("ai"):
        return {"ok": False, "error": "ai_unavailable"}
    data_b64 = args.get("imageBase64") or ""
    if not data_b64:
        return {"ok": False, "error": "image required"}
    try:
        return _aux_call(
            {"kind": "estimateDepth", "imageBase64": data_b64}
        )
    except Exception as e:  # noqa: BLE001 - worker failure
        return {"ok": False, "error": f"depth failed: {e}"}

# --- LaMa inpainting （消しゴム, 2026-12-06) -----------------
# Object removal for the process pane's filter panel: the
# client sends the target layer's image plus a grayscale
# mask (white = remove) and simple-lama-inpainting's
# TorchScript big-lama model fills the masked region in.
# The package's metadata pins numpy <2 and pillow <10
# (Forge runs numpy 2.x / pillow 13 — the inference path
# uses only basic APIs of both and works in practice), so
# install.py brings it in with --no-deps; its remaining
# imports (torch, cv2) are Forge's own. The model file
# (~200 MB) downloads from the package's GitHub release
# into the torch hub cache on first use. The SimpleLama
# instance is cached here (in the aux worker process) after
# the first load; calls are serialized on one lock.
_LAMA_STATE = {}
_LAMA_LOCK = threading.Lock()


def _lama_inpaint(image_b64, mask_b64):
    """Inpaint the masked region; returns the result as a
    base64 PNG at the input image's size."""
    from PIL import Image
    from simple_lama_inpainting import SimpleLama

    img = Image.open(io.BytesIO(base64.b64decode(image_b64))).convert("RGB")
    mask = Image.open(io.BytesIO(base64.b64decode(mask_b64))).convert("L")
    if mask.size != img.size:
        mask = mask.resize(img.size)
    with _LAMA_LOCK:
        lama = _LAMA_STATE.get("lama")
        if lama is None:
            lama = SimpleLama()
            _LAMA_STATE["lama"] = lama
        result = lama(img, mask)
    # The package pads the input to a multiple of 8 before
    # inference; if the model returns the padded size, crop
    # back to the input's (padding is bottom/right only).
    if result.size != img.size:
        result = result.crop((0, 0, img.width, img.height))
    buf = io.BytesIO()
    result.convert("RGB").save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _act_sd_inpaint(args):
    """SD inpainting for the process pane filter: one
    /sdapi/v1/img2img pass over the client's image + mask
    pair with the client's generation parameters. The image
    is the composite of the layers below the current one and
    the mask is the current layer's alpha (white = target;
    `invert` flips the target to the unmasked area, exactly
    like the generation flow's mask handling)."""
    image_b64 = args.get("imageBase64") or ""
    mask_b64 = args.get("maskBase64") or ""
    if not image_b64 or not mask_b64:
        return {"ok": False, "error": "image and mask required"}
    try:
        from PIL import Image
        raw = base64.b64decode(image_b64)
        with Image.open(io.BytesIO(raw)) as im:
            width, height = im.size
    except Exception:  # noqa: BLE001 - undecodable payload
        return {"ok": False, "error": "image is not decodable"}
    checkpoint = (args.get("checkpoint") or "").strip()
    payload = {
        "init_images": [image_b64],
        "mask": mask_b64,
        "prompt": args.get("prompt") or "",
        "negative_prompt": args.get("negativePrompt") or "",
        "steps": max(1, min(150, int(args.get("steps") or 20))),
        "cfg_scale": float(args.get("cfg") or 7),
        "sampler_name": args.get("sampler") or "DPM++ 2M",
        "scheduler": args.get("scheduler") or "Automatic",
        "denoising_strength": float(args.get("denoisingStrength") or 0.75),
        "mask_blur": max(0, int(args.get("maskBlur") or 0)),
        "inpainting_mask_invert": 1 if args.get("invert") else 0,
        "inpainting_fill": int(args.get("inpaintingFill") or 1),
        "inpaint_full_res": bool(args.get("inpaintFullRes")),
        "inpaint_full_res_padding": max(
            0, int(args.get("inpaintFullResPadding") or 32)),
        "resize_mode": 1,
        "seed": -1,
        "batch_size": 1,
        "n_iter": 1,
        # Generation size is client-computed (keim 2026-12-14:
        # inpaint crop-linked sizing / outpaint strip sizing);
        # absent = the sent image's own size.
        "width": max(64, int(args.get("genWidth") or width)),
        "height": max(64, int(args.get("genHeight") or height)),
        "include_init_images": False,
    }
    if checkpoint:
        payload["override_settings"] = {
            "sd_model_checkpoint": checkpoint,
        }
        payload["override_settings_restore_afterwards"] = True
    try:
        res = _sdapi_post("/sdapi/v1/img2img", payload, timeout=900)
    except Exception as e:  # noqa: BLE001 - sdapi failure
        return {"ok": False, "error": f"inpaint failed: {e}"}
    images = res.get("images") or []
    if not images:
        return {"ok": False, "error": "inpaint returned no image"}
    return {"ok": True, "imageBase64": images[0]}


def _act_lama_inpaint(args):
    """LaMa object removal for the process pane: run the
    model in the aux worker on the client's image + mask
    pair and return the inpainted image. The first call
    downloads the model (~200 MB), which can take a while;
    the action runs on a threadpool thread, so the WebUI
    event loop stays free."""
    if not _feature("ai"):
        return {"ok": False, "error": "ai_unavailable"}
    image_b64 = args.get("imageBase64") or ""
    mask_b64 = args.get("maskBase64") or ""
    if not image_b64 or not mask_b64:
        return {"ok": False, "error": "image and mask required"}
    try:
        return _aux_call(
            {"kind": "lamaInpaint", "imageBase64": image_b64,
             "maskBase64": mask_b64}
        )
    except Exception as e:  # noqa: BLE001 - worker failure
        return {"ok": False, "error": f"lama failed: {e}"}


# --- Face detection (imgutils, restored 2026-12-14) -------
# Anime face detection via dghs-imgutils (keim's choice over
# wiring ADetailer): detect_faces runs a YOLOv8 model trained
# on anime faces (deepghs/anime_face_detection on HF, level
# "s", v1.4) through onnxruntime. imgutils is an OPTIONAL
# dependency installed with --no-deps (see install.py); a
# missing install surfaces as imgutils_unavailable. Runs in
# the aux worker; the model downloads into the HF cache on
# first use.
_FACE_LOCK = threading.Lock()


def _detect_faces(data_b64):
    """Detect anime faces; boxes in NORMALIZED coordinates
    (x, y, w, h as fractions of the input image) with
    confidences."""
    from imgutils.detect.face import detect_faces
    from PIL import Image

    img = Image.open(io.BytesIO(base64.b64decode(data_b64))).convert("RGB")
    w, h = img.size
    with _FACE_LOCK:
        found = detect_faces(img, level="s")
    faces = []
    for (x0, y0, x1, y1), _label, conf in found:
        faces.append(
            {
                "x": x0 / w,
                "y": y0 / h,
                "w": (x1 - x0) / w,
                "h": (y1 - y0) / h,
                "confidence": round(float(conf), 4),
            }
        )
    return faces


def _act_detect_faces(args):
    """Face boxes for the inpaint panel's 顔認識 (keim
    2026-12-14): the client turns them into the mask
    selection."""
    if not _feature("ai"):
        return {"ok": False, "error": "ai_unavailable"}
    data_b64 = args.get("imageBase64") or ""
    if not data_b64:
        return {"ok": False, "error": "image required"}
    try:
        return _aux_call({"kind": "detectFaces", "imageBase64": data_b64})
    except Exception as e:  # noqa: BLE001 - worker failure
        return {"ok": False, "error": f"face detection failed: {e}"}


# --- Auxiliary inference worker (2026-12-03) --------------
# The three AI helpers above (_rembg_mask, _depth_map,
# _detect_faces) no longer run in this process. In-process,
# onnxruntime's CUDA arena and the cached sessions held
# their peak VRAM until the WebUI restarted — about 10 GB
# across one full pass of the features (birefnet-general-
# lite alone retained 6.2 GB) — and generation eventually
# starved into CUDA OOM. They now run in ONE child process
# (scripts/aux_worker.py, which imports this module and
# calls those same functions there). The backend spawns it
# lazily on the first aux call and keeps it for the client's
# process-pane session; the client's releaseAuxWorker call
# (fired when it leaves the process pane) shuts it down and
# its VRAM returns to the OS wholesale. Safety nets in the
# worker: 15 idle minutes or stdin EOF (WebUI death) also
# end it. Calls are serialized on _AUX_LOCK — the worker is
# single-threaded, so responses always match requests.
_AUX_LOCK = threading.Lock()
_AUX = {"proc": None, "buf": b"", "next_id": 0}


def _aux_spawn_locked():
    script = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "aux_worker.py"
    )
    stderr = subprocess.DEVNULL
    data_dir = _STATE.get("data_dir")
    if data_dir:
        try:
            stderr = open(  # noqa: SIM115 - worker's log for its life
                os.path.join(data_dir, "aux-worker.log"), "ab"
            )
        except OSError:
            stderr = subprocess.DEVNULL
    proc = subprocess.Popen(
        [sys.executable, script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr,
    )
    _AUX["proc"] = proc
    _AUX["buf"] = b""


def _aux_drop_locked():
    proc = _AUX["proc"]
    _AUX["proc"] = None
    _AUX["buf"] = b""
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _aux_readline_locked(proc):
    while b"\n" not in _AUX["buf"]:
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            raise RuntimeError("aux worker exited")
        _AUX["buf"] += chunk
    line, _AUX["buf"] = _AUX["buf"].split(b"\n", 1)
    return line


def _aux_call(payload):
    """Send one request to the aux worker (spawning it when
    needed) and return its response dict. Raises on worker
    failure; the caller maps that to its public error."""
    with _AUX_LOCK:
        proc = _AUX["proc"]
        if proc is None or proc.poll() is not None:
            _aux_spawn_locked()
            proc = _AUX["proc"]
        _AUX["next_id"] += 1
        req = dict(payload)
        req["id"] = _AUX["next_id"]
        try:
            proc.stdin.write((json.dumps(req) + "\n").encode())
            proc.stdin.flush()
            res = json.loads(_aux_readline_locked(proc))
        except Exception:
            # A dead worker must not wedge later calls: drop
            # the handle so the next call respawns it.
            _aux_drop_locked()
            raise
        if res.get("id") != req["id"]:
            _aux_drop_locked()
            raise RuntimeError("aux worker response mismatch")
        res.pop("id", None)
        return res


def _act_release_aux_worker(args):
    """Client left the process pane: shut the aux worker down
    so its VRAM is released before generation runs. A no-op
    when no worker is running."""
    with _AUX_LOCK:
        proc = _AUX["proc"]
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write(b'{"kind": "shutdown"}\n')
                proc.stdin.flush()
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001 - fall back to kill
                _aux_drop_locked()
            else:
                _AUX["proc"] = None
                _AUX["buf"] = b""
        else:
            _AUX["proc"] = None
            _AUX["buf"] = b""
    return {"ok": True}


def _downloaded_view(row):
    return {
        "id": row["id"],
        "fileName": row["file_name"],
        "sourceKey": row["source_key"],
        "byteSize": row["byte_size"],
        "width": row["width"] if "width" in row.keys() else None,
        "height": row["height"] if "height" in row.keys() else None,
        "imageUrl": _file_url(row["image_key"]),
        "thumbUrl": _thumb_url(row["image_key"]),
        "createdAt": row["created_at"],
    }


def _act_record_download(args):
    """Keep a copy of a downloaded file under downloaded/
    (keim 2026-12-09). Two sources: an existing workbench
    file (sourceKey, copied byte-for-byte) or raw bytes
    from the client (dataBase64 — the process pane's
    exports exist only client-side). Only a thumbnail is
    derived; no display JPEG is made for these copies."""
    import base64

    file_name = (args.get("fileName") or "").strip()
    source_key = args.get("sourceKey") or None
    data = None
    if source_key:
        # Copies of copies are pointless (the downloaded
        # tab's own buttons point here), and only the
        # known file families may be copied.
        if source_key.startswith("downloaded/") or not (
            source_key.startswith(("jobs/", "uploads/", "manga/", "pages/"))
        ):
            return {"ok": False, "error": "unsupported source"}
        data = _read_file(source_key)
        if data is None:
            return {"ok": False, "error": "source file not found"}
        if not file_name:
            file_name = source_key.rsplit("/", 1)[-1]
    elif args.get("dataBase64"):
        try:
            data = base64.b64decode(args["dataBase64"])
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "invalid dataBase64"}
        if not file_name:
            file_name = "download.png"
    if data is None:
        return {"ok": False, "error": "nothing to record"}
    width = height = None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
    except Exception:  # noqa: BLE001
        pass
    ext = "png"
    tail = file_name.rsplit(".", 1)
    if len(tail) == 2 and tail[1].lower() in ("png", "jpg", "jpeg", "webp"):
        ext = tail[1].lower()
    with _DB_LOCK:
        conn = _db()
        try:
            cur = conn.execute(
                "INSERT INTO downloaded_files "
                "(file_name, source_key, image_key, byte_size, "
                "width, height, created_at) "
                "VALUES (?, ?, '', ?, ?, ?, ?)",
                (file_name, source_key, len(data), width, height,
                 _now_iso()))
            new_id = cur.lastrowid
            image_key = f"downloaded/{new_id}.{ext}"
            conn.execute(
                "UPDATE downloaded_files SET image_key = ? WHERE id = ?",
                (image_key, new_id))
            conn.commit()
            row = conn.execute(
                "SELECT * FROM downloaded_files WHERE id = ?",
                (new_id,)).fetchone()
        finally:
            conn.close()
        _write_file(image_key, data)
        _write_thumb(image_key, data)
    return {"ok": True, "item": _downloaded_view(dict(row))}


def _act_list_downloaded(args):
    limit = args.get("limit") or 100
    limit = max(1, min(200, int(limit)))
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT * FROM downloaded_files ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        return {"items": [_downloaded_view(dict(r)) for r in rows]}
    finally:
        conn.close()


def _act_delete_downloaded(args):
    deleted = 0
    with _DB_LOCK:
        conn = _db()
        try:
            for item_id in args.get("ids") or []:
                row = conn.execute(
                    "SELECT image_key FROM downloaded_files WHERE id = ?",
                    (int(item_id),)).fetchone()
                if not row:
                    continue
                conn.execute(
                    "DELETE FROM downloaded_files WHERE id = ?",
                    (int(item_id),))
                _delete_file(row["image_key"])
                _delete_file(_thumb_key_for(row["image_key"]))
                deleted += 1
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "deleted": deleted}


def _cleanup_downloaded():
    """Startup sweep (keim 2026-12-09): downloaded copies
    are temporary — anything generated more than a week
    ago is removed, and the folder's file count plus the
    removed count go to the startup log."""
    from datetime import timedelta

    cutoff = datetime.now(timezone.utc) - timedelta(
        days=_retention_days()[0])
    removed = 0
    kept_keys = set()
    with _DB_LOCK:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT id, image_key, created_at FROM downloaded_files"
            ).fetchall()
            for r in rows:
                try:
                    created = datetime.strptime(
                        r["created_at"], "%Y-%m-%dT%H:%M:%S.%fZ"
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    created = None
                if created is not None and created < cutoff:
                    conn.execute(
                        "DELETE FROM downloaded_files WHERE id = ?",
                        (r["id"],))
                    _delete_file(r["image_key"])
                    _delete_file(_thumb_key_for(r["image_key"]))
                    removed += 1
                else:
                    kept_keys.add(r["image_key"])
                    kept_keys.add(_thumb_key_for(r["image_key"]))
            conn.commit()
        finally:
            conn.close()
    folder = _file_path("downloaded")
    total = 0
    if folder and os.path.isdir(folder):
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            key = f"downloaded/{name}"
            if key not in kept_keys:
                # Orphan (no live row): remove when old,
                # keep while fresh (a record may be about
                # to land).
                try:
                    mtime = datetime.fromtimestamp(
                        os.path.getmtime(path), timezone.utc)
                except OSError:
                    continue
                if mtime < cutoff:
                    try:
                        os.remove(path)
                        removed += 1
                    except OSError:
                        pass
                    continue
            total += 1
    _AUTO_DELETED["downloaded"] = removed
    print("[Mobile+] Downloaded storage: "
          f"{total} files in downloaded/, "
          f"removed {removed} expired at startup")


# --- Model files (keim 2026-12-18): list / delete checkpoint
# and LoRA files, and import from a Civitai model URL. The
# Civitai API key the user enters in the settings pane is
# stored in workspace_state and never returned to the client
# (only whether one is set). ---

_MODEL_DIRS = {
    "checkpoint": ("models", "Stable-diffusion"),
    "lora": ("models", "Lora"),
}
_MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin",
               ".gguf")


def _model_dir(kind):
    if not _feature("modelManagement"):
        return None
    configured = (_CONFIG.get("model_dirs") or {}).get(kind)
    if configured:
        return configured
    parts = _MODEL_DIRS.get(kind)
    if not parts or not _STATE.get("root"):
        return None
    forge_root = os.path.dirname(os.path.dirname(_STATE["root"]))
    return os.path.join(forge_root, *parts)


def _civitai_api_key():
    conn = _db()
    try:
        row = conn.execute(
            "SELECT civitai_api_key FROM workspace_state"
            " WHERE id = 1").fetchone()
        return (row["civitai_api_key"] or "") if row else ""
    finally:
        conn.close()


def _act_list_model_files(args):
    out = {}
    for kind in ("checkpoint", "lora"):
        base = _model_dir(kind)
        items = []
        if base and os.path.isdir(base):
            for dirpath, _dirs, files in os.walk(base):
                for name in files:
                    # Sweep stale .part leftovers (a download
                    # interrupted by a WebUI restart); active
                    # downloads keep theirs.
                    if name.endswith(".part"):
                        stem = name[: -len(".part")]
                        with _DOWNLOADS_LOCK:
                            active = stem in _DOWNLOADS and \
                                _DOWNLOADS[stem]["status"] == \
                                "downloading"
                        if not active:
                            try:
                                os.remove(os.path.join(dirpath, name))
                            except OSError:
                                pass
                        continue
                    if not name.lower().endswith(_MODEL_EXTS):
                        continue
                    full = os.path.join(dirpath, name)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        continue
                    items.append({
                        "name": os.path.relpath(full, base),
                        "size": size,
                    })
        items.sort(key=lambda it: it["name"].lower())
        out["checkpoints" if kind == "checkpoint" else "loras"] = items
    out["hasApiKey"] = bool(_civitai_api_key())
    with _DOWNLOADS_LOCK:
        out["downloads"] = [dict(d) for d in _DOWNLOADS.values()]
        for name in [n for n, d in _DOWNLOADS.items()
                     if d["status"] != "downloading"]:
            del _DOWNLOADS[name]
    return out


def _act_delete_model_file(args):
    kind = args.get("kind")
    name = args.get("name") or ""
    base = _model_dir(kind)
    if not base or not name:
        return {"ok": False, "error": "対象が不正です。"}
    full = os.path.realpath(os.path.join(base, name))
    if not full.startswith(os.path.realpath(base) + os.sep):
        return {"ok": False, "error": "対象が不正です。"}
    if not os.path.isfile(full):
        return {"ok": False, "error": "ファイルが見つかりません。"}
    os.remove(full)
    return {"ok": True, "error": None}


def _act_set_civitai_api_key(args):
    key = (args.get("apiKey") or "").strip()
    with _DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO workspace_state (id) VALUES (1)")
            conn.execute(
                "UPDATE workspace_state SET civitai_api_key = ?"
                " WHERE id = 1", (key or None,))
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "hasApiKey": bool(key)}


_DOWNLOADS = {}
_DOWNLOADS_LOCK = threading.Lock()


def _civitai_headers():
    headers = {"User-Agent": "Mozilla/5.0 (MobilePlus)"}
    key = _civitai_api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _civitai_fetch_json(api_url):
    import urllib.request
    req = urllib.request.Request(api_url,
                                 headers=_civitai_headers())
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _civitai_kind(model_type):
    return {"Checkpoint": "checkpoint", "LORA": "lora",
            "LoCon": "lora", "DoRA": "lora"}.get(model_type or "")


def _civitai_chosen_file(version):
    files = version.get("files") or []
    return next((f for f in files if f.get("primary")), None) \
        or next((f for f in files
                 if (f.get("name") or "").endswith(".safetensors")),
                None) or (files[0] if files else None)


def _act_civitai_versions(args):
    if not _feature("civitai"):
        return {"ok": False, "error": "civitai_unavailable"}
    url = (args.get("url") or "").strip()
    m = re.search(r"civitai\.com/models/(\d+)", url)
    dl = re.search(r"civitai\.com/api/download/models/(\d+)", url)
    try:
        model_id = m.group(1) if m else None
        if not model_id and dl:
            version = _civitai_fetch_json(
                "https://civitai.com/api/v1/model-versions/"
                f"{dl.group(1)}")
            model_id = version.get("modelId")
        if not model_id:
            return {"ok": False,
                    "error": "Civitai のモデルURLを貼ってください。"}
        model = _civitai_fetch_json(
            f"https://civitai.com/api/v1/models/{model_id}")
    except Exception as exc:
        return {"ok": False, "error": f"Civitai API エラー: {exc}"}
    kind = _civitai_kind(model.get("type"))
    if not kind:
        return {"ok": False,
                "error": f"未対応のモデル種別です: {model.get('type')}"}
    versions = []
    for version in model.get("modelVersions") or []:
        chosen = _civitai_chosen_file(version)
        if not chosen or not chosen.get("downloadUrl"):
            continue
        versions.append({
            "id": version.get("id"),
            "name": version.get("name") or "",
            "createdAt": version.get("createdAt") or "",
            "fileName": os.path.basename(
                chosen.get("name") or "model.safetensors"),
            "sizeKB": chosen.get("sizeKB") or 0,
        })
    if not versions:
        return {"ok": False,
                "error": "ダウンロード可能なバージョンがありません。"}
    return {"ok": True, "error": None,
            "modelName": model.get("name") or "",
            "kind": kind, "versions": versions}


def _download_thread(kind, name, download_url, total):
    import urllib.request
    base = _model_dir(kind)
    os.makedirs(base, exist_ok=True)
    dest = os.path.join(base, name)
    part = dest + ".part"
    entry = _DOWNLOADS[name]
    try:
        req = urllib.request.Request(
            download_url, headers=_civitai_headers())
        with urllib.request.urlopen(req, timeout=120) as resp, \
                open(part, "wb") as fh:
            length = resp.headers.get("Content-Length")
            if length:
                entry["total"] = int(length)
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                entry["downloaded"] += len(chunk)
        os.rename(part, dest)
        entry["status"] = "done"
        entry["downloaded"] = entry["total"] or entry["downloaded"]
    except Exception as exc:
        try:
            os.remove(part)
        except OSError:
            pass
        entry["status"] = "error"
        entry["error"] = f"ダウンロード失敗: {exc}"


def _act_start_civitai_import(args):
    if not _feature("civitai"):
        return {"ok": False, "error": "civitai_unavailable"}
    version_id = args.get("versionId")
    if not version_id:
        return {"ok": False, "error": "バージョンが指定されていません。"}
    try:
        version = _civitai_fetch_json(
            "https://civitai.com/api/v1/model-versions/"
            f"{version_id}")
    except Exception as exc:
        return {"ok": False, "error": f"Civitai API エラー: {exc}"}
    kind = _civitai_kind((version.get("model") or {}).get("type"))
    if not kind:
        return {"ok": False, "error": "未対応のモデル種別です。"}
    chosen = _civitai_chosen_file(version)
    if not chosen or not chosen.get("downloadUrl"):
        return {"ok": False,
                "error": "ダウンロード可能なファイルがありません。"}
    name = os.path.basename(chosen.get("name") or "model.safetensors")
    dest = os.path.join(_model_dir(kind), name)
    if os.path.exists(dest):
        return {"ok": False, "error": f"既に存在します: {name}"}
    with _DOWNLOADS_LOCK:
        if name in _DOWNLOADS and \
                _DOWNLOADS[name]["status"] == "downloading":
            return {"ok": False,
                    "error": f"ダウンロード中です: {name}"}
        _DOWNLOADS[name] = {
            "kind": kind, "name": name, "downloaded": 0,
            "total": int((chosen.get("sizeKB") or 0) * 1024),
            "status": "downloading", "error": None,
        }
    threading.Thread(
        target=_download_thread,
        args=(kind, name, chosen["downloadUrl"],
              _DOWNLOADS[name]["total"]),
        daemon=True).start()
    return {"ok": True, "error": None, "kind": kind, "name": name}

# --- Archive pages (keim 2026-12-22) -----------------------------
# Server save is unified into the archive: the only server-side
# manga storage is a standalone page folder, written only on
# explicit archive save. Layout:
#   files/pages/<pageId>/page.json
#   files/pages/<pageId>/<panelId>/layer-<layerId>.<ext>
#   files/pages/<pageId>/_page/layer-<layerId>.<ext>  (pageLayers)
#   files/pages/<pageId>/display.jpg + thumb.jpg (composite)
# page.json image references are bare relative file names.
# Server-reference layers (affine placement of a generated /
# uploaded original) are materialized by a server-side copy
# here — no upload; only locally pixel-edited layers carry
# uploaded bytes. sourceRef provenance stays in page.json.

_MANGA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_MANGA_FILE_RE = re.compile(
    r"^layer-[A-Za-z0-9][A-Za-z0-9_-]*\.(png|jpg|jpeg|webp)$")
# Archive-materialized stamp pattern copies (keim
# 2026-12-28 multi-stamp): stamp-<layerId>-<n>.png inside
# the panel group folder, one per stamp in the layer's set,
# each under a separate id (the file stem).
_MANGA_STAMP_FILE_RE = re.compile(
    r"^stamp-[A-Za-z0-9][A-Za-z0-9_-]*\.png$")


def _pages_root():
    # Archive pages (keim 2026-12-22): a page that belongs to
    # no document still gets exactly one folder, one level
    # under files/: files/pages/<pageId>/page.json + assets.
    return os.path.join(_STATE["data_dir"], "files", "pages")


def _manga_doc_dir(doc_id):
    if not isinstance(doc_id, str) or not _MANGA_ID_RE.match(doc_id):
        return None
    return os.path.join(_pages_root(), doc_id)


def _atomic_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _manga_original_path(conn, ref):
    """Filesystem path of a server-reference original, or None."""
    if not isinstance(ref, dict):
        return None
    table = {"job": "jobs", "upload": "upload_images"}.get(ref.get("kind"))
    if not table:
        return None
    try:
        row = conn.execute(
            f"SELECT image_key FROM {table} WHERE id = ?",
            (int(ref.get("id")),)).fetchone()
    except (TypeError, ValueError):
        return None
    if not row or not row["image_key"]:
        return None
    path = _file_path(row["image_key"])
    return path if path and os.path.isfile(path) else None


def _manga_layers(doc):
    """Yield (group_id, layer) for every layer in the document;
    pageLayers use the "_page" group folder."""
    for page in doc.get("pages") or []:
        if not isinstance(page, dict):
            continue
        for panel in page.get("panels") or []:
            if not isinstance(panel, dict):
                continue
            for layer in panel.get("layers") or []:
                if isinstance(layer, dict):
                    yield panel.get("id"), layer
        for layer in page.get("pageLayers") or []:
            if isinstance(layer, dict):
                yield "_page", layer


def _save_archive_page(args):
    doc = args.get("document")
    if not isinstance(doc, dict):
        return {"ok": False, "error": "ドキュメントが不正です。"}
    doc_id = doc.get("id")
    doc_dir = _manga_doc_dir(doc_id)
    if len(doc.get("pages") or []) != 1:
        return {"ok": False,
                "error": "アーカイブページは1ページのみ保存できます。"}
    if not doc_dir:
        return {"ok": False, "error": "ドキュメントIDが不正です。"}
    # Overwrite save (keim 2026-12-27): overwrite requires
    # the existing archive folder; a plain (new) save must
    # not collide with one.
    exists = os.path.isfile(os.path.join(doc_dir, "page.json"))
    if args.get("overwrite") and not exists:
        return {"ok": False,
                "error": "上書き先のアーカイブが見つかりません。"}
    if not args.get("overwrite") and exists:
        return {"ok": False,
                "error": "同じIDのアーカイブが既にあります。"}
    # Uploaded bytes keyed by (group, layer): dirty local assets
    # plus fallback blobs for vanished originals.
    uploads = {}
    for item in args.get("assets") or []:
        if not isinstance(item, dict):
            continue
        try:
            data = base64.b64decode(item.get("dataBase64") or "",
                                    validate=True)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "資産データが不正です。"}
        if len(data) > MAX_IMAGE_BYTES:
            return {"ok": False, "error": "資産が大きすぎます。"}
        uploads[(item.get("panelId"), item.get("layerId"),
                 item.get("stampPatternId"))] = data
    composites = {}
    for item in args.get("composites") or []:
        if isinstance(item, dict) and item.get("dataBase64"):
            try:
                composites[item.get("panelId")] = base64.b64decode(
                    item["dataBase64"], validate=True)
            except Exception:  # noqa: BLE001
                pass
    struct = json.loads(json.dumps(doc))
    referenced = {}  # group -> set of file names kept
    copied, uploaded, missing = [], [], []
    stamp_files = []  # materialized stamp copies (keim 2026-12-28)
    with _DB_LOCK:
        conn = _db()
        try:
            # First pass: resolve every image layer to a relative
            # file, collecting what must be copied / uploaded.
            plan = []  # (dest_path, source_path|None, bytes|None)
            # Every panel group folder survives the orphan sweep
            # even with no image layers (its composite cache may
            # live there); composite.png itself is always kept.
            for page in struct.get("pages") or []:
                if not isinstance(page, dict):
                    continue
                for panel in page.get("panels") or []:
                    pid = (panel or {}).get("id")
                    if isinstance(pid, str) and _MANGA_ID_RE.match(pid):
                        referenced.setdefault(pid, set())
                if page.get("pageLayers"):
                    referenced.setdefault("_page", set())
            for group, layer in _manga_layers(struct):
                if layer.get("kind") == "stamp":
                    # Multi-stamp archive copy (keim
                    # 2026-12-28): the layer's whole stamp
                    # set is copied into the archive panel
                    # folder, each copy under a separate id
                    # (stamp-<layerId>-<n>), and placement /
                    # active ids are rewritten to the copies,
                    # so deleting a global files/stamps/
                    # pattern no longer breaks the page. A
                    # pattern already carrying an archive
                    # file keeps its id (already separate).
                    layer_id = layer.get("id")
                    patterns = layer.get("patterns")
                    if (not isinstance(group, str)
                            or (group != "_page"
                                and not _MANGA_ID_RE.match(group))
                            or not isinstance(layer_id, str)
                            or not _MANGA_ID_RE.match(layer_id)
                            or not isinstance(patterns, list)):
                        return {"ok": False,
                                "error": "コマ／レイヤーIDが不正です。"}
                    id_map = {}
                    layer_missing = False
                    for idx, pat in enumerate(patterns):
                        if not isinstance(pat, dict):
                            return {"ok": False,
                                    "error": "資産参照が不正です。"}
                        pattern_id = pat.get("id")
                        if (not isinstance(pattern_id, str)
                                or not _MANGA_ID_RE.match(pattern_id)):
                            return {"ok": False,
                                    "error": "コマ／レイヤーIDが不正です。"}
                        pattern_file = pat.get("file")
                        if pattern_file:
                            if not isinstance(pattern_file, str) \
                                    or not _MANGA_STAMP_FILE_RE.match(
                                        pattern_file):
                                return {"ok": False,
                                        "error": "資産参照が不正です。"}
                            name = pattern_file
                            new_id = pattern_id
                        else:
                            name = f"stamp-{layer_id}-{idx}.png"
                            new_id = name[:-4]
                        dest = os.path.join(doc_dir, group, name)
                        blob = uploads.get(
                            (group, layer_id, pattern_id))
                        if blob is not None:
                            plan.append((dest, None, blob))
                            uploaded.append(layer_id)
                        elif pattern_file:
                            # The copy may sit in this panel
                            # folder (overwrite) or another
                            # panel folder of the same archive.
                            found = None
                            own = os.path.join(
                                doc_dir, group, pattern_file)
                            if os.path.isfile(own):
                                found = own
                            elif os.path.isdir(doc_dir):
                                for entry in sorted(
                                        os.listdir(doc_dir)):
                                    cand = os.path.join(
                                        doc_dir, entry, pattern_file)
                                    if os.path.isfile(cand):
                                        found = cand
                                        break
                            if found:
                                plan.append((dest, found, None))
                                copied.append(layer_id)
                            else:
                                # Fresh archive folder (別名で
                                # 保存): the client uploads the
                                # copy bytes on the missing
                                # roundtrip.
                                missing.append({
                                    "panelId": group,
                                    "layerId": layer_id,
                                    "ref": pattern_id})
                                layer_missing = True
                                continue
                        else:
                            # Bundled defaults seed on first
                            # list; a save may reach here first.
                            _seed_stamp_defaults()
                            global_key = _find_stamp_key(pattern_id)
                            global_path = (
                                _file_path(global_key)
                                if global_key else None)
                            if global_path and os.path.isfile(
                                    global_path):
                                plan.append(
                                    (dest, global_path, None))
                                copied.append(layer_id)
                            else:
                                missing.append({
                                    "panelId": group,
                                    "layerId": layer_id,
                                    "ref": pattern_id})
                                layer_missing = True
                                continue
                        id_map[pattern_id] = new_id
                        pat["id"] = new_id
                        pat["file"] = name
                        pat.pop("url", None)
                        referenced.setdefault(group, set()).add(name)
                        stamp_files.append({
                            "panelId": group,
                            "layerId": layer_id,
                            "patternId": pattern_id,
                            "newPatternId": new_id,
                            "file": name,
                            "url": _file_url(
                                f"pages/{doc_id}/{group}/{name}")})
                    if layer_missing:
                        continue
                    for pl in layer.get("placements") or []:
                        if isinstance(pl, dict) and \
                                pl.get("patternId") in id_map:
                            pl["patternId"] = id_map[pl["patternId"]]
                    if layer.get("activePatternId") in id_map:
                        layer["activePatternId"] = id_map[
                            layer["activePatternId"]]
                    continue
                if layer.get("kind") != "image":
                    continue
                layer_id = layer.get("id")
                if (not isinstance(group, str)
                        or (group != "_page"
                            and not _MANGA_ID_RE.match(group))
                        or not isinstance(layer_id, str)
                        or not _MANGA_ID_RE.match(layer_id)):
                    return {"ok": False,
                            "error": "コマ／レイヤーIDが不正です。"}
                source = layer.get("source") or {}
                stype = source.get("type")
                blob = uploads.get((group, layer_id, None))
                if stype == "server":
                    ref = source.get("ref")
                    original = _manga_original_path(conn, ref)
                    if original:
                        ext = os.path.splitext(original)[1].lower()
                        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                            ext = ".png"
                        name = f"layer-{layer_id}{ext}"
                        plan.append((os.path.join(doc_dir, group, name),
                                     original, None))
                        copied.append(layer_id)
                    elif blob is not None:
                        name = f"layer-{layer_id}.png"
                        plan.append((os.path.join(doc_dir, group, name),
                                     None, blob))
                        uploaded.append(layer_id)
                    else:
                        missing.append({"panelId": group,
                                        "layerId": layer_id,
                                        "ref": ref})
                        continue
                    layer["source"] = {"type": "file", "file": name,
                                       "sourceRef": ref}
                elif stype in ("local", "file"):
                    name = source.get("file") \
                        if stype == "file" else f"layer-{layer_id}.png"
                    if not isinstance(name, str) \
                            or not _MANGA_FILE_RE.match(name):
                        return {"ok": False,
                                "error": "資産参照が不正です。"}
                    dest = os.path.join(doc_dir, group, name)
                    if blob is not None:
                        plan.append((dest, None, blob))
                        uploaded.append(layer_id)
                    elif not os.path.isfile(dest):
                        missing.append({"panelId": group,
                                        "layerId": layer_id,
                                        "ref": source.get("sourceRef")})
                        continue
                    layer["source"] = {
                        "type": "file", "file": name,
                        "sourceRef": source.get("sourceRef")}
                else:
                    return {"ok": False,
                            "error": "レイヤー実体が不正です。"}
                referenced.setdefault(group, set()).add(
                    layer["source"]["file"])
            if missing:
                return {"ok": False, "error": "missingOriginals",
                        "missing": missing}
            # Assets first (each atomic), then page.json, so a
            # crash never leaves it pointing at unwritten files.
            for dest, original, blob in plan:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if blob is not None:
                    _atomic_write(dest, blob)
                elif os.path.realpath(original) != os.path.realpath(dest):
                    tmp = dest + ".tmp"
                    shutil.copyfile(original, tmp)
                    os.replace(tmp, dest)
            for group, blob in composites.items():
                if isinstance(group, str) and _MANGA_ID_RE.match(group):
                    _atomic_write(
                        os.path.join(doc_dir, group, "composite.png"),
                        blob)
                    referenced.setdefault(group, set()).add(
                        "composite.png")
            for key, name in (("thumbBase64", "thumb.jpg"),
                              ("displayBase64", "display.jpg")):
                if args.get(key):
                    try:
                        _atomic_write(
                            os.path.join(doc_dir, name),
                            base64.b64decode(args[key],
                                             validate=True))
                    except Exception:  # noqa: BLE001 - optional
                        pass
            _atomic_write(
                os.path.join(doc_dir, "page.json"),
                json.dumps(struct, ensure_ascii=False).encode("utf-8"))
            # Orphan sweep: layer files / group folders the new
            # page.json no longer references.
            if os.path.isdir(doc_dir):
                for entry in os.listdir(doc_dir):
                    group_dir = os.path.join(doc_dir, entry)
                    if not os.path.isdir(group_dir):
                        continue
                    keep = referenced.get(entry)
                    if keep is None:
                        shutil.rmtree(group_dir, ignore_errors=True)
                        continue
                    for name in os.listdir(group_dir):
                        if (name.startswith("layer-")
                                or name.startswith("stamp-")) \
                                and name not in keep:
                            try:
                                os.remove(os.path.join(group_dir, name))
                            except OSError:
                                pass
            updated = _now_iso()
        finally:
            conn.close()
    # A new archive page numbered by the save index (image
    # archive / process archive / manga page archive, keim
    # 2026-12-27) records the consumed index server-side, so
    # a reload does not reissue it. Overwrite keeps the old
    # counter and must not move the stored index backwards.
    if not args.get("overwrite"):
        counter = (doc.get("archive") or {}).get("counter")
        if isinstance(counter, int) and not isinstance(counter, bool) \
                and counter >= 0:
            _store_save_index(counter)
    return {"ok": True, "docId": doc_id, "pageId": doc_id,
            "savedAt": updated,
            "copied": copied, "uploaded": uploaded,
            "stampFiles": stamp_files}


def _act_save_archive_page(args):
    return _save_archive_page(args)



def _load_archive_page(args):
    doc_id = args.get("id")
    doc_dir = _manga_doc_dir(doc_id)
    if not doc_dir:
        return {"ok": False, "error": "ページIDが不正です。"}
    struct_path = os.path.join(doc_dir, "page.json")
    if not os.path.isfile(struct_path):
        return {"ok": False, "error": "アーカイブページが見つかりません。"}
    with open(struct_path, encoding="utf-8") as f:
        struct = json.load(f)
    # Display URLs for materialized file layers (response only;
    # page.json itself keeps bare relative file names).
    for group, layer in _manga_layers(struct):
        source = layer.get("source") or {}
        if layer.get("kind") == "image" and source.get("type") == "file" \
                and isinstance(source.get("file"), str) \
                and _MANGA_FILE_RE.match(source["file"]):
            source["imageUrl"] = _file_url(
                f"pages/{doc_id}/{group}/{source['file']}")
        if layer.get("kind") == "stamp":
            for pat in layer.get("patterns") or []:
                if isinstance(pat, dict) \
                        and isinstance(pat.get("file"), str) \
                        and _MANGA_STAMP_FILE_RE.match(pat["file"]):
                    pat["url"] = _file_url(
                        f"pages/{doc_id}/{group}/{pat['file']}")
    composites = []
    for page in struct.get("pages") or []:
        for panel in (page or {}).get("panels") or []:
            pid = (panel or {}).get("id")
            if isinstance(pid, str) and _MANGA_ID_RE.match(pid) and \
                    os.path.isfile(os.path.join(
                        doc_dir, pid, "composite.png")):
                composites.append({
                    "panelId": pid,
                    "url": _file_url(
                        f"pages/{doc_id}/{pid}/composite.png"),
                    "version": panel.get("contentVersion"),
                })
    return {"ok": True, "document": struct, "composites": composites}


def _act_load_archive_page(args):
    return _load_archive_page(args)


def _delete_archive_page(doc_id):
    doc_dir = _manga_doc_dir(doc_id)
    if not doc_dir or not os.path.isdir(doc_dir):
        return False
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    dest = os.path.join(_trash_dir(), f"page-{doc_id}-{stamp}")
    os.makedirs(_trash_dir(), exist_ok=True)
    if os.path.exists(dest):
        dest = dest + "-" + str(int(time.time() * 1000) % 100000)
    shutil.move(doc_dir, dest)
    return True



def _act_delete_archive_pages(args):
    deleted = 0
    for page_id in args.get("ids") or []:
        if _delete_archive_page(page_id):
            deleted += 1
    return {"ok": True, "deleted": deleted}


def _act_list_archive_pages(args):
    """Archive = standalone manga pages (keim 2026-12-22).
    The folders are the truth; scan files/pages/*/page.json."""
    items = []
    root = _pages_root()
    if os.path.isdir(root):
        for entry in sorted(os.listdir(root)):
            page_path = os.path.join(root, entry, "page.json")
            if not _MANGA_ID_RE.match(entry) \
                    or not os.path.isfile(page_path):
                continue
            try:
                with open(page_path, encoding="utf-8") as f:
                    doc = json.load(f)
            except (OSError, ValueError):
                continue
            page = (doc.get("pages") or [{}])[0] or {}
            archive = doc.get("archive") or {}
            params = archive.get("params") or {}
            thumb = os.path.join(root, entry, "thumb.jpg")
            display = os.path.join(root, entry, "display.jpg")
            items.append({
                "id": entry,
                "name": str(doc.get("title") or entry),
                "title": str(doc.get("title") or entry),
                "width": page.get("width"),
                "height": page.get("height"),
                "thumbUrl": _file_url(f"pages/{entry}/thumb.jpg")
                if os.path.isfile(thumb) else None,
                "displayUrl": _file_url(f"pages/{entry}/display.jpg")
                if os.path.isfile(display) else None,
                "imageUrl": _file_url(f"pages/{entry}/display.jpg")
                if os.path.isfile(display) else None,
                "createdAt": archive.get("createdAt"),
                "updatedAt": doc.get("updatedAt"),
                "counter": archive.get("counter"),
                "seed": archive.get("seed"),
                "sourceKind": archive.get("sourceKind"),
                "sourceId": archive.get("sourceId"),
                "prompt": params.get("prompt"),
                "generationPrompt": params.get("generationPrompt"),
                # sourceKind "page" (manga page archive, keim
                # 2026-12-27) shows "page" in the model column.
                "model": "page"
                if archive.get("sourceKind") == "page"
                else params.get("model"),
            })
    items.sort(key=lambda it: str(it.get("updatedAt") or ""),
               reverse=True)
    return {"items": items}


def _act_archive_image(args):
    """Archive one job / upload image as a standalone manga
    page (keim 2026-12-22): page folder + page.json holding
    one frameless full-page panel whose single image layer
    references the original (materialized by server-side
    copy, no upload). display.jpg / thumb.jpg are the whole
    composite (= the image itself here)."""
    source_kind = args.get("sourceKind")
    if source_kind == "job":
        row = _get_job(int(args.get("jobId") or 0))
        if (not row or row["kind"] != "generate"
                or row["status"] != "completed"
                or not row["image_key"]):
            return _save_image_response_fail(
                "アーカイブできる生成結果が見つかりませんでした。")
        if row["result_seed"] is None and not _job_flags(row)[0]:
            return _save_image_response_fail(
                "シードが記録されていない生成はアーカイブできません。")
        seed = row["result_seed"]
        if seed is None:
            seed = row["id"]
        image_key = row["image_key"]
        source_id = row["id"]
        edited, has_mask = _job_flags(row)
        params = _params_snapshot(row, edited=edited,
                                  has_mask=has_mask)
    elif source_kind == "upload":
        row = _get_upload(int(args.get("uploadId") or 0))
        if not row:
            return _save_image_response_fail(
                "アーカイブできるアップロード画像が見つかりませんでした。")
        seed = row["result_seed"]
        if seed is None:
            seed = 0
        image_key = row["image_key"]
        source_id = row["id"]
        params = _params_snapshot(row)
    else:
        return _save_image_response_fail(
            "アーカイブ元の画像が指定されていません。")
    data = _read_file(image_key)
    if data is None:
        return _save_image_response_fail(
            "元画像ファイルを読み取れませんでした。")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
    except Exception:  # noqa: BLE001
        return _save_image_response_fail(
            "元画像ファイルを読み取れませんでした。")
    counter = _index_from_args(args)
    name = f"{counter}-{seed}"
    page_id = f"page-{name}"
    if os.path.isdir(os.path.join(_pages_root(), page_id)):
        page_id = page_id + "-" + str(int(time.time() * 1000) % 1000000)
    now_ms = int(time.time() * 1000)
    doc = {
        # Version 0 = manga JSON under development, no
        # backward compatibility (keim 2026-12-26).
        "version": 0,
        "id": page_id,
        "title": name,
        "storage": "page",
        "archive": {
            "counter": counter, "seed": seed,
            "sourceKind": source_kind, "sourceId": source_id,
            "params": params, "createdAt": _now_iso(),
        },
        "pages": [{
            "id": "page-1",
            "width": width, "height": height,
            "direction": "rtl",
            "panels": [{
                "id": "panel-1",
                "frame": {
                    "points": [
                        {"x": 0, "y": 0}, {"x": width, "y": 0},
                        {"x": width, "y": height},
                        {"x": 0, "y": height}],
                    "style": "frameless",
                },
                # Derivable/default values omitted (keim
                # 2026-12-26 shorthand); the client expands
                # defaults back in on load.
                "layers": [{
                    "id": "layer-1", "name": "画像",
                    "contentVersion": 1, "kind": "image",
                    "source": {"type": "server", "ref": {
                        "kind": source_kind, "id": source_id},
                        "imageUrl": _file_url(image_key)},
                    "naturalWidth": width,
                    "naturalHeight": height,
                    "affine": {"a": 1, "b": 0, "c": 0, "d": 1,
                               "e": 0, "f": 0},
                }],
                "contentVersion": 1,
            }],
            "pageLayers": [],
        }],
        "updatedAt": now_ms,
    }
    display = _make_display_jpeg(data)
    thumb = _make_display_jpeg(data, max_px=128, quality=80)
    res = _save_archive_page({
        "document": doc, "assets": [],
        "composites": [{
            "panelId": "panel-1",
            "dataBase64": base64.b64encode(data).decode("ascii"),
        }] if data.startswith(PNG_SIG) else [],
        "displayBase64": base64.b64encode(display).decode("ascii")
        if display else None,
        "thumbBase64": base64.b64encode(thumb).decode("ascii")
        if thumb else None,
    })
    if not res.get("ok"):
        return _save_image_response_fail(
            res.get("error") or "アーカイブできませんでした。")
    _store_save_index(counter)
    return {"ok": True, "error": None, "name": name,
            "counter": counter, "seed": seed, "pageId": page_id}


# Stamp patterns (keim 2026-12-28): white single-color
# alpha PNGs kept server-side under files/stamps/, with
# one level of folders (keim 2026-12-29):
# files/stamps/<folder>/<id>.png, root files directly
# under files/stamps/. The pattern id is the basename and
# does not change when a pattern moves between folders,
# so layer references survive a move; the folder rides on
# the list view only.
# uploads (alpha PNG, grayscale PNG/JPG) are converted
# to that stored form on upload. The
# five bundled defaults (extension stamps/ folder) are
# seeded there on first list; uploads add more. A stamp
# layer records the pattern id, and at archive save the
# PNG is copied into the archive folder (patternFile,
# keim 2026-12-28); both are served through the ordinary
# files route.
_STAMP_DEFAULTS = [
    "star", "circle", "flower", "note", "sparkle",
]
# Defaults dropped from the bundled set (keim 2026-12-29):
# already-seeded copies are removed on list so they leave
# the default set in existing installs too. Upload ids are
# upload-* shaped, so these names can only be seeded copies.
_STAMP_REMOVED_DEFAULTS = ["heart", "square", "triangle", "arrow"]


def _stamp_folder_name(raw):
    """Validate a stamp folder name (keim 2026-12-29): one
    level only. "" is the root; anything else is a single
    directory name (Japanese allowed, no separators or
    leading dot). Returns the name, or None when invalid."""
    if raw is None:
        return ""
    name = str(raw).strip()
    if not name:
        return ""
    if len(name) > 64 or name.startswith("."):
        return None
    if any(c in name for c in '/\\:*?"<>|') or any(
            ord(c) < 32 for c in name):
        return None
    return name


def _stamp_key(pattern_id, folder):
    return (f"stamps/{folder}/{pattern_id}.png" if folder
            else f"stamps/{pattern_id}.png")


def _stamp_folders():
    """Folder names under files/stamps/ (one level, sorted;
    empty folders included)."""
    stamps_dir = _file_path("stamps")
    if not stamps_dir or not os.path.isdir(stamps_dir):
        return []
    return sorted(
        fn for fn in os.listdir(stamps_dir)
        if not fn.startswith(".")
        and os.path.isdir(os.path.join(stamps_dir, fn)))


def _find_stamp_key(pattern_id):
    """The files/ key of a global pattern, root first, then
    folders in name order; None when absent."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}",
                        pattern_id or ""):
        return None
    for folder in [""] + _stamp_folders():
        key = _stamp_key(pattern_id, folder)
        path = _file_path(key)
        if path and os.path.isfile(path):
            return key
    return None


def _stamp_pattern_view(pattern_id, folder, path):
    width = height = 256
    try:
        from PIL import Image

        with Image.open(path) as img:
            width, height = img.size
    except Exception:  # noqa: BLE001 - dimensions best-effort
        pass
    return {
        "id": pattern_id,
        "name": pattern_id,
        "folder": folder,
        "imageUrl": _file_url(_stamp_key(pattern_id, folder)),
        "width": width,
        "height": height,
    }


def _seed_stamp_defaults():
    root = _STATE.get("root")
    if not root:
        return
    # Seed only once (keim 2026-12-28): after the list pane
    # gained stamp management, a deleted bundled default
    # must stay deleted instead of resurrecting on the next
    # list. The marker records that seeding already ran.
    # An existing install (some defaults present, no marker)
    # only gains the marker, preserving earlier deletions.
    for name in _STAMP_REMOVED_DEFAULTS:
        path = _file_path(f"stamps/{name}.png")
        if path and os.path.isfile(path):
            os.remove(path)
    marker = _file_path("stamps/.seeded")
    if marker and os.path.isfile(marker):
        return
    existing = any(
        (lambda d: d and os.path.isfile(d))(
            _file_path(f"stamps/{name}.png"))
        for name in _STAMP_DEFAULTS)
    if not existing:
        src_dir = os.path.join(root, "stamps")
        for name in _STAMP_DEFAULTS:
            key = f"stamps/{name}.png"
            dest = _file_path(key)
            if dest and not os.path.isfile(dest):
                src = os.path.join(src_dir, f"{name}.png")
                if os.path.isfile(src):
                    with open(src, "rb") as f:
                        _write_file(key, f.read())
    _write_file("stamps/.seeded", b"1")


def _act_list_stamp_patterns(args):
    _seed_stamp_defaults()
    folders = _stamp_folders()
    patterns = []
    for folder in [""] + folders:
        stamps_dir = _file_path(
            f"stamps/{folder}" if folder else "stamps")
        ids = []
        if stamps_dir and os.path.isdir(stamps_dir):
            ids = [
                fn[:-4] for fn in os.listdir(stamps_dir)
                if fn.endswith(".png")
                and os.path.isfile(os.path.join(stamps_dir, fn))
            ]
        # Defaults first in their fixed order, then uploads
        # by name (upload ids carry a timestamp, so name
        # order is chronological).
        ordered = [n for n in _STAMP_DEFAULTS if n in ids]
        ordered += sorted(
            n for n in ids if n not in _STAMP_DEFAULTS)
        patterns += [
            _stamp_pattern_view(
                n, folder, _file_path(_stamp_key(n, folder)))
            for n in ordered
        ]
    return {"patterns": patterns, "folders": folders}


def _convert_stamp_pattern(data):
    """Normalize an uploaded stamp pattern (keim 2026-12-28)
    to the stored form: a white single-color RGBA PNG whose
    alpha carries the figure, so tinting is a plain multiply
    of the stamp color over white.

    - An image with effective alpha (some pixel below 255)
      keeps its alpha; the RGB is whitened.
    - An image without effective alpha (grayscale/color PNG
      or JPEG) maps luminance to alpha inverted: black is
      opaque, white is transparent, mid gray is translucent
      -- the white-ground black-figure source form.
    Returns PNG bytes, or None when undecodable."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img.load()
            alpha = None
            if img.mode in ("RGBA", "LA") or (
                    img.mode == "P" and "transparency" in img.info):
                channel = img.convert("RGBA").getchannel("A")
                if channel.getextrema()[0] < 255:
                    alpha = channel
            if alpha is None:
                alpha = img.convert("L").point(
                    lambda v: 255 - v)
            out = Image.new("RGBA", img.size, (255, 255, 255, 0))
            out.putalpha(alpha)
            buf = io.BytesIO()
            out.save(buf, format="PNG")
            return buf.getvalue()
    except Exception:  # noqa: BLE001 - undecodable upload
        return None


def _act_upload_stamp_pattern(args):
    def fail(error):
        return {"ok": False, "error": error, "pattern": None}

    data = _decode_base64_image(args.get("dataBase64"))
    if data is None or not (
            data.startswith(PNG_SIG)
            or data.startswith(JPEG_SIG)):
        return fail(
            "スタンプパターンはPNGかJPGで指定してください。")
    if len(data) > 5 * 1024 * 1024:
        return fail("画像が大きすぎます（5 MB まで）。")
    converted = _convert_stamp_pattern(data)
    if converted is None:
        return fail("スタンプパターンを読み取れませんでした。")
    # Upload into the folder being shown (keim 2026-12-29).
    folder = _stamp_folder_name(args.get("folder"))
    if folder is None:
        return fail("フォルダ名が不正です。")
    _seed_stamp_defaults()
    stamp = format(int(time.time() * 1000), "x")
    suffix = hashlib.sha1(converted).hexdigest()[:6]
    pattern_id = f"upload-{stamp}-{suffix}"
    path = _write_file(_stamp_key(pattern_id, folder), converted)
    return {"ok": True, "error": None,
            "pattern": _stamp_pattern_view(
                pattern_id, folder, path)}


def _act_delete_stamp_patterns(args):
    """Move stamp patterns to the trash (keim 2026-12-28),
    like jobs/uploads: restore from the trash list puts the
    PNG back under files/stamps/, so a manga page that
    references the pattern works again after a restore."""
    _seed_stamp_defaults()
    deleted = 0
    with _DB_LOCK:
        conn = _db()
        try:
            for raw in args.get("ids") or []:
                pattern_id = str(raw)
                # The trash payload records the full key, so
                # a restore puts the pattern back into the
                # folder it was deleted from.
                key = _find_stamp_key(pattern_id)
                if not key:
                    continue
                _move_to_trash(
                    conn, "stamp", {"id": pattern_id},
                    f"{pattern_id}.png", None, [key])
                deleted += 1
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "deleted": deleted}


def _act_move_stamp_patterns(args):
    """Move stamp patterns into a folder (keim 2026-12-29):
    folder "" is the root, a new name creates the folder.
    The pattern id (basename) is unchanged, so layers
    referencing it keep working."""
    folder = _stamp_folder_name(args.get("folder"))
    if folder is None:
        return {"ok": False, "error": "フォルダ名が不正です。",
                "moved": 0, "folder": ""}
    _seed_stamp_defaults()
    dest_dir = _file_path(f"stamps/{folder}" if folder else "stamps")
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)
    moved = 0
    for raw in args.get("ids") or []:
        pattern_id = str(raw)
        key = _find_stamp_key(pattern_id)
        if not key:
            continue
        dest_key = _stamp_key(pattern_id, folder)
        if key == dest_key:
            continue
        src = _file_path(key)
        dest = _file_path(dest_key)
        if not src or not dest or os.path.isfile(dest):
            continue
        try:
            os.replace(src, dest)
            moved += 1
        except OSError:
            pass
    return {"ok": True, "error": None,
            "moved": moved, "folder": folder}


def _act_rename_stamp_folder(args):
    """Rename a stamp folder (keim 2026-12-29). Pattern ids
    (basenames) are unchanged, so layer references survive;
    only the folder part of their URLs changes."""
    folder = _stamp_folder_name(args.get("folder"))
    new_name = _stamp_folder_name(args.get("newName"))
    if not folder or not new_name:
        return {"ok": False, "error": "フォルダ名が不正です。",
                "folder": folder or ""}
    if folder == new_name:
        return {"ok": True, "error": None, "folder": new_name}
    src = _file_path(f"stamps/{folder}")
    dest = _file_path(f"stamps/{new_name}")
    if not src or not os.path.isdir(src):
        return {"ok": False, "error": "フォルダが見つかりません。",
                "folder": folder}
    if not dest or os.path.exists(dest):
        return {"ok": False,
                "error": "同名のフォルダが既にあります。",
                "folder": folder}
    try:
        os.rename(src, dest)
    except OSError:
        return {"ok": False, "error": "改名できませんでした。",
                "folder": folder}
    return {"ok": True, "error": None, "folder": new_name}



# Fonts (keim 2026-12-28): font files kept server-side
# under files/fonts/, managed from the settings pane's
# フォント tab (list / URL import / upload / uninstall),
# like stamp patterns. The family name comes from the
# font's own name table (TTF/OTF/WOFF; WOFF2 falls back
# to the CSS family or the file name). Import accepts a
# direct font-file URL or a Google Fonts CSS URL; a CSS
# with unicode-range subsets is re-fetched with a legacy
# UA so Google serves one whole TTF instead of many
# woff2 subsets.
_FONT_MAGICS = [
    (b"\x00\x01\x00\x00", "ttf"), (b"true", "ttf"),
    (b"OTTO", "otf"), (b"wOFF", "woff"), (b"wOF2", "woff2"),
    (b"ttcf", "ttc"),
]
_FONT_MAX_BYTES = 50 * 1024 * 1024


def _font_ext(data):
    for magic, ext in _FONT_MAGICS:
        if data.startswith(magic):
            return ext
    return None


def _font_name_table(data):
    """Raw name-table bytes from TTF/OTF/TTC/WOFF data."""
    try:
        import struct

        base = 0
        if data.startswith(b"ttcf"):
            base = struct.unpack(">I", data[12:16])[0]
        if data.startswith(b"wOFF"):
            num = struct.unpack(">H", data[12:14])[0]
            for i in range(num):
                off = 44 + i * 20
                tag = data[off:off + 4]
                if tag != b"name":
                    continue
                toff, clen, olen = struct.unpack(
                    ">III", data[off + 4:off + 16])
                raw = data[toff:toff + clen]
                return raw if clen == olen else zlib.decompress(raw)
            return None
        num = struct.unpack(">H", data[base + 4:base + 6])[0]
        for i in range(num):
            off = base + 12 + i * 16
            if data[off:off + 4] != b"name":
                continue
            toff, tlen = struct.unpack(">II", data[off + 8:off + 16])
            return data[toff:toff + tlen]
    except Exception:  # noqa: BLE001 - name is best-effort
        pass
    return None


def _font_family_name(data, fallback=None):
    """Family name from the name table: typographic family
    (16) over family (1), Japanese over English records."""
    table = _font_name_table(data)
    if table:
        try:
            import struct

            count, storage = struct.unpack(">HH", table[2:6])
            best = None  # (score, text)
            for i in range(count):
                off = 6 + i * 12
                platform, _enc, lang, nid, length, noff = \
                    struct.unpack(">HHHHHH", table[off:off + 12])
                if nid not in (1, 16):
                    continue
                raw = table[storage + noff:storage + noff + length]
                try:
                    text = raw.decode(
                        "utf-16-be" if platform in (0, 3)
                        else "mac-roman").strip()
                except Exception:  # noqa: BLE001
                    continue
                if not text:
                    continue
                score = (0 if nid == 16 else 2) + \
                    (0 if lang == 0x411 else
                     1 if lang in (0x409, 0) else 3)
                if best is None or score < best[0]:
                    best = (score, text)
            if best:
                return best[1]
        except Exception:  # noqa: BLE001 - name best-effort
            pass
    return fallback


def _font_view(file_name, path):
    size = os.path.getsize(path) if path and os.path.isfile(path) else 0
    name = None
    try:
        with open(path, "rb") as f:
            name = _font_family_name(f.read())
    except Exception:  # noqa: BLE001
        pass
    stem = file_name.rsplit(".", 1)[0]
    return {
        "id": stem,
        "name": name or stem,
        "fileName": file_name,
        "size": size,
        "fontUrl": _file_url(f"fonts/{file_name}"),
    }


def _store_font(data, fallback_name=None):
    ext = _font_ext(data)
    if not ext:
        return None, "フォントファイル（TTF/OTF/WOFF/WOFF2）ではありません。"
    if len(data) > _FONT_MAX_BYTES:
        return None, "フォントが大きすぎます（50 MB まで）。"
    family = _font_family_name(data, fallback_name)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", family or "").strip("-").lower()
    suffix = hashlib.sha1(data).hexdigest()[:6]
    file_name = f"{slug or 'font'}-{suffix}.{ext}"
    path = _write_file(f"fonts/{file_name}", data)
    view = _font_view(file_name, path)
    if family:
        view["name"] = family
    return view, None


def _act_list_fonts(args):
    fonts_dir = _file_path("fonts")
    views = []
    if fonts_dir and os.path.isdir(fonts_dir):
        for fn in sorted(os.listdir(fonts_dir)):
            if fn.rsplit(".", 1)[-1].lower() in \
                    ("ttf", "otf", "woff", "woff2", "ttc"):
                views.append(_font_view(fn, os.path.join(fonts_dir, fn)))
    views.sort(key=lambda v: v["name"].lower())
    return {"fonts": views}


def _act_upload_font(args):
    data = _decode_base64_image(args.get("dataBase64"))
    if data is None:
        return {"ok": False, "error": "フォントを読み取れませんでした。",
                "font": None}
    fallback = os.path.splitext(
        os.path.basename(str(args.get("fileName") or "")))[0] or None
    view, error = _store_font(data, fallback)
    return {"ok": view is not None, "error": error, "font": view}


def _fetch_url(url, legacy_ua=False):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/4.0" if legacy_ua else
        "Mozilla/5.0 (compatible; MobilePlus/1.0)",
    })
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read(_FONT_MAX_BYTES + 1), \
            res.headers.get_content_type()


def _act_import_font_url(args):
    def fail(error):
        return {"ok": False, "error": error, "font": None}

    url = str(args.get("url") or "").strip()
    if not re.match(r"https?://", url):
        return fail("フォントのURLを指定してください。")
    try:
        data, ctype = _fetch_url(url)
    except Exception as e:  # noqa: BLE001 - report to client
        return fail(f"ダウンロードに失敗しました: {e}")
    if _font_ext(data):
        fallback = os.path.splitext(
            os.path.basename(url.split("?")[0]))[0] or None
        view, error = _store_font(data, fallback)
        return {"ok": view is not None, "error": error, "font": view}
    # Google Fonts CSS: family + src urls. Subset CSS
    # (unicode-range, many woff2) is re-fetched with a
    # legacy UA to get one whole TTF.
    css = data.decode("utf-8", "replace")
    family_m = re.search(r"font-family:\s*'([^']+)'", css)
    family = family_m.group(1) if family_m else None
    if "unicode-range" in css:
        try:
            data, _ = _fetch_url(url, legacy_ua=True)
            css = data.decode("utf-8", "replace")
            family_m = re.search(r"font-family:\s*'([^']+)'", css)
            family = family_m.group(1) if family_m else family
        except Exception:  # noqa: BLE001 - fall through
            pass
    srcs = re.findall(r"url\((https?://[^)]+)\)", css)
    if not srcs:
        return fail("URLからフォントを取得できませんでした。")
    try:
        data, _ = _fetch_url(srcs[0])
    except Exception as e:  # noqa: BLE001
        return fail(f"ダウンロードに失敗しました: {e}")
    view, error = _store_font(data, family)
    return {"ok": view is not None, "error": error, "font": view}


def _act_delete_font(args):
    """Uninstall: delete the file outright, like model
    files (keim 2026-12-28)."""
    file_name = os.path.basename(str(args.get("fileName") or ""))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,191}", file_name):
        return {"ok": False, "error": "フォント名が不正です。"}
    path = _file_path(f"fonts/{file_name}")
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "フォントが見つかりません。"}
    os.remove(path)
    return {"ok": True, "error": None}


ACTIONS = {
    "getWordDictionary": _act_get_word_dictionary,
    "getTextSnippets": _act_get_text_snippets,
    "saveTextSnippets": _act_save_text_snippets,
    "getWorkspaceState": _act_get_workspace_state,
    "getSdList": _act_get_sd_list,
    "refreshSdLists": _act_refresh_sd_lists,
    "controlServer": _act_control_server,
    "setSaveIndex": _act_set_save_index,
    "saveSettings": _act_save_settings,
    "savePrompt": _act_save_prompt,
    "getColorPalette": _act_get_color_palette,
    "saveColorPalette": _act_save_color_palette,
    "listJobs": _act_list_jobs,
    "uploadEditorImage": _act_upload_editor_image,
    "listUploadImages": _act_list_upload_images,
    "deleteUploadImage": _act_delete_upload_image,
    "createJob": _act_create_job,
    "removeBackground": _act_remove_background,
    "estimateDepth": _act_estimate_depth,
    "lamaInpaint": _act_lama_inpaint,
    "detectFaces": _act_detect_faces,
    "sdInpaint": _act_sd_inpaint,
    "releaseAuxWorker": _act_release_aux_worker,
    "createEditedJob": _act_create_edited_job,
    "pollGenerationJob": _act_poll_generation_job,
    "deleteJobs": _act_delete_jobs,
    "archiveImage": _act_archive_image,
    "listArchivePages": _act_list_archive_pages,
    "loadArchivePage": _act_load_archive_page,
    "saveArchivePage": _act_save_archive_page,
    "deleteArchivePages": _act_delete_archive_pages,
    "recordDownload": _act_record_download,
    "listDownloaded": _act_list_downloaded,
    "deleteDownloaded": _act_delete_downloaded,
    "listTrash": _act_list_trash,
    "restoreTrash": _act_restore_trash,
    "deleteTrash": _act_delete_trash,
    "setRetention": _act_set_retention,
    "ackAutoDeleted": _act_ack_auto_deleted,
    "listPromptHistory": _act_list_prompt_history,
    "deletePromptHistory": _act_delete_prompt_history,
    "setPromptHistoryCap": _act_set_prompt_history_cap,
    "listModelFiles": _act_list_model_files,
    "deleteModelFile": _act_delete_model_file,
    "setCivitaiApiKey": _act_set_civitai_api_key,
    "civitaiVersions": _act_civitai_versions,
    "startCivitaiImport": _act_start_civitai_import,
    "listStampPatterns": _act_list_stamp_patterns,
    "uploadStampPattern": _act_upload_stamp_pattern,
    "deleteStampPatterns": _act_delete_stamp_patterns,
    "moveStampPatterns": _act_move_stamp_patterns,
    "renameStampFolder": _act_rename_stamp_folder,
    "listFonts": _act_list_fonts,
    "uploadFont": _act_upload_font,
    "importFontUrl": _act_import_font_url,
    "deleteFont": _act_delete_font,
}


def register_workbench(app, extension_root, config=None):
    """Register the actions endpoint and the file route on the app.
    Must be called BEFORE the /mobileplus StaticFiles mount so these
    routes win over the mount.

    Works on both Forge's FastAPI app and a plain Starlette app
    (the standalone entry point): only Starlette primitives are
    used, and routes go through app.router.add_route so no
    FastAPI parameter injection is involved. `config` overrides
    _CONFIG keys (mode / sdapi_base / data_dir / model_dirs /
    features); the extension passes nothing and keeps the
    defaults."""
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import FileResponse, JSONResponse

    if config:
        for key, value in config.items():
            if key == "features" and isinstance(value, dict):
                _CONFIG["features"].update(value)
            else:
                _CONFIG[key] = value
    _STATE["root"] = extension_root
    _STATE["data_dir"] = _CONFIG.get("data_dir") or os.path.join(
        extension_root, "workbench-data")
    _STATE["db_path"] = os.path.join(_STATE["data_dir"], "workbench.db")
    os.makedirs(_STATE["data_dir"], exist_ok=True)
    _init_db()
    _cleanup_downloaded()
    _cleanup_trash()

    async def workbench_api(request):
        action = request.path_params["action"]
        try:
            args = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "invalid JSON body"},
                                status_code=400)
        if not isinstance(args, dict):
            return JSONResponse({"error": "invalid JSON body"},
                                status_code=400)
        _REQUEST_META.set({
            "client": request.client.host if request.client else None,
            "headers": {k.lower(): v
                        for k, v in request.headers.items()},
        })
        handler = ACTIONS.get(action)
        if handler is None:
            return JSONResponse(
                {"error": f"unknown action: {action}"}, status_code=404)
        try:
            # The handlers are blocking (SQLite, file IO, and —
            # for pollGenerationJob — an HTTP read of the SD
            # API's progress endpoint). Running one directly on
            # the event loop deadlocks that read in extension
            # mode: the loop is busy waiting for a response only
            # it can serve. Dispatch in the threadpool.
            result = await run_in_threadpool(handler, args)
            # The client reads the result JSON directly; failures
            # are a non-2xx status with {"error": str} (below).
            return JSONResponse(result)
        except Exception as e:  # noqa: BLE001 - surfaced to the client
            return JSONResponse({"error": str(e)[:800]}, status_code=500)

    async def workbench_files(request):
        path = _file_path(request.path_params["key"])
        if not path or not os.path.isfile(path):
            return JSONResponse({"error": "not found"}, status_code=404)
        return FileResponse(path)

    app.router.add_route("/mobileplus/api/{action}",
                         workbench_api, methods=["POST"])
    app.router.add_route("/mobileplus/files/{key:path}",
                         workbench_files, methods=["GET"])

    print("[Mobile+] Workbench actions backend registered "
          f"({len(ACTIONS)} actions, mode: {_CONFIG.get('mode')}, "
          f"sdapi: {_sdapi_base()}, data: {_STATE['data_dir']})")
