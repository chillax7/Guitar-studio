#!/usr/bin/env python3
"""
GuitarStudio/server.py — loopback-only HTTP server exposing backing_track.py's
engine (separate / list / split-guitar / mix) to the browser frontend, plus
track listing, project persistence, and static file serving.

Rebuilt from scratch after the original server.py was lost in a backup
failure (see README.md / git log) — this is a new implementation guided by
prototype-spec.md's and ui-spec.md's engine-integration contract (there
JSON-RPC over stdio to a bundled process, for the native-app path that was
never actually built) adapted to plain REST/JSON over HTTP, since the
browser talks to this process directly and there's no subprocess boundary
to cross.

Run:
    python3 GuitarStudio/server.py [--port 8765]

Binds to 127.0.0.1 only. There is no authentication — do not expose this
port beyond localhost.
"""

import argparse
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
import backing_track as engine  # noqa: E402 (sys.path must be set up first)

GUITARSTUDIO_DIR = Path(__file__).resolve().parent
STATIC_DIR = GUITARSTUDIO_DIR / "static"
PROJECTS_DIR = GUITARSTUDIO_DIR / "projects"
MODELS_DIR = GUITARSTUDIO_DIR / "models"
NAM_DIR = MODELS_DIR / "nam"
IR_DIR = MODELS_DIR / "ir"
INPUT_DIR = PROJECT_ROOT / "input"
TABS_DIR = PROJECT_ROOT / "tabs"

PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
NAM_DIR.mkdir(parents=True, exist_ok=True)
IR_DIR.mkdir(parents=True, exist_ok=True)
INPUT_DIR.mkdir(parents=True, exist_ok=True)
TABS_DIR.mkdir(parents=True, exist_ok=True)

# Every place input/ needs to tell audio from non-audio (the Library
# listing, multi-stem zip extraction) — input/ now legitimately holds a
# non-audio file too (a staged .zip stem pack, pre-import), so svc_tracks
# needs this same allowlist to not list it as a broken track.
AUDIO_EXTS = {".wav", ".wave", ".mp3", ".flac", ".m4a", ".aiff", ".aif"}

SAFE_NAME_RE = re.compile(r"[\x00/]+")
DEFAULT_PORT = 8765

# Real user request: closing the browser tab/window should shut down this
# local server, rather than leaving it running invisibly until the user
# remembers to quit it themselves. The obvious approach — a periodic
# JS-side heartbeat the server watches for gaps in — was rejected: modern
# browsers (Chrome especially) throttle setInterval/setTimeout hard in
# BACKGROUNDED tabs (down to roughly once a minute after a few minutes) even
# though the tab is still genuinely open, which would false-positive-shutdown
# the server just from switching to another tab/app for a while — a very
# normal thing to do while practising with this open.
#
# Instead this counts open sessions and only arms a shutdown when that count
# hits zero: the client calls /api/session/open once on page load (JS
# `fetch`, keepalive) and /api/session/close from a `pagehide` listener via
# `navigator.sendBeacon` (guaranteed to still fire during an actual unload,
# unlike a normal fetch). Critically, `pagehide` fires on a REAL close or
# navigate-away — never merely on tab-switch/minimize/backgrounding (that's
# `visibilitychange`, deliberately not used here) — so a backgrounded-but-
# still-open tab never trips this at all, no throttling risk. A same-tab
# reload also fires pagehide, but the new page's own session/open call lands
# within the grace window below and cancels the pending shutdown, so
# refreshing never kills the server out from under you. Multiple tabs/
# windows open to the app are each their own session — the server only
# actually shuts down once every one of them has closed.
#
# Known limitation, accepted: a hard crash/force-quit of the browser (not a
# normal close) never fires `pagehide`, so that session is never marked
# closed and auto-shutdown never triggers for it — same as today's "runs
# until you stop it" behavior, just not improved by this feature. Not fixed
# further; the overwhelmingly common case (deliberately closing the tab) is
# what this targets.
AUTO_SHUTDOWN_GRACE_SECONDS = 4
_open_sessions = 0
_sessions_lock = threading.Lock()
_shutdown_timer = None
AUTO_SHUTDOWN_ENABLED = True  # set from --no-auto-shutdown in main(), read here at request time


def _cancel_shutdown_timer_locked() -> None:
    global _shutdown_timer
    if _shutdown_timer is not None:
        _shutdown_timer.cancel()
        _shutdown_timer = None


def _do_auto_shutdown() -> None:
    print("Guitar Studio: last browser tab/window closed — shutting down.")
    os._exit(0)  # a plain server.shutdown() would deadlock: this fires from
    # the timer's own thread, and shutdown() blocks until serve_forever's
    # loop (on the main thread) notices — fine normally, but not from inside
    # a background timer thread the main thread isn't polling for.


def svc_session_open() -> dict:
    global _open_sessions
    with _sessions_lock:
        _open_sessions += 1
        _cancel_shutdown_timer_locked()
    return {"ok": True}


def svc_session_close() -> dict:
    global _open_sessions, _shutdown_timer
    with _sessions_lock:
        _open_sessions = max(0, _open_sessions - 1)
        if _open_sessions == 0 and AUTO_SHUTDOWN_ENABLED:
            _cancel_shutdown_timer_locked()
            _shutdown_timer = threading.Timer(AUTO_SHUTDOWN_GRACE_SECONDS, _do_auto_shutdown)
            _shutdown_timer.daemon = True
            _shutdown_timer.start()
    return {"ok": True}

# Demucs and audio-separator both use PyTorch/MPS + ONNXRuntime/CoreML
# under the hood, neither of which is safe to drive concurrently from two
# threads — running two separations at once has been observed to hang
# indefinitely rather than error. SEPARATION_LOCK serializes the actual
# heavy work; a second request just waits its turn instead of racing the
# first one for the GPU. _JOBS tracks per-(track, model) progress so a
# concurrent status poll can show a real progress bar while a request is
# either queued behind the lock or actively running.
SEPARATION_LOCK = threading.Lock()
_JOBS: dict[tuple[str, str], dict] = {}
_JOBS_LOCK = threading.Lock()


def _set_job(key: tuple[str, str], **fields) -> None:
    with _JOBS_LOCK:
        job = _JOBS.setdefault(key, {"status": "idle", "percent": 0})
        job.update(fields)


def _get_job(key: tuple[str, str]) -> dict:
    with _JOBS_LOCK:
        return dict(_JOBS.get(key, {"status": "idle", "percent": 0}))


class ApiError(Exception):
    """Raised by the service functions below for any client-facing error —
    caught once in the request handler and turned into a JSON error response
    with the given HTTP status, instead of every route hand-rolling its own
    error responses."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------
# Path safety
# ---------------------------------------------------------------------------

def safe_name(name: str) -> str:
    """Sanitize a user-supplied filename: drop any directory component
    (Path(...).name is the actual traversal defense — '../../etc/passwd'
    and '/etc/passwd' both collapse to just 'passwd') and strip only NUL
    bytes / stray slashes as a belt-and-suspenders backstop. Deliberately
    permissive beyond that: real music filenames routinely contain commas,
    apostrophes, ampersands, accented characters, etc., and an earlier,
    much stricter character allowlist here was silently mangling those
    (e.g. a comma became '_', so a track saved as "A, B.mp3" could no
    longer be found under its real name)."""
    name = Path(name).name
    name = SAFE_NAME_RE.sub("", name).strip()
    if not name or name in (".", ".."):
        raise ApiError(400, "Invalid or empty name")
    return name


def resolve_source_path(source_path: str) -> Path:
    """Resolve a track reference to a file under input/. Accepts a bare
    filename (what the Library sidebar sends) or an already-absolute path;
    either way the result must resolve inside input/, or it's rejected —
    this is the browser-facing trust boundary the CLI never needed."""
    if not source_path:
        raise ApiError(400, "source_path is required")
    candidate = Path(source_path)
    if not candidate.is_absolute():
        candidate = INPUT_DIR / safe_name(source_path)
    resolved = candidate.resolve()
    try:
        resolved.relative_to(INPUT_DIR.resolve())
    except ValueError:
        raise ApiError(400, f"source_path must be inside input/: {source_path}")
    if not resolved.exists():
        raise ApiError(404, f"Source file not found: {resolved.name}")
    return resolved


# ---------------------------------------------------------------------------
# Service layer — thin orchestration over backing_track.py's primitives.
# Deliberately does not call backing_track's cmd_* functions: those print to
# stdout and call sys.exit() on error, which is fine for a one-shot CLI
# process but wrong for a long-lived server (sys.exit() raises SystemExit,
# which would otherwise propagate and kill the whole server, not just the
# one request). Raising ApiError here keeps every error request-scoped.
# ---------------------------------------------------------------------------

def stem_info(out_dir: Path, model: str, digest: str | None = None) -> list:
    known_stems = set(engine.ALL_KNOWN_MODELS.get(model, ()))
    # Imported stem packs (multi-stem-import-spec.md) have safe_name()'d
    # on-disk keys that don't round-trip back to the original filename —
    # this sidecar carries the raw label so the UI can display it verbatim.
    labels_path = out_dir / "stem_labels.json"
    labels = json.loads(labels_path.read_text()) if labels_path.exists() else {}
    stems = []
    for wav_path in sorted(out_dir.glob("*.wav")):
        info = engine.sf.info(str(wav_path))
        stems.append({
            "name": wav_path.stem,
            "label": labels.get(wav_path.stem),
            "duration": info.duration,
            "sample_rate": info.samplerate,
            "is_derived": wav_path.stem not in known_stems,
            "is_custom": False,
        })
    # custom-stems-spec.md: user-dropped stems live in a track-scoped (not
    # model-scoped) directory so they survive re-separation and model
    # switches — merged in here so every model's stem list includes them.
    if digest:
        stems.extend(custom_stem_info(digest))
    return stems


def custom_stem_info(digest: str) -> list:
    custom_dir = engine.custom_stems_dir(digest)
    if not custom_dir.exists():
        return []
    labels_path = custom_dir / "stem_labels.json"
    labels = json.loads(labels_path.read_text()) if labels_path.exists() else {}
    stems = []
    for wav_path in sorted(custom_dir.glob("*.wav")):
        info = engine.sf.info(str(wav_path))
        stems.append({
            "name": wav_path.stem,
            "label": labels.get(wav_path.stem),
            "duration": info.duration,
            "sample_rate": info.samplerate,
            "is_derived": False,
            "is_custom": True,
        })
    return stems


def svc_models() -> dict:
    """Model list for the UI's model picker — populated from the engine's
    own tables rather than hardcoded, so a new model shows up automatically
    (ui-spec.md §4.1)."""
    models = []
    for name, stems in engine.MODEL_STEMS.items():
        models.append({"name": name, "backend": "demucs", "stems": list(stems)})
    for name, info in engine.AUDIO_SEPARATOR_MODELS.items():
        models.append({"name": name, "backend": "audio-separator", "stems": list(info["stems"])})
    return {"models": models, "default": engine.DEFAULT_MODEL}


def svc_tracks() -> dict:
    """Every importable track under input/, for the Library sidebar.
    has_project hashes each file to check project_path_for's existence
    (falling back to the legacy filename-keyed path) — real cost for a
    personal practice library (dozens of songs, not thousands), same
    trade-off the stem cache already makes per-track; if this library ever
    grows large enough for that to matter, cache the hash the same way a
    separated track's fingerprint already does instead of recomputing it
    on every sidebar refresh. V4-F4: the same digest doubles as the
    practice-log lookup key — one hash, two lookups, not two hashes."""
    practice_log = _read_practice_log()
    tracks = []
    for path in sorted(INPUT_DIR.iterdir()):
        if path.is_file() and not path.name.startswith(".") and path.suffix.lower() in AUDIO_EXTS:
            try:
                digest = engine.content_hash(path)
                has_project = (PROJECTS_DIR / f"{digest}.json").exists() or legacy_project_path(path.name).exists()
            except OSError:
                has_project = False
                digest = None
            entry = practice_log.get(digest) if digest else None
            tracks.append({
                "name": path.name, "size": path.stat().st_size, "has_project": has_project,
                "practice_seconds": (entry or {}).get("seconds", 0.0),
                "last_practiced": (entry or {}).get("last_practiced"),
            })
    return {"tracks": tracks}


def svc_track_rename(track: str, new_name: str) -> dict:
    """Renames the source file in input/, plus every place on disk that's
    keyed off the filename rather than pure content hash. project_path_for
    (saved mixes/practice log) really is hash-only, but track_stem_dir bakes
    the filename INTO the cache dir name too (f"{stem}__{digest}" — see its
    docstring), and recordings/exports live under output/<filename>/ with
    no hash at all. A plain Path.rename() of just the source file quietly
    orphans all of that — separate/list_stems would report "no stems found"
    even though the (now differently-named) cache directory is sitting
    right there. Renamed dirs are matched by exact old name, not a prefix
    scan, so an unrelated orphaned cache that happens to share the old stem
    (e.g. left behind by svc_track_delete, then reused by a same-named but
    different re-import) can never get swept up by mistake. The caller
    (app.js) is responsible for patching any playlist entries, which store
    the literal filename."""
    target = resolve_source_path(track)
    if not new_name:
        raise ApiError(400, "new_name is required")
    stem = safe_name(new_name)
    new_path = target.parent / f"{stem}{target.suffix}"
    if new_path.exists() and new_path != target:
        raise ApiError(409, f"'{new_path.name}' already exists")

    old_stem, old_full_name = target.stem, target.name
    new_stem, new_full_name = new_path.stem, new_path.name
    digest = engine.content_hash(target)

    # Validate every rename target is free before touching anything on
    # disk, so a collision aborts cleanly rather than leaving the track
    # half-renamed (source file moved but its stems left behind, etc.).
    dir_renames = []
    if old_stem != new_stem and engine.SEPARATED_DIR.exists():
        for model_dir in engine.SEPARATED_DIR.iterdir():
            if not model_dir.is_dir():
                continue
            for old_dir_name in (f"{old_stem}__{digest}", old_stem):
                old_dir = model_dir / old_dir_name
                if not old_dir.is_dir():
                    continue
                new_dir = model_dir / old_dir_name.replace(old_stem, new_stem, 1)
                if new_dir.exists():
                    raise ApiError(409, f"Can't rename: 'separated/{model_dir.name}/{new_dir.name}' already exists")
                dir_renames.append((old_dir, new_dir))

    if old_full_name != new_full_name:
        old_out = engine.OUTPUT_DIR / old_full_name
        if old_out.is_dir():
            new_out = engine.OUTPUT_DIR / new_full_name
            if new_out.exists():
                raise ApiError(409, f"Can't rename: 'output/{new_full_name}' already exists")
            dir_renames.append((old_out, new_out))

    if old_stem != new_stem:
        old_out_stem = engine.OUTPUT_DIR / old_stem
        if old_out_stem.is_dir():
            new_out_stem = engine.OUTPUT_DIR / new_stem
            if new_out_stem.exists():
                raise ApiError(409, f"Can't rename: 'output/{new_stem}' already exists")
            dir_renames.append((old_out_stem, new_out_stem))

    target.rename(new_path)
    for old_dir, new_dir in dir_renames:
        old_dir.rename(new_dir)

    return {"ok": True, "name": new_path.name}


def svc_track_delete(track: str) -> dict:
    """Removes the source file from input/ and everything derived from it
    that's on disk purely because that file existed: separated stem caches
    (separated/<model>/<stem>[__<hash>]/ — see track_stem_dir), and its
    output/ directory (recordings + exported mixes/stem copies). Same
    exact-name matching as svc_track_rename, for the same reason: a bare
    stem-name match without the hash suffix could otherwise sweep up an
    unrelated cache. Saved projects/practice history stay (hash-keyed,
    honest history of time spent even if the source file is gone). The
    caller is responsible for dropping the track from any playlists, which
    store the literal filename."""
    target = resolve_source_path(track)
    stem, full_name = target.stem, target.name
    digest = engine.content_hash(target)

    dirs_to_remove = []
    if engine.SEPARATED_DIR.exists():
        for model_dir in engine.SEPARATED_DIR.iterdir():
            if not model_dir.is_dir():
                continue
            for candidate_name in (f"{stem}__{digest}", stem):
                candidate = model_dir / candidate_name
                if candidate.is_dir():
                    dirs_to_remove.append(candidate)

    out_by_full_name = engine.OUTPUT_DIR / full_name
    if out_by_full_name.is_dir():
        dirs_to_remove.append(out_by_full_name)
    out_by_stem = engine.OUTPUT_DIR / stem
    if out_by_stem.is_dir():
        dirs_to_remove.append(out_by_stem)

    target.unlink()
    for d in dirs_to_remove:
        shutil.rmtree(d, ignore_errors=True)

    return {"ok": True}


# _scan_model_dir's own rglob()+stat() cost is exactly what made a 4600-file
# collection worth documenting below — and Tone Lab re-triggers both scans
# (NAM and IR) every time it's opened, not just once per session like the
# MIDI-device enumeration a few lines over in playalong.js. Cache by root,
# short TTL so a file dropped in externally (no in-app "registration step",
# per svc_nam_models' docstring) still shows up on the next refresh without
# needing a server restart; uploads through the app invalidate immediately
# instead of waiting out the TTL.
_MODEL_SCAN_TTL_SEC = 20
_model_scan_cache: dict[Path, tuple[float, list[dict]]] = {}


def _invalidate_model_scan_cache(root: Path) -> None:
    _model_scan_cache.pop(root, None)


def _scan_model_dir(root: Path, suffixes: tuple[str, ...]) -> list[dict]:
    """Recursively list matching files under root, for libraries organized
    into pack subfolders (a real user's NAM/IR collection ran to 4600+ files
    across 260+ subdirectories — a flat, non-recursive scan found almost
    none of it). filename is the root-relative path (with '/' separators),
    used both as the picker's grouping key and as the id passed back to
    resolve_nam_file/resolve_ir_file. Suffix match is case-insensitive
    (real packs mix .wav and .WAV)."""
    cached = _model_scan_cache.get(root)
    now = time.time()
    if cached and now - cached[0] < _MODEL_SCAN_TTL_SEC:
        return cached[1]

    suffixes_lower = tuple(s.lower() for s in suffixes)
    out = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in suffixes_lower:
            continue
        rel = path.relative_to(root)
        out.append({
            "name": path.stem,
            "filename": str(rel),
            "folder": str(rel.parent) if rel.parent != Path(".") else "",
            "size": path.stat().st_size,
        })
    out.sort(key=lambda m: (m["folder"], m["name"]))
    _model_scan_cache[root] = (now, out)
    return out


def svc_nam_models() -> dict:
    """Every .nam capture under models/nam/ (recursively — see
    _scan_model_dir), for the Play Along amp picker. A plain directory
    listing (GP-05's pattern) so dropping a new capture in shows up after a
    refresh — no separate registration step."""
    return {"models": _scan_model_dir(NAM_DIR, (".nam",))}


def svc_ir_models() -> dict:
    """Every cab IR under models/ir/ (recursively), same pattern as
    svc_nam_models. Only .wav — real IR packs also ship .syx (hardware
    sysex dumps) and other formats decodeAudioData can't read."""
    return {"irs": _scan_model_dir(IR_DIR, (".wav",))}


def _resolve_model_file(root: Path, rel_filename: str, kind: str) -> Path:
    """Nested pack subfolders mean this can't use safe_name() (which strips
    '/' as a traversal defense) — resolve the joined path directly and
    verify containment instead, the same pattern _serve_static() uses for
    STATIC_DIR."""
    path = (root / rel_filename).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        raise ApiError(400, f"Invalid {kind} path")
    if not path.exists():
        raise ApiError(404, f"No {kind} named '{rel_filename}'")
    return path


def resolve_nam_file(filename: str) -> Path:
    return _resolve_model_file(NAM_DIR, filename, "NAM model")


def resolve_ir_file(filename: str) -> Path:
    return _resolve_model_file(IR_DIR, filename, "IR")


# ---------------------------------------------------------------------------
# NAM/IR upload — real user ask: a single file, a whole folder (nested
# subfolders included — a real pack often ships that way), or a .zip should
# all be able to land in models/nam or models/ir straight from the UI, not
# just by hand in Finder. One relative-path-plus-bytes endpoint per library
# covers all three: the client sends one POST per loose/folder file (its
# path preserving whatever subfolder it came from), or one POST for a whole
# .zip (detected by its own filename's extension) which gets extracted
# server-side, same folder-preserving behavior either way.
# ---------------------------------------------------------------------------

def _model_upload_dest(root: Path, rel_path: str) -> Path:
    """Resolve a (possibly nested) relative path under root, verifying
    containment — same idea as _resolve_model_file, but this can't reuse
    safe_name() (which strips '/' as its own traversal defense) since a
    dropped pack's subfolder structure is the whole point of preserving."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    if not parts:
        raise ApiError(400, "Invalid path")
    dest = root.joinpath(*parts).resolve()
    try:
        dest.relative_to(root.resolve())
    except ValueError:
        raise ApiError(400, "Invalid path")
    return dest


def _extract_model_zip(root: Path, zip_bytes: bytes, suffixes: tuple[str, ...], kind: str) -> dict:
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise ApiError(400, "Not a valid zip file")
    suffixes_lower = tuple(s.lower() for s in suffixes)
    written = skipped = 0
    for info in zf.infolist():
        if info.is_dir() or _is_junk_zip_entry(info.filename):
            continue
        if Path(info.filename).suffix.lower() not in suffixes_lower:
            skipped += 1
            continue
        dest = _model_upload_dest(root, info.filename)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(zf.read(info))
        written += 1
    if written == 0:
        raise ApiError(400, f"No usable {kind} files found in this zip "
                             f"({'/'.join(suffixes)} only, after filtering __MACOSX/ junk)")
    return {"ok": True, "written": written, "skipped": skipped}


def _upload_model_asset(root: Path, rel_path: str, data: bytes, suffixes: tuple[str, ...], kind: str) -> dict:
    if not data:
        raise ApiError(400, "Empty upload")
    if rel_path.lower().endswith(".zip"):
        result = _extract_model_zip(root, data, suffixes, kind)
        _invalidate_model_scan_cache(root)
        return result
    if Path(rel_path).suffix.lower() not in tuple(s.lower() for s in suffixes):
        raise ApiError(400, f"'{rel_path}' isn't a {kind} file ({'/'.join(suffixes)} or .zip)")
    dest = _model_upload_dest(root, rel_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    _invalidate_model_scan_cache(root)
    return {"ok": True, "written": 1, "skipped": 0, "filename": str(dest.relative_to(root))}


def svc_nam_upload(rel_path: str, data: bytes) -> dict:
    return _upload_model_asset(NAM_DIR, rel_path, data, (".nam",), "NAM")


def svc_ir_upload(rel_path: str, data: bytes) -> dict:
    return _upload_model_asset(IR_DIR, rel_path, data, (".wav",), "IR")


def svc_import(filename: str, data: bytes) -> dict:
    if not data:
        raise ApiError(400, "Empty upload")
    name = safe_name(filename)
    dest = INPUT_DIR / name
    dest.write_bytes(data)
    return {"name": name, "path": str(dest), "size": len(data)}


# ---------------------------------------------------------------------------
# Multi-stem ZIP import (multi-stem-import-spec.md) — a second import path
# for audio that's already separated (a purchased "custom backing track"
# pack, any pre-split multitrack): skip the ML separation step entirely,
# keep every stem's own audio, name lanes exactly as the files were.
# ---------------------------------------------------------------------------

IMPORTED_MODEL_NAME = "imported"


def _is_junk_zip_entry(name: str) -> bool:
    """__MACOSX/ AppleDouble resource-fork junk — every zip Finder's own
    'Compress' feature produces carries this, and it isn't real audio."""
    basename = Path(name).name
    return name.startswith("__MACOSX/") or basename.startswith("._") or basename == ".DS_Store"


def _ffmpeg_convert_to_wav(src_path: Path, dst_path: Path, target_sr: int | None = None) -> None:
    """Converts any ffmpeg-readable audio file to WAV — the format every
    other stem in this app already is (Demucs/audio-separator both only
    ever produce WAV), so an imported stem needs the same treatment to work
    with the existing mix/waveform/analysis code, all of which assumes it.
    Raises ApiError instead of backing_track.py's write_audio's sys.exit()
    — this runs inside a request, not a one-shot CLI process."""
    ffmpeg = engine.find_ffmpeg()
    if not ffmpeg:
        raise ApiError(500, "ffmpeg not found — required to import stem audio. Is it installed? (brew install ffmpeg)")
    cmd = [ffmpeg, "-y", "-i", str(src_path)]
    if target_sr:
        cmd += ["-ar", str(target_sr)]
    cmd += [str(dst_path)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ApiError(400, f"Could not read '{src_path.name}' as audio: {result.stderr[-500:]}")


def svc_import_stem_zip(zip_bytes: bytes, zip_filename: str) -> dict:
    """See multi-stem-import-spec.md for the full design. Short version:
    extract every real audio entry (filtering __MACOSX/ junk), convert each
    to WAV, sum them into a synthetic full-mix that becomes this track's
    input/ file (everything else in this app — projects, practice log, the
    stem cache — is content-hash-keyed off one source file, and a multi-file
    import has none until this mixdown creates one), then write the
    converted stems into that hash's stem-cache dir under the pseudo-model
    'imported'. A minimal project pre-seeded with model='imported' means
    the track loads correctly the very first time it's selected, with no
    client-side special-casing needed."""
    if not zip_bytes:
        raise ApiError(400, "Empty upload")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise ApiError(400, "Not a valid zip file")

    entries = [
        info for info in zf.infolist()
        if not info.is_dir()
        and not _is_junk_zip_entry(info.filename)
        and Path(info.filename).suffix.lower() in AUDIO_EXTS
    ]
    if not entries:
        raise ApiError(400, "No usable audio files found in this zip (after filtering out __MACOSX/ junk)")

    # Stem label = filename minus extension, exactly as given — no vendor-
    # specific pattern-stripping (this needs to work for any zip source,
    # not one vendor's naming convention). safe_name() (already used for
    # every other user-supplied name in this app) makes it filesystem-safe
    # for the on-disk key; the raw label is preserved separately for display.
    seen_keys: dict[str, str] = {}
    stem_entries = []  # (raw_label, safe_key, zip_info)
    for info in entries:
        raw_name = Path(info.filename).name
        raw_label = raw_name.rsplit(".", 1)[0]
        safe_key = safe_name(raw_label)
        if safe_key in seen_keys:
            raise ApiError(400, f"Two stems would collide as '{safe_key}' — rename one and re-zip: "
                                 f"'{seen_keys[safe_key]}' and '{raw_name}'")
        seen_keys[safe_key] = raw_name
        stem_entries.append((raw_label, safe_key, info))

    with tempfile.TemporaryDirectory(prefix="gs_stem_import_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        converted = []  # (raw_label, safe_key, wav_path)
        for raw_label, safe_key, info in stem_entries:
            src_ext = Path(info.filename).suffix.lower()
            src_path = tmp_dir / f"{safe_key}_src{src_ext}"
            src_path.write_bytes(zf.read(info))
            wav_path = tmp_dir / f"{safe_key}.wav"
            _ffmpeg_convert_to_wav(src_path, wav_path)
            converted.append((raw_label, safe_key, wav_path))

        # Sum every converted stem into a synthetic full mix — the file this
        # whole import gets hash-keyed off (see docstring). Resample any
        # stem that doesn't match the first one's rate rather than reject
        # the pack outright; real downloaded packs occasionally do differ.
        # Two passes: first pass settles target_sr and re-samples outliers
        # in place, second pass sums at a now-known common length.
        target_sr = None
        stereo_audio = {}  # safe_key -> (n_samples, 2) float32
        for raw_label, safe_key, wav_path in converted:
            audio, sr = engine.sf.read(str(wav_path), dtype="float32", always_2d=True)
            if target_sr is None:
                target_sr = sr
            elif sr != target_sr:
                resampled = tmp_dir / f"{safe_key}_rs.wav"
                _ffmpeg_convert_to_wav(wav_path, resampled, target_sr=target_sr)
                audio, sr = engine.sf.read(str(resampled), dtype="float32", always_2d=True)
            if audio.shape[1] == 1:
                audio = engine.np.repeat(audio, 2, axis=1)
            stereo_audio[safe_key] = audio[:, :2]

        max_len = max(len(a) for a in stereo_audio.values())
        mix = engine.np.zeros((max_len, 2), dtype="float32")
        for audio in stereo_audio.values():
            mix[:len(audio)] += audio

        mix, _norm_info = engine.normalize_loudness(
            mix, target_sr, engine.DEFAULT_TARGET_LUFS, normalize=True, max_boost_db=engine.DEFAULT_MAX_BOOST_DB)

        song_base = safe_name(Path(zip_filename).stem)
        input_path = (INPUT_DIR / f"{song_base}.wav").resolve()
        engine.sf.write(str(input_path), mix, target_sr)

        digest = engine.content_hash(input_path)
        out_dir = engine.SEPARATED_DIR / IMPORTED_MODEL_NAME / f"{song_base}__{digest}"
        out_dir.mkdir(parents=True, exist_ok=True)

        labels = {}
        for raw_label, safe_key, wav_path in converted:
            wav_path.replace(out_dir / f"{safe_key}.wav")
            labels[safe_key] = raw_label
        (out_dir / "stem_labels.json").write_text(json.dumps(labels, indent=2))

    # Pre-seed a project so selecting this track for the very first time
    # loads model='imported' automatically — matches the shape app.js's
    # own saveProjectDebounced() writes (XC-01 project format v2).
    svc_save_project(input_path.name, {
        "version": 2, "model": IMPORTED_MODEL_NAME,
        "mix": {"gains": {}, "muted": {}, "solo": None, "muteRanges": {}, "eq": {}, "pan": {}},
        "ui": {"loop": None, "loopEnabled": False},
        "markers": [], "rigPresetChain": [], "rigPresetIndex": 0,
        "rigPresetCycleKeyForward": None, "rigPresetCycleKeyBackward": None,
        "bpmOverride": None,
    })

    return {
        "name": input_path.name,
        "model": IMPORTED_MODEL_NAME,
        "stems": stem_info(out_dir, IMPORTED_MODEL_NAME, digest),
    }


# ---------------------------------------------------------------------------
# "Rip" — capture whatever's playing on the Mac (system-audio-rip-spec.md).
# The actual system-audio tap happens in the browser (getUserMedia against a
# BlackHole virtual device + MediaRecorder — same primitives Play Along's
# input picker and the take-recorder already use), so this server side is
# just "remux whatever container that produced into an mp3 in input/,"
# mirroring svc_recording_finalize's ffmpeg-subprocess/temp-file pattern.
# Once the mp3 lands in input/, it's an ordinary track — refreshTrackList()
# picks it up exactly like a manual drag-and-drop import.
# ---------------------------------------------------------------------------

RIP_SRC_EXTS = {"webm", "mp4", "m4a", "wav"}

# A dead BlackHole tap (System Settings' output never actually routed to it)
# still "records" successfully — MediaRecorder happily captures 7 seconds of
# silence — so the failure doesn't surface until separation, as a cryptic
# "Expected a 'vocals' stem... but didn't find one among: []" error minutes
# later, with the routing mistake long forgotten. Real captured audio, even
# quiet music, peaks well above this; a silent tap sits at the codec noise
# floor (observed ~-91dB on an actual dead capture) — -60dB is a wide margin
# between the two, not a tight tripwire.
RIP_SILENCE_PEAK_DB = -60.0


def _ffmpeg_peak_db(ffmpeg: str, path: Path) -> float | None:
    """Runs ffmpeg's volumedetect filter (analysis only, no output written)
    over the already-remuxed file and parses the reported max_volume. Same
    ffmpeg invocation family as the remux itself, just a second pass, so
    this doesn't add a new dependency or touch the audio. Returns None if
    the filter's output can't be parsed — a missing-tool/parse issue is
    exactly the kind of failure a "silent rip" guardrail must never turn
    into a false alarm for, since the file is real either way."""
    result = subprocess.run(
        [ffmpeg, "-i", str(path), "-af", "volumedetect", "-vn", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", result.stderr)
    return float(match.group(1)) if match else None


def svc_rip_save(filename: str, src_ext: str, data: bytes) -> dict:
    if not data:
        raise ApiError(400, "Empty upload")
    src_ext = (src_ext or "webm").lstrip(".").lower()
    if src_ext not in RIP_SRC_EXTS:
        raise ApiError(400, f"Unsupported extension '{src_ext}'")

    name = safe_name(filename) or "Rip"
    name = re.sub(r"\.(mp3|wav|m4a|webm|mp4)$", "", name, flags=re.IGNORECASE)

    ffmpeg = engine.find_ffmpeg()
    if not ffmpeg:
        raise ApiError(500, "ffmpeg not found — required to finish a rip. Is it installed? (brew install ffmpeg)")

    with tempfile.TemporaryDirectory(prefix="gs_rip_") as tmp_dir_str:
        src_path = Path(tmp_dir_str) / f"rip_src.{src_ext}"
        src_path.write_bytes(data)

        dest_path = (INPUT_DIR / f"{name}.mp3").resolve()
        cmd = [ffmpeg, "-y", "-i", str(src_path), "-vn", "-acodec", "libmp3lame", "-q:a", "2", str(dest_path)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise ApiError(400, f"Could not finish the rip: {result.stderr[-500:]}")

        peak_db = _ffmpeg_peak_db(ffmpeg, dest_path)

    # Still saved either way — least-destructive default. A false positive
    # (e.g. a genuinely quiet ambient recording) costs the user one glance
    # at a warning; discarding a real capture on a guess would be much worse.
    response = {"name": dest_path.name, "path": str(dest_path)}
    if peak_db is not None:
        response["peak_db"] = round(peak_db, 1)
        response["silent"] = peak_db < RIP_SILENCE_PEAK_DB
    return response


def svc_separate(source_path: str, model: str, force: bool) -> dict:
    input_path = resolve_source_path(source_path)
    key = (input_path.name, model)
    _set_job(key, status="queued", percent=0)
    try:
        with SEPARATION_LOCK:
            _set_job(key, status="running", percent=0)
            out_dir = engine.track_stem_dir(input_path, model)

            reused = engine.has_cached_stems(out_dir) and not force
            if not reused:
                def progress_cb(pct, _key=key):
                    # Demucs runs multiple internal passes for bagged
                    # models (e.g. mdx_extra ensembles several checkpoints),
                    # each restarting its own 0-100% tqdm bar — never let
                    # the reported percent visibly jump backward.
                    current = _get_job(_key).get("percent", 0)
                    _set_job(_key, status="running", percent=max(current, pct))

                if model in engine.AUDIO_SEPARATOR_MODELS:
                    engine.run_audio_separator_backend(input_path, model, out_dir, progress_cb=progress_cb)
                else:
                    engine.run_demucs_backend(input_path, model, out_dir, progress_cb=progress_cb)
                engine.write_fingerprint(out_dir, input_path)

            engine.export_stem_files(list(out_dir.glob("*.wav")), input_path.stem, model)

            result = {
                "cache_dir": str(out_dir),
                "output_dir": str(engine.track_output_dir(input_path.stem)),
                "stems": stem_info(out_dir, model, engine.content_hash(input_path)),
                "analysis": engine.ensure_analysis(out_dir),
                "stale": engine.fingerprint_is_stale(out_dir, input_path) if reused else False,
                "reused_cache": reused,
            }
        _set_job(key, status="done", percent=100)
        return result
    except Exception:
        _set_job(key, status="error", percent=0)
        raise


def svc_separate_status(source_path: str, model: str) -> dict:
    input_path = resolve_source_path(source_path)
    return _get_job((input_path.name, model))


def svc_list_stems(source_path: str, model: str) -> dict:
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(404, f"No stems found for {input_path.name} with model '{model}'. "
                             f"Run separate first.")
    return {
        "stems": stem_info(out_dir, model, engine.content_hash(input_path)),
        "stale": engine.fingerprint_is_stale(out_dir, input_path),
        "analysis": engine.ensure_analysis(out_dir),
    }


def svc_stem_rename(source_path: str, model: str, stem: str, new_label: str) -> dict:
    """Sets a stem's display label — stemDisplayName (app.js) shows this
    instead of the raw on-disk key when present. Only the label changes;
    the on-disk filename and State.mix's gain/mute/pan/eq lookups (all
    keyed by the stem's real name) are untouched, so this can't orphan any
    per-stem mix state the way renaming the underlying file could. Most
    useful for imported stem packs (multi-stem-import-spec.md), whose
    on-disk keys are safe_name()'d from often-long original filenames —
    but stem_info reads stem_labels.json for any model's cache dir, so
    this works the same way for a plain Demucs/audio-separator stem too."""
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(404, f"No stems found for {input_path.name} with model '{model}'.")
    stem_key = safe_name(stem)
    stem_path = out_dir / f"{stem_key}.wav"
    if not stem_path.exists():
        raise ApiError(404, f"No '{stem}' stem found.")
    if not new_label or not new_label.strip():
        raise ApiError(400, "new_label is required")

    labels_path = out_dir / "stem_labels.json"
    labels = json.loads(labels_path.read_text()) if labels_path.exists() else {}
    labels[stem_key] = new_label.strip()
    labels_path.write_text(json.dumps(labels, indent=2))
    return {"ok": True, "name": stem_key, "label": labels[stem_key]}


def svc_stem_remove(source_path: str, model: str, stem: str) -> dict:
    """Real user request: stem deletion already existed for custom (user-
    dropped) stems (svc_remove_custom_stem below) but not for a model's own
    stems (the known vocals/drums/bass/guitar/piano/other outputs, or a
    derived one like guitar_center/guitar_sides from the lead/rhythm split)
    — this closes that gap, deletable "regardless of where it came from"
    as asked. Same on-disk shape svc_stem_rename above already relies on
    (out_dir / f"{stem_key}.wav"), so this works identically for a plain
    Demucs/audio-separator stem, an audio-separator-model-specific stem, or
    a split-derived one.

    Deliberately just removes the file (+ its label, if any) rather than
    also touching State.mix's gain/mute/pan/eq entries for it — those are
    keyed by name and harmlessly orphaned (same as they'd be for a custom
    stem that no longer exists), not read again once stem_info() stops
    listing the file. Re-running Separate with force=True is how to get a
    deleted model stem back; svc_separate's own reused-cache check only
    requires ANY wav to still exist in the directory, so deleting one of
    several stems does not by itself trigger a full re-separation next
    time this song is opened — only an explicit forced re-separate does."""
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(404, f"No stems found for {input_path.name} with model '{model}'.")
    stem_key = safe_name(stem)
    stem_path = out_dir / f"{stem_key}.wav"
    if not stem_path.exists():
        raise ApiError(404, f"No '{stem}' stem found.")
    stem_path.unlink()
    labels_path = out_dir / "stem_labels.json"
    if labels_path.exists():
        labels = json.loads(labels_path.read_text())
        labels.pop(stem_key, None)
        labels_path.write_text(json.dumps(labels, indent=2))
    return {"ok": True}


# ---------------------------------------------------------------------------
# Custom stems (custom-stems-spec.md) — drag an external mp3/wav onto an
# already-separated song's mixer and have it behave as a full stem from
# then on. Stored track-scoped (custom_stems_dir, keyed by content hash
# only), NOT inside any model's own stem-cache dir — that dir gets
# shutil.rmtree'd by run_demucs_backend on re-separation, and a stem the
# user physically provided has nothing to do with which ML model is
# currently active for the others. stem_info() merges these into every
# model's stem list; svc_mix() and resolve_stem_file() both know to look
# here when a stem isn't found in the active model's own out_dir.
# ---------------------------------------------------------------------------

def svc_add_custom_stem(source_path: str, filename: str, audio_bytes: bytes) -> dict:
    if not audio_bytes:
        raise ApiError(400, "Empty upload")
    input_path = resolve_source_path(source_path)

    # This adds to an already-separated track; it doesn't seed a bare
    # import. While checking that, also grab an existing stem's sample
    # rate to match the new one to (so it sums correctly in the same
    # Web Audio graph / svc_mix, regardless of which model is active).
    target_sr = None
    for m in engine.ALL_KNOWN_MODELS:
        d = engine.track_stem_dir(input_path, m)
        existing = sorted(d.glob("*.wav")) if d.exists() else []
        if existing:
            target_sr = engine.sf.info(str(existing[0])).samplerate
            break
    if target_sr is None:
        raise ApiError(404, f"{input_path.name} has no separated stems yet — separate it first.")

    raw_label = Path(filename).stem
    safe_key = safe_name(raw_label)
    digest = engine.content_hash(input_path)
    custom_dir = engine.custom_stems_dir(digest)
    custom_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="gs_custom_stem_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        src_path = tmp_dir / f"src{Path(filename).suffix.lower() or '.bin'}"
        src_path.write_bytes(audio_bytes)
        wav_path = tmp_dir / f"{safe_key}.wav"
        _ffmpeg_convert_to_wav(src_path, wav_path, target_sr=target_sr)
        # Re-dropping a file with the same resulting name intentionally
        # replaces it (re-recording an improved take is the expected
        # workflow), not an error — same as any other overwrite-by-name.
        wav_path.replace(custom_dir / f"{safe_key}.wav")

    labels_path = custom_dir / "stem_labels.json"
    labels = json.loads(labels_path.read_text()) if labels_path.exists() else {}
    labels[safe_key] = raw_label
    labels_path.write_text(json.dumps(labels, indent=2))

    info = engine.sf.info(str(custom_dir / f"{safe_key}.wav"))
    return {
        "name": safe_key, "label": raw_label,
        "duration": info.duration, "sample_rate": info.samplerate,
        "is_derived": False, "is_custom": True,
    }


def svc_remove_custom_stem(source_path: str, stem: str) -> dict:
    input_path = resolve_source_path(source_path)
    custom_dir = engine.custom_stems_dir(engine.content_hash(input_path))
    stem_key = safe_name(stem)
    stem_path = custom_dir / f"{stem_key}.wav"
    if not stem_path.exists():
        raise ApiError(404, f"No custom stem named '{stem}' for this track.")
    stem_path.unlink()
    labels_path = custom_dir / "stem_labels.json"
    if labels_path.exists():
        labels = json.loads(labels_path.read_text())
        labels.pop(stem_key, None)
        labels_path.write_text(json.dumps(labels, indent=2))
    return {"ok": True}


def svc_split_guitar(source_path: str, model: str, stem: str, method: str) -> dict:
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(404, f"No stems found for {input_path.name} with model '{model}'. "
                             f"Run separate first.")

    stem_path = out_dir / f"{stem}.wav"
    if not stem_path.exists():
        raise ApiError(400, f"No '{stem}' stem found. This split needs a stereo guitar "
                             f"stem — try separating with a 6-stem-capable model first.")

    audio, sr = engine.sf.read(str(stem_path), dtype="float32")
    if audio.ndim < 2 or audio.shape[1] < 2:
        raise ApiError(400, f"'{stem}' stem is mono — a panning-based split needs stereo audio.")

    left, right = audio[:, 0], audio[:, 1]
    if engine.np.std(left) > 0 and engine.np.std(right) > 0:
        correlation = float(engine.np.corrcoef(left, right)[0, 1])
    else:
        correlation = 1.0

    if method not in ("spectral", "midside", "hybrid", "coherent"):
        raise ApiError(400, f"Unknown split method '{method}' — use 'spectral', 'midside', "
                             f"'hybrid', or 'coherent'")
    if method == "coherent":
        center_mono, sides_left, sides_right = engine.coherent_pan_split(left, right, sr)
        target_peak = float(max(engine.np.max(engine.np.abs(left)),
                                 engine.np.max(engine.np.abs(right)), 1e-6))
        center_mono = engine._peak_normalize_mono(center_mono, target_peak)
        sides_left, sides_right = engine._peak_normalize_stereo_pair(sides_left, sides_right, target_peak)
        center = engine.np.stack([center_mono, center_mono], axis=1)
        sides = engine.np.stack([sides_left, sides_right], axis=1)
    else:
        if method == "spectral":
            center_mono, sides_mono = engine.spectral_pan_split(left, right, sr)
        elif method == "hybrid":
            beats = engine.ensure_analysis(out_dir).get("beats", [])
            center_mono, sides_mono = engine.hybrid_pan_split(left, right, sr, beats)
        else:
            center_mono, sides_mono = engine.midside_pan_split(left, right)
        center_mono, sides_mono = engine.normalize_split_outputs(center_mono, sides_mono, left, right)
        center = engine.np.stack([center_mono, center_mono], axis=1)
        sides = engine.np.stack([sides_mono, -sides_mono], axis=1)

    center_path = out_dir / f"{stem}_center.wav"
    sides_path = out_dir / f"{stem}_sides.wav"
    engine.sf.write(str(center_path), center, sr)
    engine.sf.write(str(sides_path), sides, sr)
    engine.export_stem_files([center_path, sides_path], input_path.stem, model)

    updated = stem_info(out_dir, model, engine.content_hash(input_path))
    new_stems = [s for s in updated if s["name"] in (f"{stem}_center", f"{stem}_sides")]
    return {"new_stems": new_stems, "correlation": correlation}


def svc_mix(source_path: str, model: str, gains: dict, mute_ranges: dict,
            target_lufs: float, output_name: str, fmt: str,
            normalize: bool = True, max_boost_db: float = engine.DEFAULT_MAX_BOOST_DB,
            offsets: dict | None = None) -> dict:
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(404, f"No stems found for {input_path.name} with model '{model}'. "
                             f"Run separate first.")

    # custom-stems-spec.md: a custom stem's file lives in the track-scoped
    # custom dir, not out_dir — existing_stems() only sees out_dir, so
    # union in whatever custom stems this track has for every model.
    custom_dir = engine.custom_stems_dir(engine.content_hash(input_path))
    custom_stem_names = tuple(sorted(p.stem for p in custom_dir.glob("*.wav"))) if custom_dir.exists() else ()
    valid_stems = engine.existing_stems(out_dir) + custom_stem_names
    unknown = set(gains) - set(valid_stems)
    if unknown:
        raise ApiError(400, f"Unknown stem name(s): {', '.join(sorted(unknown))}. "
                             f"Available: {', '.join(valid_stems)}")

    # A caller that sent any gains at all has enumerated the mix it wants, so
    # a stem missing from that dict is one it did not ask for — default it to
    # silence, not to full volume. Defaulting the other way meant any stem the
    # client didn't know about (a file on disk it never drew a fader for)
    # landed in the bounce at full level with nothing in the UI to explain it.
    # The empty-gains case still means "everything", which is what a bare
    # "bounce this track" request should do.
    default = 1.0 if not gains else 0.0
    full_gains = {stem: default for stem in valid_stems}
    full_gains.update(gains)
    active_stems = [s for s in valid_stems if full_gains[s] != 0.0]
    if not active_stems:
        raise ApiError(400, "All stems muted/zeroed — nothing to mix.")

    mix = None
    samplerate = None
    for stem in active_stems:
        stem_path = out_dir / f"{stem}.wav"
        if not stem_path.exists() and stem in custom_stem_names:
            stem_path = custom_dir / f"{stem}.wav"
        if not stem_path.exists():
            raise ApiError(500, f"Missing stem file: {stem_path.name}")
        audio, sr = engine.sf.read(str(stem_path), dtype="float32")
        if samplerate is None:
            samplerate = sr
        elif sr != samplerate:
            raise ApiError(400, f"Sample rate mismatch in {stem}.wav: {sr} vs {samplerate}")

        audio = audio * full_gains[stem]

        # GP-15 (custom-stem timeline offset): a custom stem "patched" in
        # partway through the song is stored as just its own short clip, at
        # buffer-position 0 — this pads that many silent samples onto the
        # FRONT so it lands at the right absolute position in the mix,
        # before mute ranges (which are already in absolute song time, same
        # coordinate system the live mixer's mute-lane paints in) are
        # applied. A stem with no entry in offsets (every stem except a
        # repositioned custom one) pads zero — a no-op.
        offset_sec = (offsets or {}).get(stem, 0.0)
        if offset_sec > 0:
            pad_samples = int(round(offset_sec * sr))
            audio = engine.np.pad(audio, ((pad_samples, 0), (0, 0)))

        spans = mute_ranges.get(stem)
        if spans:
            envelope = engine.build_mute_envelope(len(audio), sr, spans)
            audio = audio * envelope[:, engine.np.newaxis]

        if mix is None:
            mix = audio
        else:
            if len(audio) < len(mix):
                audio = engine.np.pad(audio, ((0, len(mix) - len(audio)), (0, 0)))
            elif len(mix) < len(audio):
                mix = engine.np.pad(mix, ((0, len(audio) - len(mix)), (0, 0)))
            mix += audio

    mix, norm_info = engine.normalize_loudness(mix, samplerate, target_lufs,
                                                normalize=normalize, max_boost_db=max_boost_db)

    output_name = output_name or f"backing_track.{fmt}"
    # The browser's Output name field doesn't require an extension — the
    # Format dropdown is meant to control that — but a name typed without
    # one (e.g. "My Mix") reached write_audio() with an empty suffix and
    # died as "Unsupported output format: .". Append the selected format's
    # extension whenever the given name doesn't already end in a supported
    # one, so the dropdown always wins over a bare name.
    if Path(output_name).suffix.lower() not in (".wav", ".mp3"):
        output_name = f"{output_name}.{fmt}"
    out_path = engine.resolve_output_path(output_name, input_path.stem)
    # Containment check — this is the web boundary. resolve_output_path
    # honors a '/'-bearing or absolute output_name verbatim (intentional for
    # the CLI), but over HTTP that's an arbitrary-file-write primitive: the
    # server binds loopback only, yet any web page in the user's browser can
    # POST /api/mix, so an Export "Output name" of '../../x' or '/tmp/x.wav'
    # must not escape output/. safe_name() on the browser side isn't enough —
    # enforce it here where the write actually happens.
    output_root = engine.OUTPUT_DIR.resolve()
    try:
        out_path.resolve().relative_to(output_root)
    except ValueError:
        raise ApiError(400, "Output name must be a plain filename, not a path.")
    engine.write_audio(mix, samplerate, out_path)

    return {"output_path": str(out_path), **norm_info}


def svc_exported_tracks(source_path: str) -> dict:
    """Real exported mixes for one song (most recent first), for the Play
    Along "Exported Tracks" card — output/<track>/ also holds stem copies
    (export_stem_files, always named "<model>_<stem>.wav" — including
    split-guitar candidates and any other derived stem, since those go
    through the same copy call) and a recordings/ subfolder, which this
    filters out so only actual Export-panel bounces show up."""
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_output_dir(input_path.stem)
    if not out_dir.exists():
        return {"tracks": []}
    known_model_prefixes = tuple(f"{m}_" for m in engine.ALL_KNOWN_MODELS)
    tracks = []
    for f in sorted(out_dir.iterdir()):
        if not f.is_file() or f.suffix.lower() not in (".wav", ".mp3"):
            continue
        if f.name.startswith(known_model_prefixes):
            continue
        tracks.append({"name": f.name, "path": str(f), "size": f.stat().st_size, "modified": f.stat().st_mtime})
    tracks.sort(key=lambda t: t["modified"], reverse=True)
    return {"tracks": tracks}


def resolve_stem_file(source_path: str, model: str, stem: str) -> Path:
    """For streaming stem audio to the browser's Web Audio graph — the
    playback path M2 needs that M1's route set didn't cover yet."""
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(404, f"No stems found for {input_path.name} with model '{model}'.")
    stem_path = out_dir / f"{safe_name(stem)}.wav"
    if stem_path.exists():
        return stem_path
    # custom-stems-spec.md: a custom stem lives in the track-scoped (not
    # model-scoped) custom dir, so it won't be found in out_dir above
    # regardless of which model is currently selected.
    custom_path = engine.custom_stems_dir(engine.content_hash(input_path)) / f"{safe_name(stem)}.wav"
    if custom_path.exists():
        return custom_path
    raise ApiError(404, f"No '{stem}' stem found in this track/model.")


def resolve_output_file(rel_path: str) -> Path:
    """For streaming an already-exported mix back to the browser (playback
    or download) — must resolve inside output/, same containment pattern as
    every other user-supplied-path route."""
    if not rel_path:
        raise ApiError(400, "path is required")
    candidate = (PROJECT_ROOT / rel_path).resolve()
    output_root = (PROJECT_ROOT / "output").resolve()
    try:
        candidate.relative_to(output_root)
    except ValueError:
        raise ApiError(400, "path must be inside output/")
    if not candidate.exists():
        raise ApiError(404, "File not found")
    return candidate


TAKE_RE = re.compile(r"take (\d+)", re.IGNORECASE)


def recordings_dir_for(track: str) -> Path:
    track_name = safe_name(track) if track else "_untracked"
    return engine.OUTPUT_DIR / track_name / "recordings"


def next_take_number(rec_dir: Path) -> int:
    max_take = 0
    if rec_dir.exists():
        for f in rec_dir.iterdir():
            m = TAKE_RE.search(f.stem)
            if m:
                max_take = max(max_take, int(m.group(1)))
    return max_take + 1


# GP-07: riff captures share the recordings directory with regular takes but
# get their own "riff NN" numbering, so a rolling-buffer save never collides
# with or perturbs regular take numbers (TAKE_RE above only ever matches
# "take (\d+)" — a riff file just doesn't match it at all).
RIFF_RE = re.compile(r"riff (\d+)", re.IGNORECASE)


def next_riff_number(rec_dir: Path) -> int:
    max_riff = 0
    if rec_dir.exists():
        for f in rec_dir.iterdir():
            m = RIFF_RE.search(f.stem)
            if m:
                max_riff = max(max_riff, int(m.group(1)))
    return max_riff + 1


# GP-06 (looper-pedal-spec.md §5): same "own regex, own numbering sequence"
# idiom as riffs/dry takes — a fourth, independent counter so loop saves
# never collide with take/riff/dry numbering. Each Stop while a loop exists
# saves a new numbered file rather than overwriting (same append-only
# convention every other recording type in this app already follows);
# reopening a song loads whichever loop file has the HIGHEST number, i.e.
# the most recent one.
LOOP_RE = re.compile(r"loop (\d+)", re.IGNORECASE)


def next_loop_number(rec_dir: Path) -> int:
    max_loop = 0
    if rec_dir.exists():
        for f in rec_dir.iterdir():
            m = LOOP_RE.search(f.stem)
            if m:
                max_loop = max(max_loop, int(m.group(1)))
    return max_loop + 1


def latest_loop_file(rec_dir: Path) -> Path | None:
    best_n, best_f = 0, None
    if rec_dir.exists():
        for f in rec_dir.iterdir():
            m = LOOP_RE.search(f.stem)
            if m and int(m.group(1)) > best_n:
                best_n, best_f = int(m.group(1)), f
    return best_f


# V5-B1: a regular take/riff records the backing track + guitar together
# (Recorder.recordBus in recorder.js — deliberate, so a take is actually
# listenable/watchable as a normal performance). That's exactly wrong input
# for Rate My Take: scoring a take against the reference guitar stem when
# the take *also contains that same reference bled in* trivially inflates
# every take's agreement regardless of how well it was actually played,
# and compresses real differences between takes into noise (confirmed:
# three real takes meant to rank tight > variation > sloppy came back
# within ~1% of each other, with the deliberately-varied take scoring
# highest). "Dry" recordings tap only the guitar rig output, no backing
# track — a third, independent numbering sequence (own regex, like riffs)
# so it doesn't collide with or get counted by regular take/riff numbering.
DRY_RE = re.compile(r"dry (\d+)", re.IGNORECASE)


def next_dry_number(rec_dir: Path) -> int:
    max_dry = 0
    if rec_dir.exists():
        for f in rec_dir.iterdir():
            m = DRY_RE.search(f.stem)
            if m:
                max_dry = max(max_dry, int(m.group(1)))
    return max_dry + 1


def svc_recording_save(track: str, ext: str, data: bytes, prefix: str = "take") -> dict:
    # GP-08: "m4a" is an audio-only take (recorder.js's REC_AUDIO_MIME_CANDIDATES)
    # — same MPEG-4 container as mp4, different extension so it reads as what
    # it is. GP-07: "wav" is a riff capture (playalong.js's own WAV encoder —
    # riffs never go through MediaRecorder at all, see riff-capture-processor.js).
    if ext not in ("mp4", "webm", "m4a", "wav"):
        raise ApiError(400, f"Unsupported extension '{ext}' — use mp4, webm, m4a, or wav")
    if prefix not in ("take", "riff", "dry", "loop"):
        raise ApiError(400, f"Unsupported prefix '{prefix}' — use take, riff, dry, or loop")
    if not data:
        raise ApiError(400, "Empty upload")
    track_name = safe_name(track) if track else "_untracked"
    rec_dir = recordings_dir_for(track)
    rec_dir.mkdir(parents=True, exist_ok=True)
    if prefix == "riff":
        n = next_riff_number(rec_dir)
    elif prefix == "dry":
        n = next_dry_number(rec_dir)
    elif prefix == "loop":
        n = next_loop_number(rec_dir)
    else:
        n = next_take_number(rec_dir)
    filename = f"{track_name} - {prefix} {n:02d}.{ext}"
    path = rec_dir / filename
    path.write_bytes(data)
    if prefix == "dry":
        dry_takes = _read_dry_takes(rec_dir)
        dry_takes.add(filename)
        _write_dry_takes(rec_dir, dry_takes)
    return {"path": str(path), "filename": filename, "take": n}


# Real user report: a several-hour Play Along recording session (camera on,
# forgot to hit Stop) climbed to 7+GB of browser memory and the tab locked
# up — recorder.js used to hold every MediaRecorder chunk for the WHOLE take
# in a JS array, only ever turning it into a Blob (and uploading it) once,
# in finalizeAndUpload, when Stop was finally pressed. Fixed by uploading
# each ~1s chunk as it arrives instead: svc_recording_append appends it
# straight to a temp file on disk, so the browser never holds more than one
# chunk at a time regardless of how long the take runs. svc_recording_commit
# then just renames that temp file into place — same filename/numbering
# scheme svc_recording_save already used, no behavior change for anything
# downstream (finalize, ratings, the takes list, etc).
TMP_TOKEN_RE = re.compile(r"^[a-zA-Z0-9_-]{8,128}$")


def _tmp_takes_dir() -> Path:
    d = engine.OUTPUT_DIR / ".tmp_takes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _tmp_take_path(token: str) -> Path:
    if not TMP_TOKEN_RE.match(token or ""):
        raise ApiError(400, "Invalid recording token")
    return _tmp_takes_dir() / f"{token}.part"


def svc_recording_append(token: str, chunk: bytes) -> dict:
    if not chunk:
        return {"ok": True}
    path = _tmp_take_path(token)
    with path.open("ab") as f:
        f.write(chunk)
    return {"ok": True}


def svc_recording_commit(token: str, track: str, ext: str, prefix: str = "take") -> dict:
    if ext not in ("mp4", "webm", "m4a", "wav"):
        raise ApiError(400, f"Unsupported extension '{ext}' — use mp4, webm, m4a, or wav")
    if prefix not in ("take", "riff", "dry", "loop"):
        raise ApiError(400, f"Unsupported prefix '{prefix}' — use take, riff, dry, or loop")
    tmp_path = _tmp_take_path(token)
    # A marker written right after a successful commit (below) — makes commit
    # safe to retry. Without this, a commit that actually succeeded server-side
    # but whose response the client never received (connection dropped after
    # the rename, before the reply) would make recorder.js's own Retry button
    # (finalizeAndUpload) call commit again with the same token; tmp_path is
    # already gone by then, so it would raise "No recorded data" — a false
    # failure for a take that in fact saved correctly, just never shown in the
    # UI. Returning the original result instead makes retry idempotent.
    marker_path = tmp_path.with_suffix(".committed.json")
    if not tmp_path.exists() or tmp_path.stat().st_size == 0:
        if marker_path.exists():
            try:
                return json.loads(marker_path.read_text())
            except (json.JSONDecodeError, OSError):
                pass
        raise ApiError(400, "No recorded data for this token — nothing was uploaded, or it was already committed/discarded")
    track_name = safe_name(track) if track else "_untracked"
    rec_dir = recordings_dir_for(track)
    rec_dir.mkdir(parents=True, exist_ok=True)
    if prefix == "riff":
        n = next_riff_number(rec_dir)
    elif prefix == "dry":
        n = next_dry_number(rec_dir)
    elif prefix == "loop":
        n = next_loop_number(rec_dir)
    else:
        n = next_take_number(rec_dir)
    filename = f"{track_name} - {prefix} {n:02d}.{ext}"
    path = rec_dir / filename
    # Same volume (OUTPUT_DIR) as the destination, so this is an atomic
    # rename, not a copy — instant regardless of take size.
    os.replace(tmp_path, path)
    if prefix == "dry":
        dry_takes = _read_dry_takes(rec_dir)
        dry_takes.add(filename)
        _write_dry_takes(rec_dir, dry_takes)
    result = {"path": str(path), "filename": filename, "take": n}
    marker_path.write_text(json.dumps(result))
    return result


def svc_recording_discard_token(token: str) -> dict:
    """A take abandoned before Stop/commit (recorder error, or the user just
    never finishes it) — drop its temp file rather than leaving it to
    accumulate forever in .tmp_takes."""
    tmp_path = _tmp_take_path(token)
    tmp_path.unlink(missing_ok=True)
    tmp_path.with_suffix(".committed.json").unlink(missing_ok=True)
    return {"ok": True}


# Neither of .tmp_takes' two file kinds is self-cleaning, so the directory
# only ever grew:
#
#   *.part            a take's streamed bytes. Deliberately NOT deleted when
#                     a commit fails — finalizeAndUpload's Retry button
#                     (recorder.js) recovers the take from exactly this file,
#                     so discarding it on failure would destroy the take the
#                     retry exists to save. But a tab closed instead of
#                     retried (or crashed mid-take) orphans it forever, and
#                     these are full takes — a long video one is GBs.
#   *.committed.json  the idempotency marker svc_recording_commit writes so a
#                     retried commit whose first response was lost returns the
#                     original result instead of a false "No recorded data".
#                     Written on EVERY successful commit and never removed, so
#                     this accumulated one small file per recording forever.
#                     (Found in review with real evidence: two markers from
#                     weeks earlier still sitting in this repo's own output/.)
#
# Swept by age at startup rather than on a timer or at commit time: both
# files exist precisely to survive a failure that spans requests, so anything
# shorter-lived than "an app session or several" could delete a file a retry
# still needs. A week is far longer than any plausible retry gap and still
# bounds growth.
TMP_TAKE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def sweep_stale_tmp_takes(max_age_seconds: int = TMP_TAKE_MAX_AGE_SECONDS) -> int:
    """Delete .tmp_takes entries older than max_age_seconds. Returns the
    number removed. Never raises — a sweep failure must not stop the server
    from starting."""
    swept = 0
    try:
        tmp_dir = engine.OUTPUT_DIR / ".tmp_takes"
        if not tmp_dir.is_dir():
            return 0
        cutoff = time.time() - max_age_seconds
        for entry in tmp_dir.iterdir():
            if not entry.is_file() or entry.suffix not in (".part", ".json"):
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    swept += 1
            except OSError:
                continue  # in use / permissions — leave it for the next sweep
    except OSError:
        return swept
    return swept


STARRED_FILE = ".starred.json"


def _read_starred(rec_dir: Path) -> set:
    meta = rec_dir / STARRED_FILE
    if not meta.exists():
        return set()
    try:
        return set(json.loads(meta.read_text()).get("starred", []))
    except (json.JSONDecodeError, OSError):
        return set()


def _write_starred(rec_dir: Path, starred: set) -> None:
    (rec_dir / STARRED_FILE).write_text(json.dumps({"starred": sorted(starred)}))


# V5-B1: dry-take membership needs to survive a rename (renaming a take is
# an existing, expected action — Play Along's Takes tab already supports
# it), but DRY_RE alone only recognizes the auto-generated "<track> - dry
# NN" filename. Same sidecar-JSON idiom as starred above, so a renamed dry
# take (e.g. to "Good attempt") doesn't silently vanish from Rate My Take's
# takes list the moment its filename stops matching the regex.
DRY_TAKES_FILE = ".dry_takes.json"


def _read_dry_takes(rec_dir: Path) -> set:
    meta = rec_dir / DRY_TAKES_FILE
    if not meta.exists():
        return set()
    try:
        return set(json.loads(meta.read_text()).get("dry", []))
    except (json.JSONDecodeError, OSError):
        return set()


def _write_dry_takes(rec_dir: Path, dry_takes: set) -> None:
    (rec_dir / DRY_TAKES_FILE).write_text(json.dumps({"dry": sorted(dry_takes)}))


# Caches the last Rate My Take result per take filename, so reopening the
# tab (or just picking a take you already scored while comparing a few)
# shows the existing rating/heatmap instantly instead of re-running
# score_take — same sidecar-JSON idiom as starred/dry_takes above, and
# same "survive a rename" requirement (see svc_recording_rename). Deleting
# a take removes its entry and its heatmap file (see svc_recording_discard)
# rather than leaving an orphaned rating pointing at a file that no longer
# exists.
RATINGS_FILE = ".rate_ratings.json"


def _json_default(o):
    """json.dumps default= hook for numpy scalars. Scoring results carry
    values straight out of librosa/numpy math, and while np.float64
    happens to subclass Python float (so json accepts it silently),
    np.float32 and the integer types do NOT — a real user hit
    "TypeError: Object of type float32 is not JSON serializable" scoring
    an .m4a take, from a np.float32 that survived into the response.
    .item() converts any numpy scalar to its plain Python equivalent;
    everything genuinely unserializable still raises as before."""
    if hasattr(o, "item") and callable(o.item):
        return o.item()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _read_ratings(rec_dir: Path) -> dict:
    meta = rec_dir / RATINGS_FILE
    if not meta.exists():
        return {}
    try:
        return json.loads(meta.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _write_ratings(rec_dir: Path, ratings: dict) -> None:
    # default=_json_default: the payload is score_take output — numpy
    # scalars included (see _json_default).
    (rec_dir / RATINGS_FILE).write_text(json.dumps(ratings, indent=2, default=_json_default))


def svc_recordings_list(track: str) -> dict:
    """VD-02: every take for a track, inline-playable and starrable — ends
    the round-trip to Finder/QuickTime for every review."""
    rec_dir = recordings_dir_for(track)
    takes = []
    if rec_dir.exists():
        starred = _read_starred(rec_dir)
        dry_takes = _read_dry_takes(rec_dir)
        ratings = _read_ratings(rec_dir)
        for f in sorted(rec_dir.iterdir()):
            if f.is_file() and not f.name.startswith("."):
                takes.append({
                    "filename": f.name, "path": str(f), "size": f.stat().st_size,
                    "starred": f.name in starred,
                    # V5-B1: only a "dry" recording (guitar rig only, no
                    # backing track baked in) is valid input for Rate My
                    # Take — see DRY_RE's comment for why a regular take
                    # scores meaninglessly high regardless of performance.
                    # The sidecar is the real source of truth (survives a
                    # rename — see svc_recording_rename); the regex is only
                    # a fallback for a dry file that predates the sidecar
                    # or was dropped in by hand.
                    "dry": f.name in dry_takes or bool(DRY_RE.search(f.stem)),
                    # Cached Rate My Take result (see RATINGS_FILE's
                    # comment) — None if never scored, so the client can
                    # show a take's last rating instantly on selection
                    # instead of re-running score_take just to compare.
                    # The (potentially large) per-beat "beats" array is
                    # cached server-side for svc_practice_tips to reuse,
                    # but stripped out here — the client-facing takes list
                    # never needed per-beat data, just the summary.
                    "rating": {k: v for k, v in ratings[f.name].items() if k != "beats"} if f.name in ratings else None,
                })
    return {"takes": takes}


def _decode_take_for_scoring(target: Path) -> tuple[Path, tempfile.TemporaryDirectory | None]:
    """Pre-decodes a compressed take (.m4a/.webm/.mp4 — anything libsndfile
    can't open directly) to a temp WAV before it reaches the librosa-based
    scoring code, using find_ffmpeg()'s hardened lookup. librosa's own
    fallback for these formats is audioread, whose ffmpeg backend only
    checks the bare PATH — a GUI-launched .app on macOS doesn't have
    Homebrew's /opt/homebrew/bin there, so scoring an .m4a dry take worked
    from a terminal-launched server and 500'd from the double-clicked app
    (real user report: "Scoring failed: Internal server error" on a
    '... - dry 01.m4a'). Decoding through our own ffmpeg lookup removes the
    audioread dependency entirely. Returns (path_to_score, tempdir_handle);
    the caller must keep the handle alive until scoring is done, and WAV
    (and other libsndfile-native) takes pass straight through untouched."""
    if target.suffix.lower() in (".wav", ".flac", ".aiff", ".aif", ".ogg"):
        return target, None
    tmpdir = tempfile.TemporaryDirectory(prefix="gs_rate_")
    wav_path = Path(tmpdir.name) / (target.stem + ".wav")
    _ffmpeg_convert_to_wav(target, wav_path)
    return wav_path, tmpdir


def svc_rate_score(source_path: str, take_path: str, model: str, stem: str,
                    offset: float, offset_search: float) -> dict:
    """AI Lab's Rate My Take panel — the HTTP-facing twin of cmd_rate
    (backing_track.py), reusing every piece of that CLI spike (score_take,
    refine_offset, trim_beats_to_take_span, _render_rate_heatmap) rather
    than re-implementing any of the scoring math for the browser. Renders
    the heatmap next to the take file and returns a path servable through
    the existing /api/output?path=... route — no new file-serving code."""
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(400, f"No stems found for {input_path.name} with model '{model}'. Separate it first.")
    reference_path = out_dir / f"{stem}.wav"
    if not reference_path.exists():
        raise ApiError(400, f"No '{stem}' stem found for this track/model — this needs a guitar stem.")

    target = Path(take_path).resolve()
    try:
        target.relative_to(engine.OUTPUT_DIR.resolve())
    except ValueError:
        raise ApiError(400, "take_path must be inside output/")
    if not target.exists():
        raise ApiError(404, "Take file not found")

    analysis = engine.ensure_analysis(out_dir)
    beats = analysis.get("beats")

    scoring_target, _tmpdir = _decode_take_for_scoring(target)

    refine_info = None
    if offset_search and offset_search > 0:
        refined = engine.refine_offset(scoring_target, reference_path, offset, search_radius=offset_search)
        refine_info = {"offset": refined["offset"], "quality": refined["quality"], "clipped": refined["clipped"]}
        if not refined["clipped"] and refined["quality"] >= engine.RATE_OFFSET_SEARCH_MIN_QUALITY:
            offset = refined["offset"]
            refine_info["applied"] = True
        else:
            refine_info["applied"] = False

    beats = engine.trim_beats_to_take_span(beats, offset, scoring_target)
    result = engine.score_take(scoring_target, reference_path, beats, offset_sec=offset)
    scored = [b for b in result["beats"] if b["score"] is not None]
    if not scored:
        raise ApiError(400, f"No beats could be scored at offset {offset}s — check the offset and that "
                             f"both files have real audio in them.")

    # A hidden subfolder, not next to the take directly — svc_recordings_list
    # lists every plain file under the recordings dir for the Takes tab, and
    # a heatmap PNG living there would show up as a fake extra "take" (and,
    # since its filename carries the take's own name, could even mismatch
    # the "dry" flag). iterdir() doesn't recurse, so a subfolder is invisible
    # to that listing without needing its own filter there.
    heatmap_dir = target.parent / ".rate_heatmaps"
    heatmap_dir.mkdir(exist_ok=True)
    heatmap_path = heatmap_dir / f"{target.stem}_rate_heatmap.png"
    engine._render_rate_heatmap(result["beats"], heatmap_path, target.name, input_path.name, result["overall_pct"])

    response = {
        "overall_pct": result["overall_pct"],
        "overall_raw": result["overall_raw"],
        "overall_pitch": result["overall_pitch"],
        "overall_timing": result["overall_timing"],
        "scored_count": len(scored),
        "total_count": len(result["beats"]),
        "used_offset": offset,
        "heatmap_path": str(heatmap_path),
        "refine": refine_info,
    }

    # Cache this result under the take's own filename (see RATINGS_FILE's
    # comment) so reopening/comparing takes doesn't need to re-run
    # score_take just to see a rating that was already computed. Re-scoring
    # the same take (e.g. after adjusting the offset) simply overwrites its
    # entry — the cache always reflects the most recent scoring, not the
    # first one. The per-beat "beats" array is cached too (not returned to
    # this endpoint's own caller — see svc_recordings_list, which strips it
    # back out of the listing response) specifically so svc_practice_tips
    # can reuse an already-computed scoring instead of re-running
    # score_take just to get the same take's weak-beat breakdown.
    rec_dir = target.parent
    ratings = _read_ratings(rec_dir)
    ratings[target.name] = {**response, "beats": result["beats"], "scored_at": time.time()}
    _write_ratings(rec_dir, ratings)

    return response


def svc_recording_star(path: str, starred: bool) -> dict:
    target = Path(path).resolve()
    try:
        target.relative_to(engine.OUTPUT_DIR.resolve())
    except ValueError:
        raise ApiError(400, "path must be inside output/")
    if not target.exists():
        raise ApiError(404, "Recording not found")
    rec_dir = target.parent
    current = _read_starred(rec_dir)
    if starred:
        current.add(target.name)
    else:
        current.discard(target.name)
    _write_starred(rec_dir, current)
    return {"ok": True, "starred": starred}


def svc_recording_rename(path: str, new_name: str) -> dict:
    target = Path(path).resolve()
    try:
        target.relative_to(engine.OUTPUT_DIR.resolve())
    except ValueError:
        raise ApiError(400, "path must be inside output/")
    if not target.exists():
        raise ApiError(404, "Recording not found")
    if not new_name:
        raise ApiError(400, "new_name is required")

    stem = safe_name(new_name)
    new_path = target.parent / f"{stem}{target.suffix}"
    if new_path.exists() and new_path != target:
        raise ApiError(409, f"'{new_path.name}' already exists")

    rec_dir = target.parent
    starred = _read_starred(rec_dir)
    was_starred = target.name in starred
    dry_takes = _read_dry_takes(rec_dir)
    # OR with DRY_RE here too (not just the sidecar) — a dry take saved
    # before this sidecar existed, or dropped in by hand, is still "dry" by
    # its current filename and shouldn't lose that the moment it's renamed
    # to something the regex no longer matches.
    was_dry = target.name in dry_takes or bool(DRY_RE.search(target.stem))
    ratings = _read_ratings(rec_dir)
    old_rating = ratings.get(target.name)
    old_name = target.name
    target.rename(new_path)
    if was_starred:
        starred.discard(old_name)
        starred.add(new_path.name)
        _write_starred(rec_dir, starred)
    if was_dry:
        dry_takes.discard(old_name)
        dry_takes.add(new_path.name)
        _write_dry_takes(rec_dir, dry_takes)
    if old_rating:
        # The heatmap file is keyed by the take's own filename stem — a
        # rename means the OLD heatmap would silently orphan (never found
        # again, since a re-score would generate a new one under the new
        # name) unless it's renamed to match right here.
        old_heatmap = Path(old_rating["heatmap_path"]) if old_rating.get("heatmap_path") else None
        new_rating = dict(old_rating)
        if old_heatmap and old_heatmap.exists():
            new_heatmap = old_heatmap.parent / f"{new_path.stem}_rate_heatmap.png"
            old_heatmap.rename(new_heatmap)
            new_rating["heatmap_path"] = str(new_heatmap)
        ratings.pop(old_name, None)
        ratings[new_path.name] = new_rating
        _write_ratings(rec_dir, ratings)

    return {"ok": True, "path": str(new_path), "filename": new_path.name}


def svc_recording_trim(path: str, start_sec: float, end_sec: float) -> dict:
    """VD-03: lossless top/tail trim (ffmpeg -ss/-to, stream copy, no
    re-encode) into a NEW file — the original take is never modified in
    place, matching the acceptance criterion exactly."""
    target = Path(path).resolve()
    try:
        target.relative_to(engine.OUTPUT_DIR.resolve())
    except ValueError:
        raise ApiError(400, "path must be inside output/")
    if not target.exists():
        raise ApiError(404, "Recording not found")
    if end_sec <= start_sec:
        raise ApiError(400, "end_sec must be after start_sec")

    ffmpeg = engine.find_ffmpeg()
    if not ffmpeg:
        raise ApiError(500, "ffmpeg not installed — can't trim")

    base = target.stem
    suffix = 1
    out_path = target.parent / f"{base} (trimmed){target.suffix}"
    while out_path.exists():
        suffix += 1
        out_path = target.parent / f"{base} (trimmed {suffix}){target.suffix}"

    cmd = [ffmpeg, "-y", "-ss", f"{start_sec:.3f}", "-to", f"{end_sec:.3f}",
           "-i", str(target), "-c", "copy", str(out_path)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        out_path.unlink(missing_ok=True)
        raise ApiError(500, f"ffmpeg trim failed: {result.stderr[-500:]}")

    return {"ok": True, "path": str(out_path), "filename": out_path.name}


def svc_recording_finalize(path: str, av_offset_ms: float) -> dict:
    """Lossless remux (-c copy, always) so MediaRecorder's known container
    quirks (missing/odd duration, non-faststart moov atom) get fixed even
    when no A/V offset is set. When an offset IS set, delay the audio input
    by that amount to match the (typically late) video — never destroys the
    original: works on a temp file, only replaces on ffmpeg success."""
    target = Path(path).resolve()
    try:
        target.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        raise ApiError(400, "path must be inside the project directory")
    if not target.exists():
        raise ApiError(404, "Recording not found")

    ffmpeg = engine.find_ffmpeg()
    if not ffmpeg:
        return {"finalized": False, "reason": "ffmpeg not installed"}

    ext = target.suffix.lower()
    tmp_path = target.with_suffix(f".tmp{ext}")
    offset_sec = (av_offset_ms or 0) / 1000.0

    cmd = [ffmpeg, "-y", "-i", str(target)]
    # GP-08: an A/V offset only means anything with a video stream to sync
    # against — recorder.js already always sends 0 for an audio-only take,
    # but "-map 0:v" would fail outright on one if it ever didn't.
    if abs(offset_sec) > 1e-6:
        cmd += ["-itsoffset", f"{offset_sec:.3f}", "-i", str(target), "-map", "0:v", "-map", "1:a"]
    cmd += ["-c", "copy"]
    if ext in (".mp4", ".m4a"):
        cmd += ["-movflags", "+faststart"]
    cmd += [str(tmp_path)]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        tmp_path.unlink(missing_ok=True)
        return {"finalized": False, "reason": f"ffmpeg failed: {result.stderr[-500:]}"}

    tmp_path.replace(target)
    return {"finalized": True, "path": str(target)}


def find_ffprobe() -> str | None:
    """Same robust lookup as engine.find_ffmpeg(), for the one companion
    tool this app didn't previously need — ffprobe normally ships
    alongside ffmpeg in the same install, so a plain PATH/common-location
    check is enough without duplicating find_ffmpeg's own reasoning."""
    found = shutil.which("ffprobe")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe", "/usr/bin/ffprobe"):
        if Path(candidate).exists():
            return candidate
    return None


def _ffprobe_has_video_stream(path: Path) -> bool:
    """social-export-presets-spec.md §1: don't trust the file extension (a
    .webm can be either) — ask ffprobe directly whether this take actually
    has a video stream, so the two crop presets can be refused with a real
    reason on an audio-only take instead of failing deep inside ffmpeg."""
    ffprobe = find_ffprobe()
    if not ffprobe:
        return False  # honest degrade: no ffprobe means "can't confirm video," not "assume yes"
    result = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    return result.returncode == 0 and "video" in result.stdout


_SOCIAL_EXPORT_PRESETS = {
    "9x16": {"suffix": "_9x16.mp4", "needs_video": True,
             "vf": "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)',scale=1080:1920",
             "extra": ["-c:v", "libx264", "-crf", "20", "-c:a", "aac", "-b:a", "192k"]},
    "1x1": {"suffix": "_1x1.mp4", "needs_video": True,
            "vf": "crop='min(iw,ih)':'min(iw,ih)',scale=1080:1080",
            "extra": ["-c:v", "libx264", "-crf", "20", "-c:a", "aac", "-b:a", "192k"]},
    # Loudness only — video (if any) is stream-copied untouched, matching
    # this preset's own name ("normalized for web," not "recropped").
    "web_loudnorm": {"suffix": None, "needs_video": False,
                      "af": f"loudnorm=I={engine.DEFAULT_TARGET_LUFS}:TP=-1.5:LRA=11",
                      "extra": ["-c:v", "copy"]},
}


def svc_export_social(path: str, preset: str) -> dict:
    """Writes a NEW sibling file next to an existing take/riff — never
    overwrites the original (same "work on a temp file, only replace on
    success" caution svc_recording_finalize already uses, just aimed at a
    different destination here). preset in _SOCIAL_EXPORT_PRESETS' keys."""
    if preset not in _SOCIAL_EXPORT_PRESETS:
        raise ApiError(400, f"Unknown preset '{preset}'")
    target = Path(path).resolve()
    try:
        target.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        raise ApiError(400, "path must be inside the project directory")
    if not target.exists():
        raise ApiError(404, "Recording not found")

    spec = _SOCIAL_EXPORT_PRESETS[preset]
    if spec["needs_video"] and not _ffprobe_has_video_stream(target):
        raise ApiError(400, "This take has no video to crop.")

    ffmpeg = engine.find_ffmpeg()
    if not ffmpeg:
        raise ApiError(500, "ffmpeg not found — required to export. Is it installed? (brew install ffmpeg)")

    suffix = spec["suffix"] or f"_web{target.suffix}"
    # Code-review finding: this used to always write the same fixed name, so
    # re-exporting the same preset for the same take (a second try, or after
    # a re-record under the same take name) silently clobbered the earlier
    # export via ffmpeg's own -y flag — no warning, no differently-named
    # file, same "Exported: <filename>" success message either time.
    # svc_recording_trim (this file) already solves exactly this for its own
    # derived output with a "(trimmed N)" disambiguator; mirrors that here.
    dest = target.with_name(target.stem + suffix)
    n = 2
    while dest.exists():
        dest = target.with_name(f"{target.stem} ({n}){suffix}")
        n += 1

    cmd = [ffmpeg, "-y", "-i", str(target)]
    if "vf" in spec:
        cmd += ["-vf", spec["vf"]]
    if "af" in spec:
        cmd += ["-af", spec["af"]]
    cmd += spec["extra"] + [str(dest)]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        dest.unlink(missing_ok=True)
        raise ApiError(500, f"Export failed: {result.stderr[-500:]}")
    return {"ok": True, "path": str(dest), "filename": dest.name}


def svc_recording_discard(path: str) -> dict:
    target = Path(path).resolve()
    try:
        target.relative_to((engine.OUTPUT_DIR).resolve())
    except ValueError:
        raise ApiError(400, "path must be inside output/")
    # Deleting a take (this is also the real "Delete" action, not just the
    # post-recording review discard) shouldn't leave an orphaned Rate My
    # Take rating/heatmap pointing at a file that no longer exists.
    rec_dir = target.parent
    ratings = _read_ratings(rec_dir)
    rating = ratings.pop(target.name, None)
    if rating:
        heatmap = Path(rating["heatmap_path"]) if rating.get("heatmap_path") else None
        if heatmap and heatmap.exists():
            heatmap.unlink()
        _write_ratings(rec_dir, ratings)
    if target.exists():
        target.unlink()
    return {"ok": True}


def svc_reveal(path: str) -> dict:
    target = Path(path).resolve()
    try:
        target.relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        raise ApiError(400, "path must be inside the project directory")
    if not target.exists():
        raise ApiError(404, "Path not found")
    subprocess.run(["open", "-R", str(target)])
    return {"ok": True}


def legacy_project_path(track: str) -> Path:
    return PROJECTS_DIR / f"{safe_name(track)}.json"


def project_path_for(track: str) -> Path:
    """Content-hash-keyed (same content_hash the stem cache already uses,
    XC-03), not filename-keyed — a known v2 gap: renaming a source file
    used to orphan its saved project, since the old scheme kept it under
    the OLD filename with nothing pointing a new selectTrack() call back to
    it. Renaming a file doesn't change its bytes, so hashing it instead
    means the same project is found under either name. Falls back to the
    legacy filename-keyed path if the source file can't be resolved (e.g.
    it's been deleted, not just renamed) — better to still find an existing
    project under the name it was saved as than to report none at all."""
    try:
        return PROJECTS_DIR / f"{content_hash_for_track(track)}.json"
    except ApiError:
        return legacy_project_path(track)


def content_hash_for_track(track: str) -> str:
    return engine.content_hash(resolve_source_path(track))


def svc_load_project(track: str) -> dict:
    path = project_path_for(track)
    if not path.exists():
        # Migration: a project saved under the pre-V3 filename-keyed scheme
        # is still found once here, and gets rewritten under the new
        # hash-keyed path the next time it's saved (svc_save_project always
        # writes to project_path_for, never back to the legacy path).
        legacy = legacy_project_path(track)
        if legacy.exists():
            path = legacy
        else:
            raise ApiError(404, f"No saved project for '{track}'")
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise ApiError(500, f"Could not read project file: {exc}")


def svc_save_project(track: str, project: dict) -> dict:
    path = project_path_for(track)
    path.write_text(json.dumps(project, indent=2))
    return {"ok": True, "path": str(path)}


# GP-02/GP-14: rig presets — unlike per-track projects, these are cross-song
# (a preset is recallable from any song, and a song's project just carries an
# ORDERED LIST of names it wants auto-applied/cycled through — see
# State.rigPresetChain/XC-01), so they
# live in one shared file rather than PROJECTS_DIR's per-track ones. Same
# dumb-blob-store pattern as svc_load_project/svc_save_project: the server
# doesn't interpret a preset's shape at all, just stores whatever dict the
# client sends.
RIG_PRESETS_FILE = PROJECTS_DIR / "_rig_presets.json"


def svc_load_rig_presets() -> dict:
    if not RIG_PRESETS_FILE.exists():
        return {"presets": {}}
    try:
        return json.loads(RIG_PRESETS_FILE.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise ApiError(500, f"Could not read rig presets file: {exc}")


def svc_save_rig_presets(presets: dict) -> dict:
    RIG_PRESETS_FILE.write_text(json.dumps({"presets": presets}, indent=2))
    return {"ok": True}


# V5-R1 (release-v5-spec.md §3/§7): the Lick/Phrasing Assistant's one
# external network dependency in an otherwise fully local/private app —
# opt-in by design. The key lives in this file, never in git (PROJECTS_DIR
# is gitignored — see .gitignore's "per-user saved state" section), and is
# never echoed back to the client once saved (svc_load_settings reports
# only whether one is set, not the key itself) — a locally-run app isn't a
# strong security boundary either way, but there's no reason to make the
# key visible in a browser dev-tools Network tab response on every page
# load when a boolean already answers "is this configured."
SETTINGS_FILE = PROJECTS_DIR / "_settings.json"


# V5-R1 follow-up: a provider picker (Claude/Anthropic, Google AI Studio,
# Groq) rather than one hardcoded provider — Google AI Studio and Groq both
# have a genuinely free tier for a small/fast model, which matters for a
# feature whose whole premise is "cheap enough for casual practice-session
# use." Every provider here still needs its own API key (free tier isn't
# "no key"); settings just grows one optional key per provider instead of
# a single Anthropic-only one. Each provider's own default model is
# next to its LICK_PROVIDERS entry below, not scattered through this file.
LICK_PROVIDERS = {
    "anthropic": {"key_field": "anthropic_api_key", "model": "claude-haiku-4-5-20251001"},
    # "gemini-flash-latest" deliberately, not a dated model string like
    # "gemini-2.5-flash" — real user report: that pinned version got cut
    # off for new API users ("no longer available to new users... update
    # your code to use a newer model") well before its own posted
    # deprecation date. Google maintains this alias to always point at
    # their current fast/cheap tier (Gemini 3.5 Flash as of mid-2026), so
    # it should keep working across their own model rotation instead of
    # needing a code change every time they retire one.
    "google": {"key_field": "google_api_key", "model": "gemini-flash-latest"},
    "groq": {"key_field": "groq_api_key", "model": "llama-3.3-70b-versatile"},
}

# Real user report: Groq's API (fronted by Cloudflare) returned 403 "error
# code: 1010" — a Cloudflare bot block, not a Groq auth/quota error — for a
# request carrying Python urllib's default "Python-urllib/3.x" User-Agent.
# Sent on all three providers' requests (not just Groq's) so none of them
# risk the same block if a provider's own CDN starts fingerprinting on it.
_LICK_HTTP_USER_AGENT = "OrpheusGuitarStudio/5.0 (+lick-ideas)"


def _read_settings_raw() -> dict:
    if not SETTINGS_FILE.exists():
        return {}
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


# TONE3000's publishable key (t3k_pub_...) is the OAuth client_id, not a
# secret: it travels in the browser's authorize URL by design, and the PKCE
# code challenge is what actually protects the flow. So unlike the LLM
# provider keys above — which are real secrets and are only ever reported as
# has_<provider>_key — this one is returned to the client verbatim, because
# the client is the thing that needs it to start the flow.
TONE3000_KEY_FIELD = "tone3000_publishable_key"


# How many NEW captures one "Suggest from this track's guitar stem" run is
# allowed to measure. Not a total: already-scored captures are free and are
# always included, so this is purely a time budget for fresh work. Measured
# cost is ~480ms per capture, so the default 500 is about four minutes on a
# library that has never been scanned, and each later run walks the same
# budget further into the library.
NAM_SUGGEST_SAMPLE_FIELD = "nam_suggest_sample_size"
NAM_SUGGEST_SAMPLE_DEFAULT = 500
NAM_SUGGEST_SAMPLE_MAX = 5000


def svc_load_settings() -> dict:
    raw = _read_settings_raw()
    out = {f"has_{provider}_key": bool(raw.get(info["key_field"])) for provider, info in LICK_PROVIDERS.items()}
    out["tone3000_publishable_key"] = raw.get(TONE3000_KEY_FIELD, "")
    out["nam_suggest_sample_size"] = raw.get(NAM_SUGGEST_SAMPLE_FIELD, NAM_SUGGEST_SAMPLE_DEFAULT)
    return out


def svc_save_nam_suggest_sample(size) -> dict:
    try:
        n = int(size)
    except (TypeError, ValueError):
        raise ApiError(400, "Sample size must be a whole number.")
    # Clamped rather than rejected at the top end: someone typing a big
    # number wants "as much as possible", and the cap is there to stop a
    # typo turning into an hours-long run, not to argue with them.
    if n < 1:
        raise ApiError(400, "Sample size must be at least 1.")
    n = min(n, NAM_SUGGEST_SAMPLE_MAX)
    raw = _read_settings_raw()
    raw[NAM_SUGGEST_SAMPLE_FIELD] = n
    SETTINGS_FILE.write_text(json.dumps(raw, indent=2))
    return {"ok": True, "nam_suggest_sample_size": n}


def svc_save_tone3000_key(publishable_key: str) -> dict:
    key = (publishable_key or "").strip()
    # Fail loudly on a secret key pasted by mistake: t3k_sk_/secret keys must
    # never reach a browser, and silently storing one would put it in every
    # authorize URL. The publishable one is the only kind this flow uses.
    if key and not key.startswith("t3k_pub_"):
        raise ApiError(400, "That doesn't look like a TONE3000 publishable key — it should start with 't3k_pub_'. "
                            "Never paste a secret key here; this one is sent to the browser by design.")
    raw = _read_settings_raw()
    if key:
        raw[TONE3000_KEY_FIELD] = key
    else:
        raw.pop(TONE3000_KEY_FIELD, None)
    SETTINGS_FILE.write_text(json.dumps(raw, indent=2))
    return {"ok": True, "tone3000_publishable_key": key}


def svc_save_provider_key(provider: str, api_key: str) -> dict:
    if provider not in LICK_PROVIDERS:
        raise ApiError(400, f"Unknown provider '{provider}'. Expected one of: {', '.join(LICK_PROVIDERS)}")
    api_key = (api_key or "").strip()
    raw = {}
    if SETTINGS_FILE.exists():
        try:
            raw = json.loads(SETTINGS_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            raw = {}
    key_field = LICK_PROVIDERS[provider]["key_field"]
    if api_key:
        raw[key_field] = api_key
    else:
        raw.pop(key_field, None)  # empty submission clears it, same as any other saved setting
    SETTINGS_FILE.write_text(json.dumps(raw, indent=2))
    return {"ok": True, f"has_{provider}_key": bool(api_key)}


def _load_provider_key(provider: str) -> str:
    if not SETTINGS_FILE.exists():
        return ""
    try:
        raw = json.loads(SETTINGS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return ""
    return (raw.get(LICK_PROVIDERS[provider]["key_field"]) or "").strip()


def _call_anthropic(prompt: str, api_key: str, max_tokens: int = 900) -> str:
    body = json.dumps({
        "model": LICK_PROVIDERS["anthropic"]["model"],
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = Request(
        "https://api.anthropic.com/v1/messages", data=body, method="POST",
        headers={
            "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json",
            "user-agent": _LICK_HTTP_USER_AGENT,
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raise ApiError(exc.code, f"Anthropic API error ({exc.code}): {exc.read().decode('utf-8', errors='replace')[:300]}")
    except URLError as exc:
        raise ApiError(502, f"Couldn't reach the Anthropic API: {exc.reason}")
    return "".join(b.get("text", "") for b in payload.get("content", []) if b.get("type") == "text")


def _call_google(prompt: str, api_key: str, max_tokens: int = 2048) -> str:
    model = LICK_PROVIDERS["google"]["model"]
    # Real user report: replies were truncated to a single sentence.
    # gemini-flash-latest is a "thinking" model that spends part of
    # maxOutputTokens on invisible reasoning tokens before writing the
    # visible answer — one sample burned 709 of a 900 token budget on
    # thinking, leaving the actual reply to hit MAX_TOKENS after a
    # sentence or two. thinkingConfig.thinkingBudget=0 is rejected by
    # this model (400 INVALID_ARGUMENT), so use the minimum allowed
    # budget of 1 instead, plus a larger ceiling as headroom.
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": max_tokens,
            "thinkingConfig": {"thinkingBudget": 1},
        },
    }).encode("utf-8")
    req = Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
        data=body, method="POST",
        headers={"content-type": "application/json", "user-agent": _LICK_HTTP_USER_AGENT},
    )
    try:
        with urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raise ApiError(exc.code, f"Google AI Studio error ({exc.code}): {exc.read().decode('utf-8', errors='replace')[:300]}")
    except URLError as exc:
        raise ApiError(502, f"Couldn't reach Google AI Studio: {exc.reason}")
    candidates = payload.get("candidates") or []
    if not candidates:
        raise ApiError(502, f"Google AI Studio returned no suggestion (possibly blocked by a safety filter): {payload}")
    parts = candidates[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts)


def _call_groq(prompt: str, api_key: str, max_tokens: int = 900) -> str:
    # OpenAI-compatible chat completions shape.
    body = json.dumps({
        "model": LICK_PROVIDERS["groq"]["model"],
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = Request(
        "https://api.groq.com/openai/v1/chat/completions", data=body, method="POST",
        headers={
            "authorization": f"Bearer {api_key}", "content-type": "application/json",
            "user-agent": _LICK_HTTP_USER_AGENT,
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raise ApiError(exc.code, f"Groq API error ({exc.code}): {exc.read().decode('utf-8', errors='replace')[:300]}")
    except URLError as exc:
        raise ApiError(502, f"Couldn't reach the Groq API: {exc.reason}")
    choices = payload.get("choices") or []
    return choices[0]["message"]["content"] if choices else ""


def _summarize_chord_progression(chords: list, max_runs: int = 40) -> str:
    """Collapses consecutive identical (root, quality) beats into runs (same
    idiom as the chord lane's own rendering) and lists them in order — the
    LLM gets the song's actual chord changes, not a beat-by-beat wall of
    duplicates. Capped at max_runs to keep the prompt (and cost) small for a
    long song with lots of changes; a spike judging usefulness doesn't need
    the last chorus repeated back to it."""
    if not chords:
        return ""
    runs = []
    for c in chords:
        if not c.get("root") or c.get("quality") == "N":
            continue
        symbol = c["root"] + ("" if c["quality"] == "maj" else "m" if c["quality"] == "min" else c["quality"])
        if runs and runs[-1] == symbol:
            continue
        runs.append(symbol)
    if len(runs) > max_runs:
        runs = runs[:max_runs] + ["..."]
    return " - ".join(runs)


def svc_lick_suggest(source_path: str, model: str, genre: str, provider: str) -> dict:
    """V5-R1's research spike (release-v5-spec.md §3), delivered as an AI
    Lab panel rather than CLI-only — same underlying judgment call either
    way ("does this read as genuinely useful, specific-to-this-song
    phrasing advice, or generic filler"), just a faster way for the user to
    actually run it against real songs and judge honestly. Sends only
    derived musical data (key/tempo/chord progression + an optional
    free-text style tag) — never raw audio — per §7's privacy posture.

    `provider` picks which of LICK_PROVIDERS actually gets called — same
    prompt either way, since the gate question ("is this genuinely useful
    phrasing advice") doesn't change with which model answers it."""
    api_key = _load_provider_key_or_raise(provider)
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(400, f"No stems found for {input_path.name} with model '{model}'. Separate it first.")
    key, bpm, progression = _song_theory_or_raise(out_dir)

    genre = (genre or "").strip()
    genre_line = f"- Style/genre: {genre}\n" if genre else ""
    prompt = (
        "You are an experienced guitar teacher giving practical lead-guitar phrasing advice.\n\n"
        "Song info:\n"
        f"- Key: {key['key']} {key['mode']}\n"
        f"- Tempo: {bpm:.0f} BPM\n"
        f"- Chord progression (in order): {progression}\n"
        f"{genre_line}\n"
        "Give 2-4 concrete, specific phrasing ideas for a guitar solo over this progression — target notes to "
        "land on over specific chords, call-and-response shapes, or a technique to try at a particular point. "
        "Avoid generic advice (e.g. \"use the pentatonic scale\") unless it's tied to a specific moment in THIS "
        "progression. Feel free to go into real detail on each idea rather than a bare one-liner — aim for "
        "roughly 250-400 words total.\n\n"
        f"{_NO_BAR_NUMBER_INSTRUCTION}\n\n{_FORMATTING_INSTRUCTION}"
    )

    caller = {"anthropic": _call_anthropic, "google": _call_google, "groq": _call_groq}[provider]
    text = caller(prompt, api_key)
    result = {
        "suggestion": text.strip(),
        "key": f"{key['key']} {key['mode']}",
        "bpm": round(bpm, 1),
        "progression": progression,
        "genre": genre,
        "provider": provider,
    }
    _save_ai_assistant_result(source_path, "lickideas", result)
    return result


def _load_provider_key_or_raise(provider: str) -> str:
    if provider not in LICK_PROVIDERS:
        raise ApiError(400, f"Unknown provider '{provider}'. Expected one of: {', '.join(LICK_PROVIDERS)}")
    api_key = _load_provider_key(provider)
    if not api_key:
        raise ApiError(400, f"No {provider} API key saved yet — add one in AI Lab's AI Assistant panel first.")
    return api_key


def _song_theory_or_raise(out_dir: Path) -> tuple:
    analysis = engine.ensure_analysis(out_dir)
    key = analysis.get("key")
    bpm = analysis.get("bpm")
    progression = _summarize_chord_progression(analysis.get("chords") or [])
    if not key or not bpm or not progression:
        raise ApiError(400, "This song needs a detected key, tempo, and chord progression first — run analysis "
                             "(open it in the Mixer) first.")
    return key, bpm, progression


# Real user report: plain-paragraph LLM output rendered as "a jumble of
# wrapped text" in the UI — the app already preserves newlines the model
# sends (see #ailab-lick-suggestion's white-space:pre-wrap CSS, now shared
# across all five modes' output elements), so the actual fix has two
# halves: this instruction gets the model to actually send line breaks
# between distinct points, not just longer unbroken paragraphs.
_FORMATTING_INSTRUCTION = (
    "Format your answer as short paragraphs or a list, with a line break between each distinct point (not one "
    "dense wrapped paragraph) — this is displayed in a UI that preserves your line breaks as-is."
)

_NO_BAR_NUMBER_INSTRUCTION = (
    "Important: you have no bar/measure or timing information beyond whatever timestamps are explicitly given "
    "above. Do NOT invent specific bar or measure numbers (e.g. \"bar 7\", \"bars 9-14\") — you have no real "
    "information about where those fall. Refer to moments by chord name/context or the given timestamps instead "
    "(e.g. \"over the A7 to B7 change\", \"around 0:45\")."
)


def _format_mmss(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _summarize_weak_beats(beats: list, max_regions: int = 3) -> str:
    """Turns score_take's per-beat breakdown into a short text summary of
    a take's weakest moments — the same read a guitarist already gets off
    the Rate My Take heatmap, handed to an LLM as text instead of a color,
    so Practice Tips can ground its suggestions in this take's actual weak
    spots rather than generic technique advice. Contiguous low-scoring
    beats (within 3s of each other) are merged into one region rather than
    listed beat-by-beat, and only the lowest-scoring regions are kept —
    every reasonably-good take still has *some* weakest beats, but the
    point is calling out what's actually worth practicing, not everything
    that scored under some fixed number."""
    scored = [b for b in beats if b["score"] is not None]
    if len(scored) < 3:
        return ""
    sorted_scores = sorted(b["score"] for b in scored)
    threshold = sorted_scores[len(sorted_scores) // 3]  # bottom third of this take's own beats
    weak = sorted([b for b in scored if b["score"] <= threshold], key=lambda b: b["time"])
    if not weak:
        return ""

    regions = []
    current = [weak[0]]
    for b in weak[1:]:
        if b["time"] - current[-1]["time"] <= 3.0:
            current.append(b)
        else:
            regions.append(current)
            current = [b]
    regions.append(current)

    regions.sort(key=lambda r: sum(b["score"] for b in r) / len(r))
    regions = regions[:max_regions]
    regions.sort(key=lambda r: r[0]["time"])

    lines = []
    for r in regions:
        pitch = sum(b["pitch"] for b in r) / len(r)
        timing = sum(b["timing"] for b in r) / len(r)
        weak_side = "timing" if timing < pitch else "pitch" if pitch < timing else "pitch and timing"
        lines.append(f"- {_format_mmss(r[0]['time'])}-{_format_mmss(r[-1]['time'])}: weaker {weak_side} "
                     f"(pitch {pitch * 100:.0f}%, timing {timing * 100:.0f}%)")
    return "\n".join(lines)


def svc_practice_tips(source_path: str, take_path: str, model: str, stem: str,
                       offset: float, offset_search: float, provider: str) -> dict:
    """AI Assistant's Practice Tips mode (release-v5-spec.md §4) — the one
    mode that's more than Lick Ideas with a different prompt: grounds its
    prompt in *this take's own* Rate My Take result (score_take's per-beat
    breakdown), not just the song's static key/chords/tempo, so the
    suggestions are supposed to trace back to this take's actual weak
    spots.

    Reuses a cached Rate My Take scoring (see RATINGS_FILE) when one
    exists at the same offset, rather than re-running score_take on a take
    that's already been scored — real user feedback: re-scoring here was
    pointless work when Rate My Take had already done it seconds earlier
    with the client-prefilled offset (see aiLabTipsOnTakeSelectChange).
    Only reused when offset_search is off and the requested offset matches
    the cached one — a deliberately changed offset (or an offset-search
    request) means the user wants a fresh scoring, not the cached one."""
    api_key = _load_provider_key_or_raise(provider)
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(400, f"No stems found for {input_path.name} with model '{model}'. Separate it first.")
    reference_path = out_dir / f"{stem}.wav"
    if not reference_path.exists():
        raise ApiError(400, f"No '{stem}' stem found for this track/model — this needs a guitar stem.")
    key, bpm, progression = _song_theory_or_raise(out_dir)

    target = Path(take_path).resolve()
    try:
        target.relative_to(engine.OUTPUT_DIR.resolve())
    except ValueError:
        raise ApiError(400, "take_path must be inside output/")
    if not target.exists():
        raise ApiError(404, "Take file not found")

    cached = _read_ratings(target.parent).get(target.name)
    reusable = bool(
        cached and cached.get("beats") is not None and (not offset_search or offset_search <= 0)
        and abs(cached.get("used_offset", float("inf")) - offset) < 0.01
    )
    if reusable:
        result_beats = cached["beats"]
        overall_pct = cached["overall_pct"]
    else:
        analysis = engine.ensure_analysis(out_dir)
        beats = analysis.get("beats")
        scoring_target, _tmpdir = _decode_take_for_scoring(target)
        if offset_search and offset_search > 0:
            refined = engine.refine_offset(scoring_target, reference_path, offset, search_radius=offset_search)
            if not refined["clipped"] and refined["quality"] >= engine.RATE_OFFSET_SEARCH_MIN_QUALITY:
                offset = refined["offset"]
        beats = engine.trim_beats_to_take_span(beats, offset, scoring_target)
        fresh_result = engine.score_take(scoring_target, reference_path, beats, offset_sec=offset)
        result_beats = fresh_result["beats"]
        overall_pct = fresh_result["overall_pct"]

    scored = [b for b in result_beats if b["score"] is not None]
    if not scored:
        raise ApiError(400, f"No beats could be scored at offset {offset}s — check the offset and that "
                             f"both files have real audio in them.")

    weak_regions = _summarize_weak_beats(result_beats)
    weak_line = (f"Weakest moments in this take (lower pitch/timing agreement vs. the reference):\n{weak_regions}\n\n"
                 if weak_regions else "")
    prompt = (
        "You are an experienced guitar teacher giving practical practice advice on a specific recorded take.\n\n"
        "Song info:\n"
        f"- Key: {key['key']} {key['mode']}\n"
        f"- Tempo: {bpm:.0f} BPM\n"
        f"- Chord progression (in order): {progression}\n\n"
        f"{weak_line}"
        "Give 2-3 concrete practice exercises tied to this take's actual weak moments above (if any are listed) — "
        "e.g. slowing down a specific passage with a metronome, isolating a technique at a specific timestamp, "
        "a targeted repetition drill. If no weak moments are listed, say the take was solid throughout rather than "
        "inventing a problem. Avoid generic advice (e.g. \"practice more\") that isn't tied to a specific moment "
        "above. Explain each exercise in enough detail to actually act on it, not just name it — "
        "aim for roughly 250-400 words total.\n\n"
        f"{_NO_BAR_NUMBER_INSTRUCTION}\n\n{_FORMATTING_INSTRUCTION}"
    )

    caller = {"anthropic": _call_anthropic, "google": _call_google, "groq": _call_groq}[provider]
    text = caller(prompt, api_key)
    result = {
        "suggestion": text.strip(),
        "key": f"{key['key']} {key['mode']}",
        "bpm": round(bpm, 1),
        "progression": progression,
        "weak_regions": weak_regions,
        "overall_pct": overall_pct,
        "reused_cached_scoring": reusable,
        "take_path": str(target),
        "provider": provider,
    }
    _save_ai_assistant_result(source_path, "practicetips", result)
    return result


def svc_transcribe_tab(source_path: str, model: str, stem: str, tuning: str,
                       start_sec, end_sec) -> dict:
    """Audio -> Guitar Pro tab notes (research/audio-to-tab-spec.md).

    Returns a note list with string/fret already assigned; the client turns
    that into an actual .gp via alphaTab's Gp7Exporter (the writer lives
    there, not here). Deliberately a plain function of a stem + the cached
    beat grid, so it can be re-run on a different section or tuning without
    re-separating anything.
    """
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(400, "Separate this song first — the tab is generated from its isolated guitar stem.")

    # Which file is "the guitar" is not always a file literally called
    # guitar.wav. An imported stem pack (multi-stem-import-spec.md) keeps
    # whatever names the source files had, and the app already has a way for
    # the user to nominate one — GP-16's guitarStemOverride, which Rate My
    # Take and Suggest a Tone honour via resolvedGuitarStemName() on the
    # client. This endpoint hardcoded a name list and so refused those packs
    # outright; now the caller's nominated stem is tried first, through
    # resolve_stem_file so a CUSTOM stem (which lives in the track-scoped
    # dir, not this model's out_dir) resolves too.
    stem_path = None
    tried = []
    for name in ([stem] if stem else []) + ["guitar_lead", "guitar", "other"]:
        if not name or name in tried:
            continue
        tried.append(name)
        try:
            stem_path = resolve_stem_file(source_path, model, name)
            break
        except ApiError:
            continue
    if stem_path is None:
        raise ApiError(400,
            "No guitar stem found for this song. If this is an imported stem pack, mark one of its "
            "stems as the guitar with the guitar button on its mixer lane — the same one Rate My Take "
            "and Suggest a Tone use — then try again.")

    analysis = engine.ensure_analysis(out_dir) or {}
    beats = analysis.get("beats") or []
    if not beats:
        raise ApiError(400, "No beat grid for this song — the tab's rhythm is quantised against it. "
                            "Re-run analysis, or pick a song where beats were detected.")

    result = engine.transcribe_stem_to_tab(
        stem_path, beats, tuning=tuning or "E standard",
        start_sec=start_sec, end_sec=end_sec,
    )
    result["stem"] = stem_path.stem
    result["bpm"] = analysis.get("bpm")
    return result


def svc_song_structure(source_path: str, model: str) -> dict:
    """SS-1 (ai-lab-song-structure-spec.md): the deterministic part-by-part
    structural summary for the AI Lab Song Structure tab. No LLM, no key
    needed — pure function of the cached analysis + stems. Requires the song to
    be separated (it's about *this* audio's detected structure); returns
    {"parts": None} when there were no confident sections to describe, which
    the UI shows as "no clear structure detected" rather than an error."""
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(400, "Separate this song first — Song Structure maps the parts of its stems.")
    result = engine.song_structure(out_dir)
    if not result:
        return {"parts": None}
    # SS-2: attach a previously-generated LLM annotation when it still matches
    # the current section count. A re-analysis can change how many sections
    # were found, which would make the index-keyed annotation stale — so drop
    # it rather than mis-labelling the wrong parts.
    cached = _load_ai_assistant_cache_all().get(content_hash_for_track(source_path), {}).get("songstructure")
    if cached and cached.get("part_count") == len(result.get("parts") or []):
        result["annotation"] = cached.get("annotation")
        result["annotation_provider"] = cached.get("provider")
    return result


def _find_balanced_json_object(t: str) -> str:
    """Real user report (Claude specifically failing where Google/Groq
    succeeded): the naive 'first { to last }' extraction breaks the moment a
    reply has ANY trailing prose that itself contains a brace (Claude is more
    prone to add closing commentary despite being told not to) — the last '}'
    then belongs to that trailing text, not the JSON object, so the sliced
    string is garbage. This instead walks from the first '{' counting brace
    depth (correctly ignoring braces inside quoted strings, including escaped
    quotes) until depth returns to zero — the true end of the outermost
    object — and simply returns the original text if no complete object is
    found (e.g. genuinely truncated mid-generation), so json.loads still fails
    with a clear parse error rather than silently mis-slicing."""
    start = t.find("{")
    if start < 0:
        return t
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(t)):
        ch = t[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return t[start:i + 1]
    return t  # unbalanced (likely truncated) — let json.loads report it


def _extract_json(text: str):
    """Best-effort JSON out of an LLM reply: strip any markdown code fence,
    isolate the outermost {…} by brace-depth (see _find_balanced_json_object),
    then try a strict parse first. Only if THAT fails does it retry with two
    repairs for LLM JSON quirks seen in practice — curly/smart quotes swapped
    in for straight ones (Claude does this in prose fields more than Google/
    Groq did) and trailing commas before a closing bracket — kept as a
    fallback rather than always-applied so they can never corrupt a reply
    that already parsed correctly. Raises (caught by the caller) if it still
    won't parse, so a mangled reply becomes a clean 'try again' rather than a
    500."""
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*", "", t)
        t = re.sub(r"\s*```$", "", t.strip())
    t = _find_balanced_json_object(t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        repaired = t.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'})
        repaired = re.sub(r",(\s*[}\]])", r"\1", repaired)
        return json.loads(repaired)


def svc_song_structure_annotate(source_path: str, model: str, provider: str) -> dict:
    """SS-2 (ai-lab-song-structure-spec.md §4.2): the LLM enrichment pass over
    the deterministic Song Structure map. The detected sections (boundaries,
    chords, keys, dynamics) are given data the model may only *annotate by
    index* — it names each part, says what the guitar does, rates difficulty,
    flags signature parts, and suggests a learning order, but must not invent
    sections/bars/times (same grounding lesson as the Lick Ideas bar-number
    fix). Result is cached per track (keyed to the section count so a
    re-analysis invalidates it)."""
    api_key = _load_provider_key_or_raise(provider)
    input_path = resolve_source_path(source_path)
    out_dir = engine.track_stem_dir(input_path, model)
    if not engine.has_cached_stems(out_dir):
        raise ApiError(400, "Separate this song first.")
    structure = engine.song_structure(out_dir)
    if not structure or not structure.get("parts"):
        raise ApiError(400, "No detected song structure to annotate for this track.")

    info = svc_load_track_info(source_path)
    artist, title = info["artist"], info["title"]
    if not artist and not title:
        raise ApiError(400, "Add this song's Artist/Title in the AI Assistant tab first — the AI needs to know what "
                            "song this is to name its parts.")

    parts, song = structure["parts"], structure["song"]
    song_key = song.get("key")
    song_key_str = f"{song_key['key']} {song_key['mode']}" if song_key else "unknown"
    lines = []
    for p in parts:
        k = p.get("key")
        kstr = f"{k['key']} {k['mode']}" if k else "unclear"
        dyn = p.get("dynamics") or {}
        stems = ", ".join(dyn.get("active_stems") or []) or "—"
        lines.append(
            f"  [{p['index']}] repeats-as={p.get('label')} | {p.get('bars')} bars | "
            f"chords: {p.get('progression') or '(none detected)'} ({p.get('progression_roman') or '—'}) | "
            f"tonal centre: {kstr} | playing: {stems} ({dyn.get('loudness')})")
    sections_text = "\n".join(lines)

    prompt = (
        "You are a guitar teacher writing a part-by-part learning guide for one specific song. Below are the "
        "song's sections AS DETECTED FROM THE AUDIO by an analysis tool: the boundaries, bar counts, chords, keys "
        "and which instruments play are GIVEN DATA. Annotate ONLY these exact sections, by their index number — do "
        "NOT invent sections, bar numbers or times, do not renumber them, and keep the same count.\n\n"
        f"Song: {title or '(title unknown)'} by {artist or '(artist unknown)'}\n"
        f"Detected key: {song_key_str}, tempo {round(song.get('tempo') or 0)} BPM\n"
        f"Detected sections (sections with repeats-as=X that share a letter are the same part recurring):\n"
        f"{sections_text}\n\n"
        "Respond with ONLY a JSON object of exactly this shape — your entire reply must be nothing but this JSON, "
        "starting with { and ending with }: no markdown code fence, no preamble like \"Here is the JSON\", no "
        "closing remarks or explanation after it. The JSON must be strictly valid: use straight double-quote "
        "characters only (never curly/smart quotes), escape any double-quote that appears inside a string value "
        "(e.g. when naming a lyric or nicknamed section), and never leave a trailing comma before a closing } or ].\n"
        '{"parts":[{"index":<int matching a section above>,'
        '"name":"<Intro|Verse|Pre-chorus|Chorus|Bridge|Solo|Instrumental|Breakdown|Outro|etc>",'
        '"guitar_role":"<one short phrase: what the guitar mainly does here — e.g. strummed open chords, '
        'palm-muted power chords, fingerpicked arpeggio, single-note riff, lead/solo>",'
        '"technique":"<one short phrase: the key technique or feel to nail here>",'
        '"difficulty":"<beginner|intermediate|advanced>",'
        '"signature":<true only if this is an iconic/signature part (main riff, the hook), else false>,'
        '"variation":"<short note ONLY if this repeat differs from an earlier same-letter part, else empty string>"}],'
        '"song":{"tuning":"<e.g. E standard, Drop D, Eb standard>","capo":"<fret number or none>",'
        '"form":"<one line naming the overall form>",'
        '"learning_order":[<the section indices in a sensible order to learn them, most foundational first>],'
        '"notes":"<1-2 sentences for a learner; mention here if the real song\'s known structure differs from these '
        'detected boundaries rather than changing the sections>"}}\n\n'
        "Base part names on the real song where you know it, cross-checked against the detected chords and repeats; "
        "if unsure, use a sensible generic name. Keep every string short.\n\n" + _REAL_WORLD_KNOWLEDGE_CAVEAT)

    caller = {"anthropic": _call_anthropic, "google": _call_google, "groq": _call_groq}[provider]
    # Real user report: Claude's reply failed to parse where Google/Groq's
    # didn't, for the same prompt/song. Claude tends to be the most verbose of
    # the three, and 1600 tokens is tight for 6+ parts each with a name, role,
    # technique and variation note plus the song-level fields — a reply that
    # runs long enough gets cut off mid-JSON, which no amount of parsing
    # cleverness can recover (there's no closing brace to find). Raised well
    # past what even a wordy reply for a long song needs, cheap for an
    # on-demand feature.
    text = caller(prompt, api_key, max_tokens=4000)
    try:
        annotation = _extract_json(text)
    except Exception:
        snippet = text.strip()[:160].replace("\n", " ")
        raise ApiError(502, "The AI's reply wasn't valid JSON — try again, or a different provider. "
                             f"(reply started: {snippet!r})")

    result = {
        "annotation": annotation, "part_count": len(parts),
        "provider": provider, "caveat": _REAL_WORLD_KNOWLEDGE_CAVEAT,
    }
    _save_ai_assistant_result(source_path, "songstructure", result)
    return result


def _optional_song_theory(source_path: str, model: str) -> tuple:
    """Same data as _song_theory_or_raise, but never raises — This Track/
    This Artist/Ask AI (release-v5-spec.md §4a) are useful even for a song
    that's never been separated/analyzed (real-world background doesn't
    need any local audio analysis at all), so locally-derived context is
    optional bonus grounding here, not a hard requirement like it is for
    Lick Ideas/Practice Tips."""
    try:
        input_path = resolve_source_path(source_path)
        out_dir = engine.track_stem_dir(input_path, model)
        if not engine.has_cached_stems(out_dir):
            return None, None, None
        return _song_theory_or_raise(out_dir)
    except ApiError:
        return None, None, None


TRACK_INFO_FILE = PROJECTS_DIR / "_track_info.json"


def _guess_artist_title_from_filename(track: str) -> tuple:
    """Best-effort only, never trusted blindly — real filenames in this
    project have been messy (e.g. "Empty_Rooms__Gary_Moore.mp3__dry_03.m4a").
    Library convention (per user) is "Artist - Title"; if the cleaned
    filename contains a " - " separator we split on the first one,
    otherwise there's no reliable way to tell artist from title so we
    return the whole cleaned name as the title guess and no artist guess.
    The user always confirms/edits the actual Artist/Title fields; this is
    only a prefill hint."""
    name = re.sub(r"\.\w+__(dry|Good|Bad)(_\d+)?(\.\w+)?$", "", Path(track).name)
    stem = Path(name).stem
    cleaned = re.sub(r"[_\s]+", " ", stem).strip()
    if " - " in cleaned:
        artist, title = cleaned.split(" - ", 1)
        return artist.strip(), title.strip()
    return "", cleaned


def _load_track_info_all() -> dict:
    if not TRACK_INFO_FILE.exists():
        return {}
    try:
        return json.loads(TRACK_INFO_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def svc_load_track_info(track: str) -> dict:
    info = _load_track_info_all().get(content_hash_for_track(track), {})
    guessed_artist, guessed_title = _guess_artist_title_from_filename(track)
    return {
        "artist": info.get("artist", ""),
        "title": info.get("title", ""),
        "guessed_artist": guessed_artist,
        "guessed_title": guessed_title,
    }


def svc_save_track_info(track: str, artist: str, title: str) -> dict:
    key = content_hash_for_track(track)
    all_info = _load_track_info_all()
    all_info[key] = {"artist": (artist or "").strip(), "title": (title or "").strip()}
    TRACK_INFO_FILE.write_text(json.dumps(all_info, indent=2))
    return all_info[key]


# Real user feedback: every AI Assistant mode's answer disappeared the
# moment you switched modes or closed/reopened AI Lab, forcing a re-run
# (a real LLM call, not free) just to see something you'd already asked
# for. Same content-hash-keyed sidecar idiom as TRACK_INFO_FILE, one entry
# per (track, mode) holding that mode's last full result dict — overwritten
# on every fresh run, not accumulated as history.
AI_ASSISTANT_CACHE_FILE = PROJECTS_DIR / "_ai_assistant_cache.json"


def _load_ai_assistant_cache_all() -> dict:
    if not AI_ASSISTANT_CACHE_FILE.exists():
        return {}
    try:
        return json.loads(AI_ASSISTANT_CACHE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _save_ai_assistant_result(track: str, mode: str, result: dict) -> None:
    key = content_hash_for_track(track)
    all_cache = _load_ai_assistant_cache_all()
    all_cache.setdefault(key, {})[mode] = {**result, "cached_at": time.time()}
    AI_ASSISTANT_CACHE_FILE.write_text(json.dumps(all_cache, indent=2))


def svc_load_ai_assistant_cache(track: str) -> dict:
    """Every mode's last cached result for this track in one call (the
    panel needs all 5 on open, not just whichever mode happens to be
    active first) — None per mode if it's never been run for this track."""
    key = content_hash_for_track(track)
    cached = _load_ai_assistant_cache_all().get(key, {})
    return {mode: cached.get(mode) for mode in
            ("lickideas", "askai", "practicetips", "thistrack", "thisartist")}


# This Track/This Artist (release-v5-spec.md §4a) ask the model for
# real-world facts about a real band/guitarist from its own training data —
# a genuinely different trust boundary from every other mode here, which
# only ever reasons over data this app itself computed. This caveat is
# both sent to the model (as an explicit instruction, including the
# no-verbatim-lyrics rule) and returned to the client for display as a
# standing disclaimer, not folded silently into the answer text.
_REAL_WORLD_KNOWLEDGE_CAVEAT = (
    "This draws on general knowledge about real artists/songs, not anything computed from local audio — treat "
    "specific claims (dates, quotes, gear, credits, chart/performance details) as a starting point to verify, not "
    "a citation. Do not reproduce full song lyrics verbatim — commentary and short-fragment quoting only. If "
    "you're not confident about a specific claim, say so rather than stating it as fact."
)


def svc_this_track(source_path: str, model: str, provider: str) -> dict:
    """AI Assistant's This Track mode (release-v5-spec.md §4a)."""
    api_key = _load_provider_key_or_raise(provider)
    info = svc_load_track_info(source_path)
    artist, title = info["artist"], info["title"]
    if not artist and not title:
        raise ApiError(400, "Add this song's Artist/Title above first — needed to look anything up.")

    key, bpm, progression = _optional_song_theory(source_path, model)
    known_line = f"- Song: {title or '(title not given)'} by {artist or '(artist not given)'}\n"
    analysis_line = (
        f"- Detected key: {key['key']} {key['mode']}, tempo {bpm:.0f} BPM, chord progression: {progression}\n"
        if key else ""
    )
    prompt = (
        "You are a knowledgeable music historian and guitar teacher. Give background on this specific song.\n\n"
        f"{known_line}{analysis_line}\n"
        "Cover, briefly: band/release background; technical notes (tie these to the detected key/tempo/progression "
        "above if given); the writing process and lyrical meaning where it's actually publicly known and not "
        "disputed (do NOT quote full lyrics verbatim); one or two notable performances/recordings worth hearing; "
        "and a couple of similar songs or solos worth checking out. Go into real detail on each of these rather "
        "than a one-line mention — aim for roughly 350-500 words total. For the song's structure and feel, give "
        "ONE SENTENCE only (a listener's-eye overview, not a part-by-part breakdown) — a separate feature already "
        "maps the song's actual parts in detail from its own audio, so don't spend length duplicating that here.\n\n"
        f"{_REAL_WORLD_KNOWLEDGE_CAVEAT}\n\n{_FORMATTING_INSTRUCTION}"
    )

    caller = {"anthropic": _call_anthropic, "google": _call_google, "groq": _call_groq}[provider]
    text = caller(prompt, api_key)
    result = {
        "info": text.strip(), "artist": artist, "title": title,
        "caveat": _REAL_WORLD_KNOWLEDGE_CAVEAT, "provider": provider,
    }
    _save_ai_assistant_result(source_path, "thistrack", result)
    return result


def svc_this_artist(source_path: str, model: str, provider: str) -> dict:
    """AI Assistant's This Artist mode (release-v5-spec.md §4a)."""
    api_key = _load_provider_key_or_raise(provider)
    info = svc_load_track_info(source_path)
    artist, title = info["artist"], info["title"]
    if not artist:
        raise ApiError(400, "Add this song's Artist above first — needed to look anything up.")

    prompt = (
        "You are a knowledgeable guitar historian and gear expert. Give background on this guitarist's playing "
        "and gear, using the song below as context where relevant.\n\n"
        f"- Guitarist/artist: {artist}\n"
        f"- Song: {title or '(not given)'}\n\n"
        "Cover their general gear (amps, pedals, guitars) and how it's shaped their tone; their playing "
        "style and signature licks/techniques; and gear hints specific enough to point toward a NAM amp/pedal "
        "capture worth trying (e.g. \"closest to a certain amp/pedal combination\") — not a promise of exact "
        "tone-matching, just a more informed starting point than guessing blind. Go into real detail on each of "
        "these rather than a one-line mention — aim for roughly 350-500 words total.\n\n"
        f"{_REAL_WORLD_KNOWLEDGE_CAVEAT}\n\n{_FORMATTING_INSTRUCTION}"
    )

    caller = {"anthropic": _call_anthropic, "google": _call_google, "groq": _call_groq}[provider]
    text = caller(prompt, api_key)
    result = {
        "info": text.strip(), "artist": artist, "title": title,
        "caveat": _REAL_WORLD_KNOWLEDGE_CAVEAT, "provider": provider,
    }
    _save_ai_assistant_result(source_path, "thisartist", result)
    return result


def svc_ask_ai(source_path: str, model: str, question: str, provider: str) -> dict:
    """AI Assistant's Ask AI mode (release-v5-spec.md §4a) — absorbs the
    original Explain This (single-shot Q&A, no retained history — still a
    deliberate scope cut, not an oversight), broadened with the user's own
    guardrail persona: answer questions about this music/track/artist or
    music theory in general, and actually decline anything else rather
    than answer it anyway."""
    question = (question or "").strip()
    if not question:
        raise ApiError(400, "Ask a question first.")

    api_key = _load_provider_key_or_raise(provider)
    info = svc_load_track_info(source_path)
    artist, title = info["artist"], info["title"]
    key, bpm, progression = _optional_song_theory(source_path, model)

    context_lines = []
    if artist or title:
        context_lines.append(f"- Song: {title or '(title not given)'} by {artist or '(artist not given)'}")
    if key:
        context_lines.append(f"- Detected key: {key['key']} {key['mode']}, tempo {bpm:.0f} BPM, "
                              f"chord progression: {progression}")
    context = ("\n".join(context_lines) + "\n\n") if context_lines else ""

    prompt = (
        "You are a world-leading music theorist, historian, and virtuoso guitar player. Answer questions about "
        "music theory, this specific track, or this artist. If a question is unrelated to music, this track, or "
        "this artist, politely decline and say you're scoped to music-related questions only — do not answer "
        "unrelated questions anyway.\n\n"
        f"{context}"
        f"Question: {question}\n\n"
        "Give a thorough, informative answer rather than a bare minimum one — go into real detail and use "
        "concrete examples where they help, aiming for roughly 250-400 words unless the question is genuinely "
        "simple enough that padding it out would be artificial.\n\n"
        f"{_NO_BAR_NUMBER_INSTRUCTION}\n\n{_REAL_WORLD_KNOWLEDGE_CAVEAT}\n\n{_FORMATTING_INSTRUCTION}"
    )

    caller = {"anthropic": _call_anthropic, "google": _call_google, "groq": _call_groq}[provider]
    text = caller(prompt, api_key)
    result = {
        "answer": text.strip(), "artist": artist, "title": title,
        "key": (f"{key['key']} {key['mode']}" if key else None),
        "bpm": (round(bpm, 1) if bpm else None),
        "progression": progression,
        "question": question,
        "caveat": _REAL_WORLD_KNOWLEDGE_CAVEAT, "provider": provider,
    }
    _save_ai_assistant_result(source_path, "askai", result)
    return result


# V4-F3: playlists/setlists — same shared-blob pattern as rig presets above.
# A playlist doesn't own the tracks it lists (just their filenames as they
# appear in input/); per-song state (mix, rig, loop, markers) still lives
# entirely in that song's own project (svc_load_project/svc_save_project) —
# a playlist is just an ordering, never a copy of a song's settings. The
# server doesn't validate that a listed track still exists in input/; a
# renamed/deleted source file just makes that row fail to select, same as
# a stale Library entry would.
PLAYLISTS_FILE = PROJECTS_DIR / "_playlists.json"


def svc_load_playlists() -> dict:
    if not PLAYLISTS_FILE.exists():
        return {"playlists": {}}
    try:
        return json.loads(PLAYLISTS_FILE.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise ApiError(500, f"Could not read playlists file: {exc}")


def svc_save_playlists(playlists: dict) -> dict:
    PLAYLISTS_FILE.write_text(json.dumps({"playlists": playlists}, indent=2))
    return {"ok": True}


# ---------------------------------------------------------------------------
# Tab View (orpheus-tabview-spec.md, adapted): Guitar Pro tab files
# (gp3/gp4/gp5/gpx) are a fundamentally different asset from a separated
# audio track — no stems, no mix, no rig — so they get their own library
# under tabs/ (parallel to input/) and their own sidecar metadata file,
# rather than being shoehorned into svc_tracks/the song Library.
#
# Title/artist aren't parsed server-side (the original spec suggested
# pyguitarpro) — alphaTab, the client-side rendering library this screen
# already needs to load the file at all, parses that same metadata for
# free as part of loading the score. Reusing that avoids a whole second
# GP-file parser (a new Python dependency) just to duplicate a read the
# client was already going to do; the client PUTs the parsed title/artist
# back via svc_tab_set_metadata once alphaTab's scoreLoaded fires.
# ---------------------------------------------------------------------------

TAB_EXTS = (".gp3", ".gp4", ".gp5", ".gpx", ".gp")
TAB_LIBRARY_FILE = PROJECTS_DIR / "_tab_library.json"


def _load_tab_library() -> dict:
    if not TAB_LIBRARY_FILE.exists():
        return {"tabs": {}, "playlists": {}}
    try:
        data = json.loads(TAB_LIBRARY_FILE.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise ApiError(500, f"Could not read tab library file: {exc}")
    data.setdefault("tabs", {})
    data.setdefault("playlists", {})
    return data


def _save_tab_library(data: dict) -> None:
    TAB_LIBRARY_FILE.write_text(json.dumps(data, indent=2))


def svc_tabs_list() -> dict:
    """Every .gp* file under tabs/, cross-referenced with the sidecar's
    title/artist (missing until the client's first load reports them —
    see the module comment above) — same "plain directory listing, no
    separate registration step" pattern as svc_nam_models. A library entry
    for a file that's been deleted from disk by hand is dropped silently
    rather than surfaced as an error, same spirit as a stale playlist
    entry elsewhere in this file."""
    library = _load_tab_library()
    on_disk = {p.name for p in TABS_DIR.iterdir() if p.is_file() and p.suffix.lower() in TAB_EXTS}
    tabs = []
    for name in sorted(on_disk):
        meta = library["tabs"].get(name, {})
        tabs.append({
            "name": name,
            "title": meta.get("title", ""),
            "artist": meta.get("artist", ""),
            # So the client knows not to overwrite a hand-picked name with
            # the .gp file's embedded title — see onTabScoreLoaded.
            "user_named": bool(meta.get("user_named")),
        })
    return {"tabs": tabs, "playlists": library["playlists"]}


# ---------------------------------------------------------------------------
# Tab search (Songsterr) — FIND ONLY, never fetch.
#
# There is no sanctioned API anywhere for downloading Guitar Pro files.
# Ultimate Guitar has no public API at all; Songsterr has an open search
# endpoint but its terms say content "may not be distributed, modified,
# transmitted, reused, downloaded, reposted, copied" without written
# permission, and every .gp downloader in the wild is a scraper working
# against those terms. So this proxies SEARCH only and hands back a link —
# the user obtains the tab themselves, through Songsterr, and imports it
# with the drop zone like any other file. No download path exists here on
# purpose; adding one is not a missing feature, it is the line.
#
# Proxied server-side rather than called from the browser for two reasons:
# songsterr.com sends no CORS headers for this endpoint, and going through
# here means one place to set a truthful User-Agent and to fail politely.
#
# The response shape is normalised defensively: it could not be verified
# against the live service from the development container (every request
# 403'd through its egress proxy), so rather than hard-code one guess,
# _normalize_songsterr_hits accepts the shapes this endpoint is documented
# and reported to return and passes the raw payload back when it recognises
# none of them — so a shape change shows up as something debuggable rather
# than as a silent empty list.
# ---------------------------------------------------------------------------
SONGSTERR_SEARCH_URL = "https://www.songsterr.com/a/ra/songs.json?pattern={}"
_TAB_SEARCH_USER_AGENT = "OrpheusGuitarStudio/1.0 (local practice app; tab search, no downloading)"


def _normalize_songsterr_hits(payload) -> list:
    """Best-effort flatten of whatever the search endpoint returns.

    Handles a bare list of songs, and a dict wrapping one under a few
    plausible keys. Artist may be a nested object or a plain string.
    """
    rows = payload
    if isinstance(payload, dict):
        for key in ("songs", "results", "data", "items"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
        else:
            rows = []
    if not isinstance(rows, list):
        return []

    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        artist = row.get("artist")
        if isinstance(artist, dict):
            artist = artist.get("name") or artist.get("nameWithoutThePrefix") or ""
        artist = artist or row.get("artistName") or ""
        title = row.get("title") or row.get("name") or ""
        song_id = row.get("id") or row.get("songId")
        if not (title or artist):
            continue
        # Songsterr's canonical per-song URL is /a/wsa/<slug>-tab-s<id>; the
        # id alone is enough for it to resolve, and building the slug
        # ourselves would be guesswork.
        url = f"https://www.songsterr.com/a/wa/song?id={song_id}" if song_id else "https://www.songsterr.com/"
        out.append({
            "id": song_id, "title": str(title), "artist": str(artist), "url": url,
            "has_chords": bool(row.get("chordsPresent") or row.get("hasChords")),
        })
    return out


def svc_tab_search(query: str) -> dict:
    query = (query or "").strip()
    if not query:
        raise ApiError(400, "Type something to search for.")
    req = Request(
        SONGSTERR_SEARCH_URL.format(quote(query)),
        headers={"user-agent": _TAB_SEARCH_USER_AGENT, "accept": "application/json"},
    )
    try:
        with urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise ApiError(exc.code, f"Songsterr search returned {exc.code}. Their search endpoint is not a "
                                f"contracted API and can change or block requests without notice.")
    except URLError as exc:
        raise ApiError(502, f"Couldn't reach Songsterr: {exc.reason}")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise ApiError(502, "Songsterr didn't return JSON — their search endpoint has probably changed.")
    hits = _normalize_songsterr_hits(payload)
    out = {"results": hits, "source": "songsterr"}
    if not hits:
        # Distinguish "nothing matched" from "we no longer understand the
        # response" — those need very different follow-up.
        out["unrecognized_shape"] = bool(payload) and not isinstance(payload, list)
        out["raw_preview"] = raw[:400]
    return out


def svc_tab_upload(filename: str, data: bytes) -> dict:
    if not data:
        raise ApiError(400, "Empty upload")
    name = safe_name(filename)
    if Path(name).suffix.lower() not in TAB_EXTS:
        raise ApiError(400, f"'{name}' isn't a Guitar Pro tab file ({'/'.join(TAB_EXTS)})")
    dest = TABS_DIR / name
    dest.write_bytes(data)
    return {"name": name, "size": len(data)}


def resolve_tab_file(filename: str) -> Path:
    """Same containment check as resolve_nam_file/resolve_ir_file — filename
    only (no nested folders, unlike the NAM/IR library), so safe_name's
    directory-component stripping is enough on its own here."""
    path = TABS_DIR / safe_name(filename)
    if not path.exists():
        raise ApiError(404, f"No tab file named '{filename}'")
    return path


def svc_tab_set_metadata(filename: str, title: str, artist: str) -> dict:
    name = safe_name(filename)
    library = _load_tab_library()
    existing = library["tabs"].get(name, {})
    entry = {"title": (title or "").strip(), "artist": (artist or "").strip()}
    if existing.get("user_named"):
        # This tab was renamed by hand. The client reports the .gp file's own
        # embedded title on every load, which would silently undo that rename
        # the next time the tab was opened — keep the user's name, but still
        # take the artist, which they didn't choose.
        entry["title"] = existing.get("title", "")
        entry["user_named"] = True
    library["tabs"][name] = entry
    _save_tab_library(library)
    return {"ok": True}


def svc_tab_rename(filename: str, new_name: str) -> dict:
    old_path = resolve_tab_file(filename)
    new_name_safe = safe_name(new_name)
    if not Path(new_name_safe).suffix:
        new_name_safe += old_path.suffix
    new_path = TABS_DIR / new_name_safe
    if new_path.exists() and new_path != old_path:
        raise ApiError(409, f"'{new_name_safe}' already exists")
    old_path.rename(new_path)
    library = _load_tab_library()
    # The library list shows the sidecar's `title` when there is one (see
    # tabDisplayLabel in tabview.js), and that title comes from the metadata
    # embedded INSIDE the .gp file, not from the filename. So renaming the
    # file alone changed nothing the user could see — the row kept showing
    # the tab's embedded title while the rename dialog, which reads the
    # filename, showed the new one. Renaming is an explicit naming act, so
    # it now sets the displayed title too, and marks the entry user_named so
    # the next score load doesn't overwrite it back (see svc_tab_set_metadata).
    entry = library["tabs"].pop(filename, {})
    entry["title"] = Path(new_name_safe).stem
    entry["user_named"] = True
    library["tabs"][new_name_safe] = entry
    for tracks in library["playlists"].values():
        for i, t in enumerate(tracks):
            if t == filename:
                tracks[i] = new_name_safe
    _save_tab_library(library)
    return {"name": new_name_safe}


def svc_tab_delete(filename: str) -> dict:
    path = resolve_tab_file(filename)
    path.unlink()
    library = _load_tab_library()
    library["tabs"].pop(filename, None)
    for tracks in library["playlists"].values():
        if filename in tracks:
            tracks.remove(filename)
    _save_tab_library(library)
    return {"ok": True}


def svc_tab_save_playlists(playlists: dict) -> dict:
    library = _load_tab_library()
    library["playlists"] = playlists
    _save_tab_library(library)
    return {"ok": True}


# V4-F4: practice log — honest numbers, no gamification (streaks, badges,
# goals). Content-hash-keyed like projects/analysis, so a renamed song
# keeps its history. The client (app.js's practice-time accumulator) sends
# small periodic increments while the backing track is actually playing
# rather than one lump sum at the end, so a crash or a closed tab loses at
# most the last few seconds, not the whole session.
PRACTICE_LOG_FILE = PROJECTS_DIR / "_practice_log.json"


def _read_practice_log() -> dict:
    if not PRACTICE_LOG_FILE.exists():
        return {}
    try:
        return json.loads(PRACTICE_LOG_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


# A session is a run of flush increments with no gap between them bigger
# than this — comfortably above the ~15-20s cadence flushPracticeLog (app.js)
# flushes at during continuous play, but short enough that stepping away to
# a DIFFERENT song for a few minutes (or longer) starts a new row rather
# than silently padding the last one.
SESSION_STITCH_GAP_SEC = 120
# `continuous=True` (app.js) means the player never actually switched to and
# practiced a different song between this flush and the last one for this
# same track — just paused, or the periodic flush cadence happened to land
# a while apart. That's still "the same song played over again without
# switching to a new session," so it gets a much longer allowance instead
# of the short one above — capped, not unlimited, so leaving a tab open for
# days without ever touching another song doesn't merge unrelated sittings
# together into one absurd row.
SESSION_CONTINUOUS_MAX_GAP_SEC = 4 * 3600
PRACTICE_SESSIONS_MAX = 500  # per track — oldest sessions drop off past this


def svc_practice_log_add(track: str, seconds: float, continuous: bool = False) -> dict:
    if seconds <= 0:
        raise ApiError(400, "seconds must be positive")
    if seconds > 300:
        # A single increment this large means the client-side accumulator
        # logic is wrong (or being poked directly), not a real 5-minute-long
        # animation-frame gap — refuse rather than silently trust it.
        raise ApiError(400, "seconds increment too large — expected a short periodic tick")
    digest = engine.content_hash(resolve_source_path(track))
    log = _read_practice_log()
    entry = log.get(digest, {"seconds": 0.0, "last_practiced": None, "track_name": track})
    entry["seconds"] = entry.get("seconds", 0.0) + seconds
    now = time.time()
    entry["last_practiced"] = now
    entry["track_name"] = track  # keeps the display name fresh across renames

    sessions = entry.setdefault("sessions", [])
    allowed_gap = SESSION_CONTINUOUS_MAX_GAP_SEC if continuous else SESSION_STITCH_GAP_SEC
    if sessions and now - sessions[-1]["end"] <= allowed_gap:
        sessions[-1]["end"] = now
        sessions[-1]["seconds"] += seconds
    else:
        sessions.append({"start": now - seconds, "end": now, "seconds": seconds})
    if len(sessions) > PRACTICE_SESSIONS_MAX:
        del sessions[:-PRACTICE_SESSIONS_MAX]

    log[digest] = entry
    PRACTICE_LOG_FILE.write_text(json.dumps(log, indent=2))
    return {"ok": True, "seconds": entry["seconds"], "last_practiced": entry["last_practiced"]}


def svc_practice_sessions(track: str) -> dict:
    """Session-by-session practice history for one track (most recent
    first), for the Play Along practice-log card — the cumulative total
    svc_tracks already exposes is one running number, this is the log
    entries that add up to it."""
    digest = engine.content_hash(resolve_source_path(track))
    log = _read_practice_log()
    entry = log.get(digest, {})
    sessions = sorted(entry.get("sessions", []), key=lambda s: s["start"], reverse=True)
    for s in sessions:
        s["id"] = _session_id(s)
    return {
        "sessions": sessions,
        "seconds": entry.get("seconds", 0.0),
        "last_practiced": entry.get("last_practiced"),
    }


# A session has no explicit stored id — it's derived from its own start
# time (ms resolution comfortably beats SESSION_STITCH_GAP_SEC's 120s, so
# two sessions can never collide) instead, so nothing needed backfilling
# for the sessions already on disk before rating/notes/delete existed.
def _session_id(session: dict) -> str:
    return str(round(session["start"] * 1000))


PRACTICE_RATINGS = ("crap", "bad", "ok", "good", "awesome")


def _find_session_entry(track: str, session_id: str) -> tuple[dict, dict, list]:
    """Returns (log, entry, sessions) with `entry`/`sessions` being the
    live objects inside `log` — callers mutate the returned session dict
    in place, then just re-serialize `log`, same pattern _read_practice_log
    callers already use elsewhere in this file."""
    digest = engine.content_hash(resolve_source_path(track))
    log = _read_practice_log()
    entry = log.get(digest)
    if not entry:
        raise ApiError(404, "No practice history for this track")
    sessions = entry.get("sessions", [])
    target = next((s for s in sessions if _session_id(s) == session_id), None)
    if target is None:
        raise ApiError(404, "Practice session not found")
    return log, entry, target


def svc_practice_session_update(track: str, session_id: str, rating, notes) -> dict:
    if rating is not None and rating not in PRACTICE_RATINGS:
        raise ApiError(400, f"rating must be one of: {', '.join(PRACTICE_RATINGS)}")
    if notes is not None and len(notes) > 60:
        raise ApiError(400, "notes must be 60 characters or fewer")
    # target is the actual dict object living inside log[digest]["sessions"]
    # (a list lookup, not a copy) — mutating it in place already updates
    # log, so writing log back out below is all persistence needs.
    log, _entry, target = _find_session_entry(track, session_id)
    if rating is not None:
        target["rating"] = rating
    if notes is not None:
        target["notes"] = notes
    PRACTICE_LOG_FILE.write_text(json.dumps(log, indent=2))
    return {"ok": True, "id": session_id, "rating": target.get("rating"), "notes": target.get("notes", "")}


def svc_practice_session_delete(track: str, session_id: str) -> dict:
    log, entry, target = _find_session_entry(track, session_id)
    entry["sessions"] = [s for s in entry["sessions"] if _session_id(s) != session_id]
    # Deleting a session (e.g. a bogus/accidental one) drops its seconds
    # from the cumulative total too — same "honest numbers" spirit as the
    # rest of the practice log, not a running total that outlives the
    # entries it's supposed to add up from.
    entry["seconds"] = max(0.0, entry.get("seconds", 0.0) - target.get("seconds", 0.0))
    PRACTICE_LOG_FILE.write_text(json.dumps(log, indent=2))
    return {"ok": True, "seconds": entry["seconds"]}


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "GuitarStudio/2.0"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.address_string()} - {fmt % args}\n")

    # -- helpers --------------------------------------------------------

    def _send_json(self, status: int, payload: dict) -> None:
        # default=_json_default: scoring/analysis responses can carry numpy
        # scalars (np.float32 is not a float subclass — see _json_default).
        body = json.dumps(payload, default=_json_default).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # Same reasoning as _send_file's no-store: this app is actively
        # developed against a running server, and a stale cached API
        # response (e.g. /api/nam_models missing a field a newer client
        # expects) has already caused real confusion once.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # Generous enough for a full multitrack stem zip or NAM/IR upload, tight
    # enough to bound how much memory a single request body can claim before
    # _read_body() reads it all into one bytes object.
    MAX_BODY_SIZE = 2 * 1024 ** 3  # 2 GiB

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0))
        if length > self.MAX_BODY_SIZE:
            raise ApiError(413, "Request body too large")
        return self.rfile.read(length) if length else b""

    def _read_json_body(self) -> dict:
        content_type = self.headers.get("Content-Type", "")
        if content_type and not content_type.split(";")[0].strip() == "application/json":
            # Browsers only skip the CORS preflight for a fixed list of
            # "simple" Content-Types (text/plain, form-urlencoded,
            # multipart/form-data) — none of them is application/json. A
            # cross-origin page can still put a JSON-shaped body on the wire
            # under one of those simple types to dodge that preflight, so
            # _check_origin() alone isn't enough; requiring the exact
            # Content-Type our own frontend already sends (see Api.post in
            # app.js) closes that gap without affecting legitimate callers.
            raise ApiError(415, "Expected Content-Type: application/json")
        body = self._read_body()
        if not body:
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            raise ApiError(400, "Invalid JSON body")

    def _check_origin(self) -> None:
        # Loopback, unauthenticated server (see module docstring): the only
        # thing standing between a malicious web page and this API is that a
        # browser sending a request on the page's behalf identifies where it
        # came from. Reject cross-origin POSTs at this single choke point
        # rather than patching each route — a request with neither header is
        # let through (same-origin fetches from our own frontend always send
        # Origin; this also covers the CLI/API usage documented in CLI.md).
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if not host or not origin:
            return
        origin_host = urlparse(origin).netloc
        if origin_host and origin_host != host:
            raise ApiError(403, "Cross-origin request rejected")

    def _query(self):
        parsed = urlparse(self.path)
        return parsed.path, {k: v[0] for k, v in parse_qs(parsed.query).items()}

    _RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")
    _SEND_FILE_CHUNK = 256 * 1024

    def _send_file(self, file_path: Path, cacheable: bool = False) -> None:
        """V3-E4: streams in fixed-size chunks (was read_bytes() — the whole
        file, hundreds of MB for a stem, loaded into memory per request) and
        honors Range (stems and exported takes are the multi-hundred-MB
        files that actually benefit — a <video> take couldn't seek without
        it, and re-selecting a track re-downloaded every stem in full every
        time).

        cacheable=True is for artifacts that never change underneath an
        existing path once written — stems (keyed by content hash) and
        .nam/.ir library files — safe to let the browser cache hard instead
        of re-fetching hundreds of MB on every track/model reselect. Default
        False covers both app source via _serve_static (the browser reloads
        it live during development — see the no-store reasoning that used
        to live here and still applies) and /api/output (exported mixes sit
        at a fixed, re-exportable filename, so caching those hard would
        serve a stale mix after a re-export).
        """
        file_size = file_path.stat().st_size
        content_type, _ = mimetypes.guess_type(str(file_path))
        start, end, status = 0, file_size - 1, 200

        range_header = self.headers.get("Range")
        if range_header and file_size > 0:
            m = self._RANGE_RE.match(range_header)
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else file_size - 1
                else:
                    # Suffix range ("bytes=-500" == last 500 bytes).
                    start = max(0, file_size - int(m.group(2)))
                if start >= file_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
                end = min(end, file_size - 1)
                status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        if cacheable:
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            # This app is actively developed against a running server — a
            # cached stale copy of a .js file (especially an AudioWorklet
            # module, which only re-registers on a full page reload) has
            # already caused real confusion once. Not worth any browser
            # cache ambiguity for a single-user local app.
            self.send_header("Cache-Control", "no-store")
        self.end_headers()

        try:
            with file_path.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(self._SEND_FILE_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # Range makes this routine now — a <video> seek or a track
            # reselect that supersedes an in-flight stem fetch both abort
            # the underlying connection mid-stream. Headers are already
            # sent at this point, so there's nothing left to report back;
            # just stop, don't let it read as a server error.
            pass

    def _serve_static(self, path: str) -> None:
        rel = path.lstrip("/") or "index.html"
        file_path = (STATIC_DIR / rel).resolve()
        try:
            file_path.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._send_json(400, {"error": "Invalid static path"})
            return
        if not file_path.exists() or not file_path.is_file():
            # A missing file that names an extension is a missing ASSET, and
            # answering those with index.html and a 200 actively misleads:
            # the caller gets HTML dressed as success. That cost real time
            # twice while chasing the live-input memory leak — a worklet
            # addModule failed as the unexplained "Unable to load a worklet's
            # module" (Chrome refusing HTML), and a console
            # fetch(...).then(eval) died on "Unexpected token '<'" — in both
            # cases the honest answer was simply that the file was not there.
            # Extensionless paths still fall back, so deep links into the
            # single-page app keep working.
            if Path(rel).suffix:
                self._send_json(404, {"error": f"Not found: {rel}"})
                return
            file_path = STATIC_DIR / "index.html"
            if not file_path.exists():
                self._send_json(404, {"error": "Not found"})
                return
        self._send_file(file_path)

    # -- routing ----------------------------------------------------------

    def do_GET(self):
        path, query = self._query()
        try:
            if path == "/api/models":
                return self._send_json(200, svc_models())
            if path == "/api/tracks":
                return self._send_json(200, svc_tracks())
            if path == "/api/list_stems":
                result = svc_list_stems(query.get("source_path", ""),
                                        query.get("model", engine.DEFAULT_MODEL))
                return self._send_json(200, result)
            if path == "/api/separate_status":
                result = svc_separate_status(query.get("source_path", ""),
                                              query.get("model", engine.DEFAULT_MODEL))
                return self._send_json(200, result)
            if path == "/api/project":
                result = svc_load_project(query.get("track", ""))
                return self._send_json(200, result)
            if path == "/api/trackinfo":
                result = svc_load_track_info(query.get("track", ""))
                return self._send_json(200, result)
            if path == "/api/aiassistant/cache":
                result = svc_load_ai_assistant_cache(query.get("track", ""))
                return self._send_json(200, result)
            if path == "/api/stem":
                stem_path = resolve_stem_file(query.get("source_path", ""),
                                               query.get("model", engine.DEFAULT_MODEL),
                                               query.get("stem", ""))
                return self._send_file(stem_path, cacheable=True)
            if path == "/api/output":
                # Not cacheable=True: unlike stems/.nam/.ir (genuinely
                # content-addressed or static library files), this path also
                # serves exported mixes at a fixed, re-exportable filename
                # (resolve_output_path defaults to "backing_track.<fmt>" per
                # track) — a re-export would otherwise serve the browser's
                # stale cached copy of the old one. Video takes served
                # through this same route (unique "take NN" filenames, never
                # overwritten) would benefit from hard caching too, but
                # there's no cheap way to tell the two apart by path alone
                # here, so this stays no-store; Range (always sent, see
                # _send_file) is what actually fixes take-seeking regardless.
                out_path = resolve_output_file(query.get("path", ""))
                return self._send_file(out_path)
            if path == "/api/nam_models":
                return self._send_json(200, svc_nam_models())
            if path == "/api/nam_model_file":
                return self._send_file(resolve_nam_file(query.get("filename", "")), cacheable=True)
            if path == "/api/ir_models":
                return self._send_json(200, svc_ir_models())
            if path == "/api/ir_model_file":
                return self._send_file(resolve_ir_file(query.get("filename", "")), cacheable=True)
            if path == "/api/recordings":
                return self._send_json(200, svc_recordings_list(query.get("track", "")))
            if path == "/api/exported_tracks":
                return self._send_json(200, svc_exported_tracks(query.get("track", "")))
            if path == "/api/practice_sessions":
                return self._send_json(200, svc_practice_sessions(query.get("track", "")))
            if path == "/api/rig_presets":
                return self._send_json(200, svc_load_rig_presets())
            if path == "/api/playlists":
                return self._send_json(200, svc_load_playlists())
            if path == "/api/settings":
                return self._send_json(200, svc_load_settings())
            if path == "/api/tabs":
                return self._send_json(200, svc_tabs_list())
            if path == "/api/tabs/search":
                return self._send_json(200, svc_tab_search(query.get("query", "")))
            if path == "/api/tabs/file":
                return self._send_file(resolve_tab_file(query.get("filename", "")), cacheable=True)
            if path.startswith("/api/"):
                return self._send_json(404, {"error": f"Unknown route: {path}"})
            return self._serve_static(path)
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except SystemExit as exc:
            # Symmetry with do_POST, which has caught this since the chunked
            # -upload work. SystemExit derives from BaseException, NOT
            # Exception, so the catch-all below does not see it: an engine
            # helper calling sys.exit() mid-request would return NO RESPONSE
            # AT ALL (verified — the connection just closes), which reads in
            # the UI as an unexplained network failure rather than the real
            # reason. That is exactly the undiagnosable-from-the-UI failure
            # the catch-all below was written to eliminate.
            #
            # No GET route reaches a sys.exit()-capable engine function today
            # (the three that can — run_demucs_backend,
            # run_audio_separator_backend, write_audio — are all behind POST).
            # This is closing the trap, not fixing a live bug: without it the
            # first GET route to touch one of those helpers regresses to a
            # silent dead connection with nothing pointing at the cause.
            self._send_json(500, {"error": str(exc.code) if exc.code else "Engine error"})
        except Exception as exc:
            traceback.print_exc()
            # Name the actual failure — the server's own terminal isn't
            # visible from a double-clicked .app, so a bare "Internal
            # server error" left real bugs (e.g. the .m4a scoring decode
            # failure) undiagnosable from the UI side.
            self._send_json(500, {"error": f"Internal server error: {type(exc).__name__}: {exc}"})

    def do_POST(self):
        path, _ = self._query()
        try:
            self._check_origin()

            if path == "/api/import":
                _, query = self._query()
                filename = query.get("filename", "")
                result = svc_import(filename, self._read_body())
                return self._send_json(200, result)

            if path == "/api/import_stem_zip":
                _, query = self._query()
                filename = query.get("filename", "")
                result = svc_import_stem_zip(self._read_body(), filename)
                return self._send_json(200, result)

            if path == "/api/nam/upload":
                _, query = self._query()
                result = svc_nam_upload(query.get("filename", ""), self._read_body())
                return self._send_json(200, result)

            if path == "/api/ir/upload":
                _, query = self._query()
                result = svc_ir_upload(query.get("filename", ""), self._read_body())
                return self._send_json(200, result)

            if path == "/api/rip/save":
                _, query = self._query()
                result = svc_rip_save(query.get("filename", ""), query.get("src_ext", "webm"), self._read_body())
                return self._send_json(200, result)

            if path == "/api/separate":
                body = self._read_json_body()
                result = svc_separate(body.get("source_path", ""),
                                       body.get("model", engine.DEFAULT_MODEL),
                                       bool(body.get("force", False)))
                return self._send_json(200, result)

            if path == "/api/stem/rename":
                body = self._read_json_body()
                result = svc_stem_rename(body.get("source_path", ""),
                                          body.get("model", engine.DEFAULT_MODEL),
                                          body.get("stem", ""),
                                          body.get("new_label", ""))
                return self._send_json(200, result)

            if path == "/api/stem/remove":
                body = self._read_json_body()
                result = svc_stem_remove(body.get("source_path", ""),
                                          body.get("model", engine.DEFAULT_MODEL),
                                          body.get("stem", ""))
                return self._send_json(200, result)

            if path == "/api/custom_stem":
                _, query = self._query()
                result = svc_add_custom_stem(query.get("source_path", ""),
                                              query.get("filename", ""),
                                              self._read_body())
                return self._send_json(200, result)

            if path == "/api/custom_stem/remove":
                body = self._read_json_body()
                result = svc_remove_custom_stem(body.get("source_path", ""), body.get("stem", ""))
                return self._send_json(200, result)

            if path == "/api/split_guitar":
                body = self._read_json_body()
                result = svc_split_guitar(body.get("source_path", ""),
                                           body.get("model", "htdemucs_6s"),
                                           body.get("stem", "guitar"),
                                           body.get("method", engine.DEFAULT_SPLIT_METHOD))
                return self._send_json(200, result)

            if path == "/api/mix":
                body = self._read_json_body()
                mute_ranges = {
                    stem: [tuple(span) for span in spans]
                    for stem, spans in body.get("mute_ranges", {}).items()
                }
                result = svc_mix(body.get("source_path", ""),
                                  body.get("model", engine.DEFAULT_MODEL),
                                  body.get("gains", {}),
                                  mute_ranges,
                                  float(body.get("target_lufs", engine.DEFAULT_TARGET_LUFS)),
                                  body.get("output_name", ""),
                                  body.get("format", "wav"),
                                  bool(body.get("normalize", True)),
                                  float(body.get("max_boost_db", engine.DEFAULT_MAX_BOOST_DB)),
                                  body.get("offsets", {}))
                return self._send_json(200, result)

            if path == "/api/recording/save":
                _, query = self._query()
                result = svc_recording_save(query.get("track", ""), query.get("ext", "webm"),
                                             self._read_body(), query.get("prefix", "take"))
                return self._send_json(200, result)

            if path == "/api/recording/append":
                _, query = self._query()
                result = svc_recording_append(query.get("token", ""), self._read_body())
                return self._send_json(200, result)

            if path == "/api/recording/commit":
                _, query = self._query()
                result = svc_recording_commit(query.get("token", ""), query.get("track", ""),
                                               query.get("ext", "webm"), query.get("prefix", "take"))
                return self._send_json(200, result)

            if path == "/api/recording/discard_token":
                _, query = self._query()
                result = svc_recording_discard_token(query.get("token", ""))
                return self._send_json(200, result)

            if path == "/api/recording/finalize":
                body = self._read_json_body()
                result = svc_recording_finalize(body.get("path", ""), float(body.get("av_offset_ms", 0) or 0))
                return self._send_json(200, result)

            if path == "/api/recording/discard":
                body = self._read_json_body()
                result = svc_recording_discard(body.get("path", ""))
                return self._send_json(200, result)

            if path == "/api/recording/export_social":
                body = self._read_json_body()
                result = svc_export_social(body.get("path", ""), body.get("preset", ""))
                return self._send_json(200, result)

            if path == "/api/recording/star":
                body = self._read_json_body()
                result = svc_recording_star(body.get("path", ""), bool(body.get("starred", True)))
                return self._send_json(200, result)

            if path == "/api/recording/rename":
                body = self._read_json_body()
                result = svc_recording_rename(body.get("path", ""), body.get("new_name", ""))
                return self._send_json(200, result)

            if path == "/api/rate/score":
                body = self._read_json_body()
                result = svc_rate_score(
                    body.get("source_path", ""), body.get("take_path", ""),
                    body.get("model", engine.DEFAULT_MODEL), body.get("stem", "guitar"),
                    float(body.get("offset", 0) or 0), float(body.get("offset_search", 0) or 0),
                )
                return self._send_json(200, result)

            if path == "/api/recording/trim":
                body = self._read_json_body()
                result = svc_recording_trim(body.get("path", ""),
                                             float(body.get("start_sec", 0)),
                                             float(body.get("end_sec", 0)))
                return self._send_json(200, result)

            if path == "/api/reveal":
                body = self._read_json_body()
                result = svc_reveal(body.get("path", ""))
                return self._send_json(200, result)

            if path == "/api/project":
                body = self._read_json_body()
                track = body.get("track", "")
                result = svc_save_project(track, body.get("project", {}))
                return self._send_json(200, result)

            if path == "/api/rig_presets":
                body = self._read_json_body()
                result = svc_save_rig_presets(body.get("presets", {}))
                return self._send_json(200, result)

            if path == "/api/playlists":
                body = self._read_json_body()
                result = svc_save_playlists(body.get("playlists", {}))
                return self._send_json(200, result)

            if path == "/api/tabs/upload":
                _, query = self._query()
                result = svc_tab_upload(query.get("filename", ""), self._read_body())
                return self._send_json(200, result)

            if path == "/api/tabs/metadata":
                body = self._read_json_body()
                result = svc_tab_set_metadata(body.get("filename", ""), body.get("title", ""), body.get("artist", ""))
                return self._send_json(200, result)

            if path == "/api/tabs/rename":
                body = self._read_json_body()
                result = svc_tab_rename(body.get("filename", ""), body.get("new_name", ""))
                return self._send_json(200, result)

            if path == "/api/tabs/delete":
                body = self._read_json_body()
                result = svc_tab_delete(body.get("filename", ""))
                return self._send_json(200, result)

            if path == "/api/tabs/playlists":
                body = self._read_json_body()
                result = svc_tab_save_playlists(body.get("playlists", {}))
                return self._send_json(200, result)

            if path == "/api/settings/provider_key":
                body = self._read_json_body()
                result = svc_save_provider_key(body.get("provider", ""), body.get("api_key", ""))
                return self._send_json(200, result)

            if path == "/api/settings/tone3000_key":
                body = self._read_json_body()
                result = svc_save_tone3000_key(body.get("publishable_key", ""))
                return self._send_json(200, result)

            if path == "/api/settings/nam_suggest_sample":
                body = self._read_json_body()
                result = svc_save_nam_suggest_sample(body.get("size"))
                return self._send_json(200, result)

            if path == "/api/lick/suggest":
                body = self._read_json_body()
                result = svc_lick_suggest(
                    body.get("source_path", ""), body.get("model", engine.DEFAULT_MODEL), body.get("genre", ""),
                    body.get("provider", "anthropic"),
                )
                return self._send_json(200, result)

            if path == "/api/practicetips/suggest":
                body = self._read_json_body()
                result = svc_practice_tips(
                    body.get("source_path", ""), body.get("take_path", ""),
                    body.get("model", engine.DEFAULT_MODEL), body.get("stem", "guitar"),
                    float(body.get("offset", 0) or 0), float(body.get("offset_search", 0) or 0),
                    body.get("provider", "anthropic"),
                )
                return self._send_json(200, result)

            if path == "/api/ask/ai":
                body = self._read_json_body()
                result = svc_ask_ai(
                    body.get("source_path", ""), body.get("model", engine.DEFAULT_MODEL),
                    body.get("question", ""), body.get("provider", "anthropic"),
                )
                return self._send_json(200, result)

            if path == "/api/trackinfo":
                body = self._read_json_body()
                result = svc_save_track_info(body.get("track", ""), body.get("artist", ""), body.get("title", ""))
                return self._send_json(200, result)

            if path == "/api/transcribe_tab":
                body = self._read_json_body()
                def _num(v):
                    try: return float(v) if v is not None else None
                    except (TypeError, ValueError): return None
                result = svc_transcribe_tab(
                    body.get("source_path", ""), body.get("model", engine.DEFAULT_MODEL),
                    body.get("stem", ""), body.get("tuning", "E standard"),
                    _num(body.get("start_sec")), _num(body.get("end_sec")))
                return self._send_json(200, result)

            if path == "/api/song_structure":
                body = self._read_json_body()
                result = svc_song_structure(
                    body.get("source_path", ""), body.get("model", engine.DEFAULT_MODEL),
                )
                return self._send_json(200, result)

            if path == "/api/song_structure/annotate":
                body = self._read_json_body()
                result = svc_song_structure_annotate(
                    body.get("source_path", ""), body.get("model", engine.DEFAULT_MODEL),
                    body.get("provider", "anthropic"),
                )
                return self._send_json(200, result)

            if path == "/api/thistrack/info":
                body = self._read_json_body()
                result = svc_this_track(
                    body.get("source_path", ""), body.get("model", engine.DEFAULT_MODEL),
                    body.get("provider", "anthropic"),
                )
                return self._send_json(200, result)

            if path == "/api/thisartist/info":
                body = self._read_json_body()
                result = svc_this_artist(
                    body.get("source_path", ""), body.get("model", engine.DEFAULT_MODEL),
                    body.get("provider", "anthropic"),
                )
                return self._send_json(200, result)

            if path == "/api/practice_log":
                body = self._read_json_body()
                result = svc_practice_log_add(body.get("track", ""), float(body.get("seconds", 0)),
                                               bool(body.get("continuous", False)))
                return self._send_json(200, result)

            if path == "/api/practice_session/update":
                body = self._read_json_body()
                result = svc_practice_session_update(body.get("track", ""), body.get("id", ""),
                                                      body.get("rating"), body.get("notes"))
                return self._send_json(200, result)

            if path == "/api/practice_session/delete":
                body = self._read_json_body()
                result = svc_practice_session_delete(body.get("track", ""), body.get("id", ""))
                return self._send_json(200, result)

            if path == "/api/track/rename":
                body = self._read_json_body()
                result = svc_track_rename(body.get("track", ""), body.get("new_name", ""))
                return self._send_json(200, result)

            if path == "/api/track/delete":
                body = self._read_json_body()
                result = svc_track_delete(body.get("track", ""))
                return self._send_json(200, result)

            # Real user request: shut down the server when the browser tab/
            # window closes. See the _open_sessions block near DEFAULT_PORT
            # for the full design (why pagehide+sendBeacon, not a heartbeat).
            if path == "/api/session/open":
                return self._send_json(200, svc_session_open())

            if path == "/api/session/close":
                # navigator.sendBeacon's body arrives as raw bytes (no
                # Content-Type JSON to parse) — this route needs none of it,
                # so just drain the body (if any) and act; not
                # _read_json_body(), which would 400 on an empty/non-JSON
                # beacon body and the browser doesn't wait for the response
                # anyway (fire-and-forget by design).
                self._read_body()
                return self._send_json(200, svc_session_close())

            return self._send_json(404, {"error": f"Unknown route: {path}"})
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except SystemExit as exc:
            # backing_track's lower-level helpers still call sys.exit() on a
            # handful of hard failures (e.g. Demucs subprocess failure) —
            # this is the one place that must catch it, so it never
            # propagates past the request and kills the whole server.
            self._send_json(500, {"error": str(exc.code) if exc.code else "Engine error"})
        except Exception as exc:
            traceback.print_exc()
            # Name the actual failure — the server's own terminal isn't
            # visible from a double-clicked .app, so a bare "Internal
            # server error" left real bugs (e.g. the .m4a scoring decode
            # failure) undiagnosable from the UI side.
            self._send_json(500, {"error": f"Internal server error: {type(exc).__name__}: {exc}"})


def main() -> None:
    global AUTO_SHUTDOWN_ENABLED
    parser = argparse.ArgumentParser(description="Guitar Studio local server")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-auto-shutdown", action="store_true",
                         help="Keep the server running after every browser tab/window to it closes "
                              "(default: it shuts itself down a few seconds after the last one does).")
    args = parser.parse_args()
    AUTO_SHUTDOWN_ENABLED = not args.no_auto_shutdown

    swept = sweep_stale_tmp_takes()
    if swept:
        print(f"Cleaned up {swept} stale recording temp file(s) from output/.tmp_takes.")

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Guitar Studio server running at http://127.0.0.1:{args.port}/ (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
