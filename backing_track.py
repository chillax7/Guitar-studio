#!/usr/bin/env python3
"""
backing_track.py — Step 1 prototype: MP3 -> stems -> muted mixdown.

Uses Demucs (HTDemucs) to separate a song into vocals / drums / bass / other,
then lets you export a backing track with selected stems removed or
gain-adjusted.

This is a CLI validation of the separation + mixing pipeline described in
the Step 1 spec, intended to later be ported into the SwiftUI Mac app
(either by reimplementing the mixing logic in Swift, or by calling this
script / a compiled equivalent as a subprocess).

------------------------------------------------------------------------
SETUP (run once)
------------------------------------------------------------------------
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# torchcodec is required because current torchaudio releases route
# torchaudio.save() through TorchCodec's AudioEncoder; without it,
# `demucs` fails after separating with "ModuleNotFoundError: torchcodec".

# ffmpeg is required by demucs for MP3 decoding, and used here for MP3 export.
# On Mac: brew install ffmpeg

------------------------------------------------------------------------
USAGE
------------------------------------------------------------------------
# 1. Separate a song into stems (cached at ./separated/<model>/<track_name>/*.wav,
#    and also copied to ./output/<track_name>/ for easy browsing)
python3 backing_track.py separate path/to/song.mp3

# Use the 6-stem model to also isolate guitar and piano from "other"
python3 backing_track.py separate path/to/song.mp3 --model htdemucs_6s

# 2. List the stems that were produced for a track
python3 backing_track.py list path/to/song.mp3

# 3. Mix down a backing track, muting the vocals and drums. A bare output
#    filename (no "/") lands in ./output/<track_name>/ automatically,
#    alongside that song's stems; give a path containing "/" to override.
python3 backing_track.py mix path/to/song.mp3 --mute vocals,drums -o backing_track.wav

# 4. Same, but export as MP3 too (requires ffmpeg on PATH)
python3 backing_track.py mix path/to/song.mp3 --mute vocals -o backing_track.mp3

# 5. Fine-grained per-stem gain instead of a hard mute (1.0 = unity gain)
python3 backing_track.py mix path/to/song.mp3 --gain vocals=0,drums=0.4,other=1.2 -o backing_track.wav

# 6. Experimental: split the guitar stem by stereo panning into a
#    "center" proxy (often lead, if mixed centered) and a "sides" proxy
#    (often rhythm, if double-tracked hard left/right). Requires the
#    guitar stem from htdemucs_6s. Quality depends entirely on how the
#    track was actually mixed — check the printed correlation figure.
python3 backing_track.py split-guitar path/to/song.mp3
python3 backing_track.py mix path/to/song.mp3 --mute guitar,guitar_center -o no_lead_guitar.wav

# 7. Mute a stem only during specific time ranges (e.g. just a guitar
#    solo), instead of for the whole track. Timestamps accept M:SS,
#    H:MM:SS, or raw seconds. Repeat the stem for multiple ranges.
python3 backing_track.py mix path/to/song.mp3 --mute-range guitar=1:15-1:45 -o backing_track.wav
python3 backing_track.py mix path/to/song.mp3 --mute-range "guitar=1:15-1:45,guitar=3:00-3:20" -o backing_track.wav

------------------------------------------------------------------------
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pyloudnorm as pyln
import scipy.signal
import soundfile as sf

DEFAULT_MODEL = "bs_roformer_sw"  # BT-13: measurably better guitar-stem SDR than htdemucs
# Anchored to this script's own location, not the process's ambient working
# directory: a plain Path("separated") resolves against whatever CWD the
# process happened to start with, which is only ever correct by accident
# for the CLI (run from a shell already cd'd here) and is flat-out wrong for
# a double-clicked Guitar Studio.app launch (Finder gives it some other
# CWD, so "separated" silently resolved to the wrong place — including, in
# one real case, macOS's read-only sealed system volume).
_PROJECT_ROOT = Path(__file__).resolve().parent
SEPARATED_DIR = _PROJECT_ROOT / "separated"
OUTPUT_DIR = _PROJECT_ROOT / "output"
FINGERPRINT_FILE = ".source.json"
ANALYSIS_FILE = "analysis.json"
# Bump whenever analyze_track() learns a new reading, so tracks analyzed
# under an older version get lazily re-analyzed (ensure_analysis) instead of
# serving a cached result that's silently missing the new keys forever —
# v1: bpm + pitch_offset_cents; v2: + key (BT-03) and beats (BT-02);
# v3: + chords (BT-04); v4: key now prefers key_from_chords over
# detect_key's raw chroma-profile correlation whenever confident chords
# exist (see key_from_chords' docstring for why); v5: key_from_chords picks
# its tonic by total beats-per-root (not per (root, quality) pair) and
# judges major/minor from direct minor-3rd/major-3rd chroma energy at that
# root instead of trusting a single chord's maj/min template label — fixes
# riff/power-chord-heavy rock and metal songs reading as false "major"
# (real user report on real songs; see key_from_chords' docstring); v6:
# detect_chords now Viterbi-decodes the whole beat sequence instead of an
# independent per-beat argmax, fixing chord-lane flicker on ordinary chroma
# noise (chord-detection-v2-spec.md CD-1; real user report: "way too busy");
# v7: detect_chords adds a "5" (power chord) template, gated to only win
# where a beat's third is genuinely absent — a bare root+fifth no longer
# gets force-labeled maj or min by whichever way overtone noise leans that
# beat (chord-detection-v2-spec.md CD-2); v8: detect_chords' chroma now
# gets harmonic/percussive separation, tuning estimation, and log
# compression before template matching (CD-3), and gets a small bonus
# toward whatever root the isolated bass stem agrees with each beat (CD-4);
# v9: the CD-2 power-chord gate now also suppresses maj/min/7 (not just
# enables "5" to compete) when a beat's third is genuinely absent — real
# distorted power chords carry incidental harmonic/distortion energy near
# a flat 7th even with no 3rd at all, and the "7" template being a
# superset of "5"'s two bins kept winning anyway (real user report: power
# chords showing up as "7" almost everywhere instead of "5"); v10: CD-2's
# gate now does its ratio test against raw, pre-log-compression chroma —
# log1p (CD-3) inflates a small bin's apparent share of a large bin's
# energy well past its real physical proportion, so on real distorted
# guitar the gate was still tripping into "third present" at harmonic
# bleed levels that are actually a genuine power chord (real user report,
# with real isolated stems + a chord chart as ground truth this time);
# v11 ("Mull of Kintyre" pass, two real-song fixes verified against the
# actual pipeline): (a) the CD-2 power-chord gate now runs its
# third-presence ratio test on the NON-bass chroma only — summing the bass
# in inflated root+fifth energy and buried a genuinely-played third below
# the threshold, so honest major/minor triads were being labeled bare "5"
# power chords on every song that has a bass guitar; (b) the beat grid (and
# so the whole chord lane, which windows per beat) now falls back to onset
# tracking on the pitched stems when there's no drums stem to track — a
# drumless/acoustic song used to produce no beats at all and an entirely
# empty chord lane; v11b ("Norwegian Wood" pass): chord IDENTITY (root AND
# quality) now reads the non-bass mix for the WHOLE decode, not just the CD-2/
# CD-5 gates — a bass note is near-pure root energy and summed into the chroma
# it buries the third (the one bin telling maj from min) below the noise floor,
# so a plain E major over an E bass was decoding as E minor (real modal-shift
# song, verse read minor); the bass now contributes only through CD-4's
# explicit root bonus. Fixed the maj/min discrimination across the board (also
# resolved a lingering E-major→E-minor wobble in the Mull 4/4 material). Known
# remaining hard case: a sustained tonic drone (sitar/tanpura/bagpipe) still
# floods the non-bass chroma and reads as a power chord — needs background/
# drone subtraction, deferred pending real drone-heavy audio. v12: adds coarse
# song-section detection (BT-20,
# song-section-detection-spec.md) — a beat-free (fixed ~1s grid),
# self-similarity + Foote-novelty pass over the full mix that returns labeled
# {start, end, label} regions (A/B/C… by repetition), for a section ribbon you
# can jump to / loop. Assistive, first-cut, best-effort — same framing as the
# chord lane and key detection; simply omitted when there's no confident read.
# v13 ("Hotel California" pass): key_from_chords finds the tonic by
# Krumhansl-Schmuckler key-profile correlation over the chord histogram, not
# "most frequent chord root" — a minor-key song whose tonic is played least of
# all (Hotel California is B minor, but B is the rarest chord in
# Bm-F#-A-E-G-D-Em-F#) was returning a confident wrong "E minor"; the profile
# correlation gets B minor (and also settled a two-chord vamp's tonic that
# root-counting left tied). Mode still uses the CD-2 direct-chroma third check
# so power-chord-heavy rock/metal keeps reading minor when it is.
# v14 ("Holiday" pass): key confidence is now margin-aware — a song built only
# from power chords (no thirds) fits its relative/parallel/neighbouring keys
# almost equally, so the winning profile can score high with a thin margin;
# scaling confidence by that margin reports honestly LOW confidence on such
# inherently-ambiguous keys (Holiday's F-minor power chords also fit Ab/Eb
# major) instead of a confident wrong answer, rather than pretending a
# thirdless progression pins one key. Chord recognition itself unchanged;
# power chords still read "5", fast tempo still tracks.
# v15 ("Too Much, Too Young, Too Fast" pass — CD-8): detect_chords now decodes
# the ROOT sequence first (13 states: 12 roots + N) and names each decoded root
# RUN once from that whole run's chroma, instead of one 49-state Viterbi over
# every (root, quality) template at once. Two real-song failures, both measured
# against a chord chart as ground truth (see research/chord-lane-cd8.md and
# scripts/chord_bench.py): (a) a third of every chord change the ribbon drew
# was a QUALITY flip on a held root — A5 to A to Am to A7 across one sustained
# A5 — because the CD-2/CD-5 gates are hard thresholds that veto losing
# templates to -1.0, an emission gap no transition prior can overrule, so the
# ribbon flipped every time distortion nudged the third-bin ratio across the
# line; naming a whole run at once makes that flicker structurally impossible.
# (b) spreading the switch-away probability over 48 competing states instead of
# 12 let harmonically-overlapping phantoms (F, F#m, Bm over a held A5) win
# beats outright; the 13-state decode removed every one of them. Measured on
# the motivating song: 89 chips to 34 (its chart has ~30 chord changes), 19
# distinct chords to 6 against a chart of 5, and the two verses came back as
# single 35-second A5 chips, which is what the chart says they are. Also
# raises CHORD_POWER_THIRD_ABSENCE_RATIO 0.2 to 0.3 — see that constant.
# v16 ("Empty Rooms" pass — CD-9): the correction to CD-8, from the first
# chord chart of a song with NO power chords in it (Gary Moore, "Empty
# Rooms" — 13 shapes, all triads and slash chords). CD-8 labelled 47% of its
# beats as power chords; the pre-CD-8 code labelled 27%. So CD-8, tuned only
# against an all-power-chord song, had nearly doubled an error in the one
# direction its single benchmark could not see. Two fixes, both structural:
# (a) "is a third (or a b7) present at all" is now decided ONCE per root run
# from the run's aggregated chroma, instead of per beat and then effectively
# majority-voted — that question is detection of a weak signal and wants
# integration, whereas major-vs-minor is a choice between two strong
# alternatives and stays per-beat (see _name_root_runs); (b) with the
# per-beat gates gone, the CD-8 gate-penalty mechanism is gone with them.
# CHORD_POWER_THIRD_ABSENCE_RATIO moves 0.3 -> 0.25, now chosen as a balance
# point measured against BOTH charts (one song 100% power chords, one 0%)
# rather than a separation point derived from synthetic audio — the two real
# populations overlap and no threshold separates them. Measured: Airbourne
# 89 chips/19 names -> 34/7 (chart has 5) with power-chord share 52% -> 94%
# (chart 100%); Empty Rooms 111 chips -> 67 with quality-only flicker 21 -> 1,
# though its power-chord share is still 32% against a chart of 0%, which is
# the largest known remaining error in this feature.
# v17 ("same verse, different chords" pass — CD-10): a real user report that
# is the clearest statement yet of what is left wrong — on Empty Rooms the
# passage at 0:15 and the identical passage at 1:08 were annotated D5 and Dm.
# Same music, two different answers. detect_sections had ALREADY labelled
# both stretches "B"; the chord lane simply never asked. So the two
# presence tests ("is a third / a b7 there at all") now pool their evidence
# per (section label, root) instead of per run — repeats become consistent by
# construction, and the weakest signal in the pipeline gets several times more
# audio to judge from. detect_sections consequently runs BEFORE detect_chords
# in analyze_track; it was already computed for every track, so this costs
# nothing. maj-vs-min stays per beat, since a song is allowed to move between
# them. Measured on both charted songs, improving on every metric at once:
# repeat self-contradictions 15 -> 6 and 1 -> 0; distinct chord names 19 -> 15
# (chart 10) and 7 -> 6 (chart 5); power-chord share 32% -> 28% (chart 0%) and
# 94% -> 96% (chart 100%); chip counts unchanged at 67 and 34. Also adds
# repeat-consistency as a metric that needs no chord chart at all — a song
# repeats, so the ribbon should too, and disagreeing with itself is a defect
# whatever the right answer is.
ANALYSIS_VERSION = 18
PITCH_OFFSET_NOTE_THRESHOLD_CENTS = 8.0  # below this, don't bother the user (BT-16)
DEFAULT_TARGET_LUFS = -14.0
DEFAULT_MAX_BOOST_DB = 10.0  # cap on corrective gain — see normalize_loudness()
MUTE_RANGE_FADE_SECONDS = 0.03  # fade in/out at mute-range edges to avoid clicks
SPECTRAL_SPLIT_NPERSEG = 4096  # STFT window for the frequency-adaptive guitar split
DEFAULT_SPLIT_METHOD = "spectral"
HYBRID_SHARPEN_STRENGTH = 0.6  # how hard onset-grid-alignment can push hybrid_pan_split's centeredness away from 0.5
COHERENT_SUB_NPERSEG = 4096  # STFT window for coherent_subtract
COHERENT_SUB_WINDOW = 3  # frames averaged when smoothing the local complex gain
COHERENT_SUB_GAIN_CAP = 1.6  # ceiling on |gain| for the genuine-subtraction (not masking) cancellation
HASH_CHUNK_SIZE = 1 << 20  # 1 MB, for streaming the content hash

# Known Demucs model -> stem names. Models not listed here fall back to the
# standard 4-stem set with a warning, since most Demucs models share it.
MODEL_STEMS = {
    "htdemucs": ("vocals", "drums", "bass", "other"),
    "htdemucs_ft": ("vocals", "drums", "bass", "other"),
    "htdemucs_6s": ("vocals", "drums", "bass", "guitar", "piano", "other"),
    "mdx": ("vocals", "drums", "bass", "other"),
    "mdx_extra": ("vocals", "drums", "bass", "other"),
}

# Models run through the `audio-separator` package (UVR-family checkpoints)
# instead of Demucs. Chosen for BT-13 (see guitar-separation-upgrade-spec.md):
# independent benchmarks put this specific checkpoint's guitar-stem SDR at
# ~9.05 dB, vs. ~2.59 dB for htdemucs_6s's guitar stem — the actual bottleneck
# behind split-guitar's unreliability. Kept alongside htdemucs_6s (not
# replacing it) so the two can be A/B compared on the same songs.
AUDIO_SEPARATOR_MODELS = {
    "bs_roformer_sw": {
        "filename": "BS-Roformer-SW.ckpt",
        "stems": ("vocals", "drums", "bass", "guitar", "piano", "other"),
    },
}

# DEFAULT_MODEL (bs_roformer_sw) lives in AUDIO_SEPARATOR_MODELS, not
# MODEL_STEMS — index the merged dict, not just the Demucs half, or this
# throws KeyError at import time the moment DEFAULT_MODEL isn't a Demucs
# model.
ALL_KNOWN_MODELS = {**MODEL_STEMS, **{k: v["stems"] for k, v in AUDIO_SEPARATOR_MODELS.items()}}
DEFAULT_STEM_NAMES = ALL_KNOWN_MODELS[DEFAULT_MODEL]


def existing_stems(out_dir: Path) -> tuple:
    """Stem names actually present on disk for this track — includes both
    the original Demucs stems and any derived stems (e.g. from
    split-guitar), so newly derived stems are usable by 'mix' immediately."""
    return tuple(sorted(p.stem for p in out_dir.glob("*.wav")))


def content_hash(path: Path) -> str:
    """SHA-1 of the file's actual bytes, truncated to 12 hex chars. Used as
    part of the cache key (XC-03) so two different files that happen to
    share a filename never collide, and so a strictly stronger staleness
    check than size+mtime is available (catches an in-place edit that
    happens to preserve both)."""
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(HASH_CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


def has_cached_stems(out_dir: Path) -> bool:
    """A directory only counts as a real cache entry if it actually has stem
    audio in it — a directory that exists but is empty (e.g. debris from an
    interrupted sync/copy) must never be mistaken for valid cached stems."""
    return out_dir.exists() and any(out_dir.glob("*.wav"))


def track_stem_dir(input_path: Path, model: str) -> Path:
    """Where stems for this track+model are cached, keyed by content hash
    (not just filename) so two different files sharing a name can never
    collide going forward. Falls back to the legacy filename-only location
    for stems separated before this change (staleness for those is still
    checked the old way, via warn_if_stale) — never auto-migrates or
    deletes an existing directory."""
    digest = content_hash(input_path)
    hashed_dir = SEPARATED_DIR / model / f"{input_path.stem}__{digest}"
    if has_cached_stems(hashed_dir):
        return hashed_dir

    legacy_dir = SEPARATED_DIR / model / input_path.stem
    if has_cached_stems(legacy_dir):
        return legacy_dir

    return hashed_dir


def custom_stems_dir(digest: str) -> Path:
    """Where user-dropped custom stems (custom-stems-spec.md) live for a
    track — keyed by content hash only, NOT by separation model, unlike
    track_stem_dir above. Two reasons: run_demucs_backend shutil.rmtrees
    a model's own stem_dir on re-separation (a custom stem stored there
    would be silently destroyed), and a stem the user physically provided
    has nothing to do with which ML model is currently active for the
    other stems — switching models shouldn't make it vanish."""
    return SEPARATED_DIR / "_custom" / digest


def track_output_dir(track_name: str) -> Path:
    """One folder per song under output/, holding both a copy of its stems
    and whatever mixes get exported for it."""
    return OUTPUT_DIR / track_name


def export_stem_files(stem_paths: list, track_name: str, model: str) -> None:
    """Copy stem files into output/<track_name>/, prefixed with the model
    name so stems from multiple models (e.g. htdemucs then htdemucs_6s)
    don't collide (both produce a bass.wav, drums.wav, etc.)."""
    dest_dir = track_output_dir(track_name)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for stem_path in stem_paths:
        shutil.copy2(stem_path, dest_dir / f"{model}_{stem_path.name}")


def resolve_output_path(output_arg: str, track_name: str) -> Path:
    """A bare filename (no directory component) is placed under
    output/<track_name>/ automatically, alongside that song's stems. An
    explicit path (containing '/') is used exactly as given."""
    out_path = Path(output_arg)
    if len(out_path.parts) == 1:
        return track_output_dir(track_name) / out_path.name
    return out_path


def source_fingerprint(path: Path) -> dict:
    stat = path.stat()
    return {"size": stat.st_size, "mtime": stat.st_mtime, "content_hash": content_hash(path)}


def write_fingerprint(out_dir: Path, input_path: Path) -> None:
    (out_dir / FINGERPRINT_FILE).write_text(json.dumps(source_fingerprint(input_path)))


def fingerprint_is_stale(out_dir: Path, input_path: Path) -> bool:
    """True if the source file no longer matches what was recorded when
    these stems were separated. Prefers the content hash (XC-03) when the
    recorded fingerprint has one — catches an in-place edit even if it
    happens to preserve file size and modified-time. Falls back to the
    original size/mtime comparison for fingerprints written before XC-03.
    If no fingerprint was recorded at all (very old stems), we can't tell
    either way, so we don't flag it as stale."""
    meta_file = out_dir / FINGERPRINT_FILE
    if not meta_file.exists():
        return False
    try:
        recorded = json.loads(meta_file.read_text())
    except (json.JSONDecodeError, OSError):
        return False

    if "content_hash" in recorded:
        return recorded["content_hash"] != content_hash(input_path)
    current = source_fingerprint(input_path)
    return recorded.get("size") != current["size"] or recorded.get("mtime") != current["mtime"]


def warn_if_stale(out_dir: Path, input_path: Path) -> None:
    if fingerprint_is_stale(out_dir, input_path):
        print(f"Warning: {input_path.name} has changed (different size/modified "
              f"time) since these stems were separated — stems may be stale. "
              f"Re-run 'separate --force' to refresh.\n")


_TQDM_PERCENT_RE = re.compile(r"(\d{1,3})%\|")


def _scan_for_percent(buf: bytes | str, progress_cb) -> None:
    """Both separation backends print tqdm-style progress bars (`43%|...|`)
    that update in place via carriage returns rather than newlines. Given
    one flushed chunk of raw output, pull out the last percentage seen and
    report it — good enough for a UI progress bar without needing either
    library to expose a real progress callback (neither does)."""
    if not progress_cb:
        return
    matches = _TQDM_PERCENT_RE.findall(buf if isinstance(buf, str) else buf.decode("utf-8", "replace"))
    if matches:
        # Cap below 100 — 100 is reserved for "actually finished" (stem
        # files written), which happens slightly after the model's own
        # last progress tick.
        progress_cb(min(99, int(matches[-1])))


class EngineError(Exception):
    """Raised by engine helpers (run_demucs_backend, run_audio_separator_backend,
    write_audio) on a hard failure they can't recover from. These are called
    from BOTH the CLI commands below (main() converts this back into the
    sys.exit(message) UX a CLI failure should have) and server.py's svc_*
    functions — raising a normal Exception (unlike sys.exit's SystemExit,
    which derives from BaseException) lets the server's ordinary error
    handling see and report it like any other engine failure, instead of
    needing a dedicated SystemExit catch at every call site that could reach
    one of these functions."""


def run_demucs_backend(input_path: Path, model: str, out_dir: Path, progress_cb=None) -> None:
    if model not in MODEL_STEMS:
        print(f"Warning: '{model}' isn't a model this script recognizes — "
              f"stems will be whatever Demucs produces for it.")

    print(f"Running Demucs ({model}) on {input_path.name} ...")
    print("This can take a minute or two depending on song length and hardware.")

    process = subprocess.Popen(
        [
            sys.executable, "-m", "demucs",
            "-n", model,
            "-o", str(SEPARATED_DIR),
            str(input_path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
    )
    while True:
        chunk = process.stdout.read(1024)
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
        sys.stdout.flush()
        _scan_for_percent(chunk, progress_cb)
    returncode = process.wait()
    if returncode != 0:
        raise EngineError("Demucs separation failed. See output above for details.")

    # Demucs always writes to <out root>/<model>/<track filename stem>/*.wav —
    # it has no notion of our content-hash cache key (XC-03), so move its
    # output into the hashed dir the rest of the pipeline expects.
    demucs_out_dir = SEPARATED_DIR / model / input_path.stem
    if demucs_out_dir != out_dir:
        out_dir.parent.mkdir(parents=True, exist_ok=True)
        if out_dir.exists():
            shutil.rmtree(out_dir)
        demucs_out_dir.rename(out_dir)


class _ProgressStderr:
    """Stand-in for sys.stderr during a run_audio_separator_backend() call.
    audio-separator's own tqdm progress bars (and everything else it or its
    dependencies write to stderr) pass through unchanged; percentages are
    additionally skimmed off and reported via progress_cb — the library has
    no progress-callback API of its own to hook instead."""

    def __init__(self, real, progress_cb):
        self._real = real
        self._progress_cb = progress_cb
        self._buf = ""

    def write(self, s: str) -> int:
        self._real.write(s)
        self._buf += s
        if "\r" in self._buf or "\n" in self._buf:
            _scan_for_percent(self._buf, self._progress_cb)
            self._buf = ""
        return len(s)

    def flush(self) -> None:
        self._real.flush()

    def __getattr__(self, name):
        return getattr(self._real, name)


def run_audio_separator_backend(input_path: Path, model: str, out_dir: Path, progress_cb=None) -> None:
    """Run separation via the `audio-separator` package (UVR-family
    checkpoints) instead of Demucs. Writes stems into out_dir using the same
    <stem>.wav naming convention Demucs stems use, so 'list'/'mix'/
    'split-guitar' work identically regardless of which backend produced
    them (per engine-spec's stem-discovery-from-disk design). Imported
    lazily so a Demucs-only install doesn't need this dependency."""
    from audio_separator.separator import Separator

    # audio-separator shells out to a bare "ffmpeg" command internally (not
    # configurable) to check for its presence — a GUI-launched .app doesn't
    # inherit the PATH find_ffmpeg() below otherwise works around by
    # resolving a full path, so make sure that binary's directory is
    # actually on PATH for this process too before it gets a chance to look.
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise EngineError("ffmpeg not found. Is it installed? (brew install ffmpeg)")
    ffmpeg_dir = str(Path(ffmpeg).parent)
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if ffmpeg_dir not in path_entries:
        os.environ["PATH"] = os.pathsep.join([ffmpeg_dir, *path_entries])

    model_info = AUDIO_SEPARATOR_MODELS[model]
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Running audio-separator ({model_info['filename']}) on {input_path.name} ...")
    print("First run downloads the model checkpoint (~700 MB) — subsequent runs reuse it.")

    separator = Separator(output_dir=str(out_dir), output_format="WAV")
    old_stderr = sys.stderr
    if progress_cb:
        sys.stderr = _ProgressStderr(old_stderr, progress_cb)
    try:
        separator.load_model(model_filename=model_info["filename"])
        produced_names = separator.separate(str(input_path))
    finally:
        sys.stderr = old_stderr
    produced = [out_dir / name for name in produced_names]

    # audio-separator names outputs like "<input_stem>_(guitar)_BS-Roformer-SW.wav";
    # rename each to "<stem>.wav" to match the convention every other command expects.
    for stem in model_info["stems"]:
        match = next((p for p in produced if f"({stem})" in p.name.lower()), None)
        if match is None:
            raise EngineError(f"Expected a '{stem}' stem in audio-separator's output but didn't "
                               f"find one among: {[p.name for p in produced]}")
        match.rename(out_dir / f"{stem}.wav")


# BT-03: Krumhansl-Schmuckler key-profile correlation — a standard,
# well-established key-finding heuristic (not ML, just correlating a
# track's averaged chroma vector against these two rotatable templates).
# Like every other heuristic in this app, it's a starting point to audition
# by ear, not a guaranteed answer — the spec explicitly frames it that way,
# and there's no reason this one would be different.
KEY_MAJOR_PROFILE = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
KEY_MINOR_PROFILE = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
KEY_NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# key_from_chords (BT-03b) margin at which the winning key profile is trusted
# completely. A song built only from power chords (root+fifth, no thirds — a
# lot of punk/metal) fits its relative-major, parallel, and neighbouring keys
# almost equally, so the top profile can win with a high absolute correlation
# but a razor-thin margin; scaling confidence by margin/this makes those
# genuinely-ambiguous keys report honestly low confidence instead of a
# confident wrong answer (Green Day's "Holiday" — F-minor power chords that
# also fit Ab/Eb major — was the motivating case).
KEY_MARGIN_FULL_CONF = 0.2


def detect_key(y: "np.ndarray", sr: int) -> dict | None:
    import librosa
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
    chroma_mean = chroma.mean(axis=1)
    if chroma_mean.sum() <= 0:
        return None
    chroma_norm = chroma_mean / chroma_mean.sum()
    best = None
    for mode, profile in (("major", KEY_MAJOR_PROFILE), ("minor", KEY_MINOR_PROFILE)):
        profile_norm = profile / profile.sum()
        for root in range(12):
            rotated = np.roll(profile_norm, root)
            corr = np.corrcoef(chroma_norm, rotated)[0, 1]
            if best is None or corr > best[0]:
                best = (corr, root, mode)
    corr, root, mode = best
    return {"key": KEY_NOTE_NAMES[root], "mode": mode, "confidence": round(float(corr), 3)}


# BT-04 (V4-F1): beat-synchronous chroma -> template matching. maj/min/7 is
# the deliberate starter set (release-v4-spec.md's V4-F1 scoping) — the
# chord lane's own UI carries an "assistive, best on pop/rock" honesty note
# forward from here, same spirit as detect_key above. Not ML: a chord
# template is just its notes' pitch classes as a binary chroma vector,
# matched by cosine similarity, exactly like detect_key's rotated
# major/minor profiles are matched by correlation.
CHORD_QUALITY_INTERVALS = {
    "maj": (0, 4, 7),
    "min": (0, 3, 7),
    "7": (0, 4, 7, 10),
    "5": (0, 7),  # CD-2 (chord-detection-v2-spec.md §5.1) — power chord; see CHORD_POWER_THIRD_ABSENCE_RATIO for why this doesn't just eat every maj/min match
}
CHORD_CONFIDENCE_FLOOR = 0.5  # below this, report "no chord" rather than a guess that's probably noise

# CD-2: a bare root+fifth is a strict subset of both the maj and min
# templates, so as a candidate it cosine-matches almost anything they do —
# left unguarded, "5" would win a huge share of beats that are actually
# ordinary triads just because the third contributes a little less energy
# than the root/fifth do. Real power chords are common on distorted guitar
# specifically because there IS no third being played at all, not because
# it's merely quiet — so the gate isn't about relative confidence, it's a
# hard "is a third even present" check: at a candidate root, if either the
# minor- or major-third chroma bin holds at least this fraction of the
# root+fifth energy, a third is being played and the ordinary maj/min/7
# templates get to compete for that root as before. Only when both thirds
# are genuinely near-silent does "5" get to compete at all (see
# detect_chords). One constant, tuned against real riffs during CD-5.
#
# This constant has now been set three times, and the history is worth
# keeping because two of those three were set badly.
#
# 0.2 originally, from synthetic audio. CD-8 raised it to 0.3, justified as
# "the midpoint of the empty band" between synthetic triads (0.45-0.51) and
# real power chords (0.04-0.27). That reasoning was wrong: the 0.45 came from
# a SYNTHESIZER, and real triads look nothing like one. CD-9 measured a real
# all-triad song (Gary Moore, "Empty Rooms", chart says zero power chords)
# and found its triad runs at a median of 0.32 with a 25th percentile of
# 0.17 — squarely on top of where real power chords live. The two real
# populations OVERLAP. There is no empty band, and no value of this constant
# separates them cleanly.
#
# So 0.25 is not a separation point, it is a balance point, chosen by
# measuring both errors against two charts that bracket the problem — one
# song that is 100% power chords, one that is 0%:
#
#   ratio   Airbourne "5" share      Empty Rooms "5" share
#           (chart: 100%)            (chart: 0%)
#   0.15         69%                      16%
#   0.20         83%                      23%
#   0.25         94%                      32%     <- best balanced error
#   0.30         97%                      43%
#   0.40         97%                      64%
#
# Both charts matter here: tuned on the power-chord song alone this drifts
# up (CD-8's mistake), and on the triad song alone it would drift down just
# as wrongly. Do not move it against one song.
CHORD_POWER_THIRD_ABSENCE_RATIO = 0.25

# CD-5 real-song fix ("Mull of Kintyre" pass): the "7" (dominant seventh) template is a
# strict superset of "maj" — the same 0,4,7 plus a b7 — so, exactly like the
# power-chord "5" superset problem the CD-2 gate solves, "7" wins over plain
# "maj" on any incidental b7 energy even when nobody played a seventh. The
# usual source of that phantom b7 is the BASS: a bass root's 7th partial
# lands near the b7, so a plain major triad over a bass note reads as a
# dominant 7 across a whole song. A played seventh, though, shows up as real
# energy in the CHORD instruments, so — like the third-presence gate — this
# runs on the non-bass chroma: at a candidate root, "7" only gets to compete
# against maj/min when the b7 bin genuinely holds at least this fraction of
# that root's root+fifth energy. Guitar-only measurement of a clean major
# triad: b7 sits at ~0.004 of root+fifth (a plucked string's 7th partial is
# weak and HPSS/CQT suppress it further), while a real dominant-7 voicing
# puts the played b7 well above this — clean separation. Tunable against real
# 7-heavy blues/rock material.
#
# CD-9 deliberately did NOT retune this, even though raising it visibly
# cleaned up both benchmark songs. Both of those charts contain zero
# dominant sevenths, so that evidence can only ever push this constant
# upward — a sample that can express one of the two errors is not a
# calibration, it is the same overfit CD-8 made with the third ratio one
# constant up. Eagles' "Hotel California" is the case that settles it: it
# uses F# and F#7 in the same song, so it can push this in both directions.
# Chart is already in research/chord-truth/; the audio is not.
CHORD_SEVENTH_ABSENCE_RATIO = 0.2

# CD-8: how much sustained disagreement it takes to change QUALITY part-way
# through a single decoded root run — expressed as beats, because that is
# the thing actually being decided, rather than as a transition probability
# a hair under 1 whose meaning nobody can read off the page.
#
# Two bars. A quality change on a held root (a major that turns minor under
# a sustained bass) is a real but uncommon device, and the third is the
# noisiest bin in the whole vector — distortion harmonics, vocal bleed and
# passing tones all land on it. So a mid-run change is only believed when a
# contiguous stretch at least this long consistently prefers the other
# quality; anything shorter is absorbed into its neighbours as the noise it
# almost always is. Set to 1 to let any single beat change the name, which
# is the flickering behaviour CD-8 exists to remove.
CHORD_MIN_QUALITY_RUN_BEATS = 8

# chord-detection-v2-spec.md CD-1: per-beat argmax had no memory of the
# previous beat, so ordinary chroma noise (a passing note, a bend, a fill)
# flips single beats to a different template and every flip breaks a run
# into extra chips — the root cause of "the chord lane is way too busy"
# (real user report; also release-v5-spec.md's "Phantom of the Opera"
# finding). Fixed the way the whole chord-recognition literature does it
# since Sheh & Ellis 2003: decode the *sequence* with Viterbi instead of
# picking each frame independently, using a transition matrix that's cheap
# to stay on the current chord and costly to leave it.
#
# CD-8 changed WHAT is decoded, not whether: the Viterbi now runs over 13
# root states (12 roots + N) rather than 49 (root, quality) states. Two
# reasons, both measured (see ANALYSIS_VERSION v15 and
# research/chord-lane-cd8.md):
#
#   - A root is far better evidenced than a quality. Root+fifth is most of a
#     chord's energy; the third is one quiet bin that distortion, bleed and
#     a passing vocal all land on. Deciding both at once let the weak half of
#     the evidence break runs the strong half agreed about.
#   - With 49 states the "switch away" mass spreads over 48 competitors, so
#     any one harmonically-overlapping phantom (F, F#m and Bm all contain the
#     A of a held A5) is individually cheap to jump to. Over 12 it is four
#     times as expensive, and on the motivating song every such phantom
#     disappeared.
#
# Quality is then decided once per decoded root run — see _name_root_runs.
CHORD_ROOT_SELF_TRANSITION_P = 0.94  # probability mass kept on staying on the same ROOT per beat; rest spreads uniformly over the other 12 states
CHORD_EMISSION_TEMPERATURE = 12.0  # softmax sharpness turning raw cosine scores into a per-beat state distribution; higher trusts the raw scores more
CHORD_MIN_RUN_BEATS = 2  # a decoded root run shorter than this still reaches the UI as a 1-beat island unless merged into a neighbor (see _merge_short_root_runs)

# CD-3 (chord-detection-v2-spec.md §5.2): standard chroma preprocessing that
# every published pipeline since NNLS Chroma (2010) uses and we didn't —
# harmonic/percussive separation strips transient smear (a pick attack or
# palm-muted chug has broadband noise energy that pollutes every chroma bin
# for an instant, right when a chord read matters most), tuning estimation
# stops a band that's slightly off A440 from smearing energy across two
# adjacent bins instead of landing cleanly in one, and log compression stops
# a single loud frame inside a beat window from dominating that beat's
# averaged chroma reading.
CHORD_HPSS_MARGIN = 4.0  # librosa.effects.harmonic's margin — higher rejects more of the percussive residual
CHORD_CHROMA_LOG_COMPRESSION_K = 10.0  # np.log1p(k * chroma) — higher compresses harder

# CD-4 (chord-detection-v2-spec.md §5.3): the bass player states a chord's
# root more reliably than any full-mix feature does, and — unlike every
# generic chord-recognition app — we already have the bass isolated as its
# own stem. A small bonus nudges the decode toward whichever root the bass
# stem's dominant pitch class agrees with each beat, without ever forcing
# it (still just one more term in the same per-template score every other
# heuristic here already competes on).
CHORD_BASS_ROOT_BONUS = 0.12


def _build_chord_templates() -> tuple[list[tuple[str, str]], "np.ndarray"]:
    labels = []
    rows = []
    for root in range(12):
        for quality, intervals in CHORD_QUALITY_INTERVALS.items():
            vec = np.zeros(12)
            for interval in intervals:
                vec[(root + interval) % 12] = 1.0
            vec /= np.linalg.norm(vec)
            labels.append((KEY_NOTE_NAMES[root], quality))
            rows.append(vec)
    return labels, np.array(rows)


CHORD_TEMPLATE_LABELS, CHORD_TEMPLATE_MATRIX = _build_chord_templates()
CHORD_TEMPLATE_INDEX = {label: i for i, label in enumerate(CHORD_TEMPLATE_LABELS)}
CHORD_POWER_TEMPLATE_INDEX = {
    root_pc: CHORD_TEMPLATE_INDEX[(KEY_NOTE_NAMES[root_pc], "5")] for root_pc in range(12)
}
CHORD_TEMPLATE_ROOT_PC = np.array([KEY_NOTE_NAMES.index(root) for root, _ in CHORD_TEMPLATE_LABELS])


def _apply_bass_root_bonus(scores: "np.ndarray", bass_window_chroma: "np.ndarray") -> None:
    """CD-4: nudges every template whose root matches the bass stem's
    dominant pitch class this beat, in place. A no-op (not an error) when
    the bass window has no energy (e.g. a bass rest, or beats past the end
    of a shorter bass stem) — same "a missing reading just skips" contract
    as everywhere else; the caller already only invokes this when a bass
    stem was found at all."""
    if not np.any(bass_window_chroma > 0):
        return
    bass_root_pc = int(np.argmax(bass_window_chroma))
    scores[CHORD_TEMPLATE_ROOT_PC == bass_root_pc] += CHORD_BASS_ROOT_BONUS


def _third_is_present(window_chroma: "np.ndarray", root_pc: int) -> bool:
    """CD-2, re-aimed by CD-9: does this root actually have a third being
    played, or is it a bare root+fifth power chord?

    A bare root+fifth is a strict subset of both the maj and min templates,
    so as a candidate it cosine-matches almost anything they do. Real power
    chords are common on distorted guitar specifically because there IS no
    third at all, not because it is merely quiet — so this is not a
    relative-confidence question but a presence check: at this root, does
    either third bin hold at least CHORD_POWER_THIRD_ABSENCE_RATIO of the
    root+fifth energy?

    window_chroma MUST be the pre-log-compression (raw, linear) chroma, not
    the compressed one template matching uses — this is a ratio test, and
    log compression (CD-3) inflates a small bin's apparent share of a large
    bin's energy well past its real physical proportion (measured: ~15%
    real harmonic bleed at the 3rd reads as ~19% after log1p(10x)). It also
    MUST be the non-bass chroma: a bass note is near-pure root energy and
    inflates root+fifth until a genuinely-played third falls below any
    threshold, which is what used to turn honest triads into power chords on
    every song with a bass.

    CD-9 additionally requires it to be a whole RUN's aggregated chroma, not
    one beat's — see _name_root_runs for why that matters so much."""
    root_fifth_energy = window_chroma[root_pc] + window_chroma[(root_pc + 7) % 12]
    if root_fifth_energy <= 0:
        return False
    third = max(window_chroma[(root_pc + 3) % 12], window_chroma[(root_pc + 4) % 12])
    return third >= CHORD_POWER_THIRD_ABSENCE_RATIO * root_fifth_energy


def _seventh_is_present(window_chroma: "np.ndarray", root_pc: int) -> bool:
    """CD-5, re-aimed by CD-9: the same presence question one template up.

    "7" (0,4,7,10) is "maj" (0,4,7) plus a b7, so it out-scores plain "maj"
    on any incidental b7 energy even when nobody played a seventh. The usual
    source of that phantom b7 is the BASS — a bass root's 7th partial lands
    near the b7 — which is why this, like the third check, runs on the
    non-bass raw chroma: a played seventh shows up in the chord instruments.

    Same raw/non-bass/whole-run requirements as _third_is_present."""
    root_fifth_energy = window_chroma[root_pc] + window_chroma[(root_pc + 7) % 12]
    if root_fifth_energy <= 0:
        return False
    return window_chroma[(root_pc + 10) % 12] >= CHORD_SEVENTH_ABSENCE_RATIO * root_fifth_energy


def _decode_root_sequence(root_scores: "np.ndarray") -> "np.ndarray":
    """CD-1, re-aimed by CD-8: Viterbi-decode a whole song's ROOT sequence at
    once, instead of picking each beat independently.

    `root_scores` is (n_beats, 13) — one column per pitch class, plus an
    explicit N (no confident chord) state held at CHORD_CONFIDENCE_FLOOR, so
    a beat reads as N only when every real root scores worse than that
    baseline. Same reasoning the original per-beat floor check used, just
    decided alongside every root state instead of as a special case in front
    of them.

    The transition matrix is what fixes the flicker: staying on the previous
    beat's root is cheap (CHORD_ROOT_SELF_TRANSITION_P), moving is
    expensive. A moving riff, a fill, or a vocal line that nudges the chroma
    beat-to-beat no longer flips the decode unless the harmony has genuinely
    moved on for long enough to outweigh that cost.

    Returns one state index per beat; 12 is the N state."""
    import librosa

    scaled = root_scores * CHORD_EMISSION_TEMPERATURE
    scaled -= scaled.max(axis=1, keepdims=True)  # numerically stable softmax
    probs = np.exp(scaled)
    probs /= probs.sum(axis=1, keepdims=True)

    n_states = root_scores.shape[1]
    off_diag = (1.0 - CHORD_ROOT_SELF_TRANSITION_P) / (n_states - 1)
    transition = np.full((n_states, n_states), off_diag)
    np.fill_diagonal(transition, CHORD_ROOT_SELF_TRANSITION_P)
    p_init = np.full(n_states, 1.0 / n_states)
    return librosa.sequence.viterbi(probs.T, transition, p_init=p_init)


def _root_runs(states) -> list:
    """[start, end, state] with end exclusive, one entry per maximal run."""
    runs = []
    for i, s in enumerate(states):
        s = int(s)
        if runs and runs[-1][2] == s:
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1, s])
    return runs


def _merge_short_root_runs(states: "np.ndarray", root_scores: "np.ndarray") -> "np.ndarray":
    """CD-1 §5.5, re-aimed by CD-8: belt-and-braces beneath Viterbi. The
    transition cost makes 1-beat islands unlikely, not impossible — a
    genuinely anomalous beat (or one landing right on a real chord boundary)
    can still decode as its own run. Any run shorter than
    CHORD_MIN_RUN_BEATS is reassigned to whichever neighbouring root fits
    that run's own beats better, rather than surviving to the UI as an extra
    chip.

    Runs at root level now rather than at (root, quality) level, because
    quality is no longer decided per beat — see _name_root_runs."""
    runs = _root_runs(states)
    out = np.array(states, dtype=int)
    for ri, (start, end, state) in enumerate(runs):
        if end - start >= CHORD_MIN_RUN_BEATS:
            continue
        candidates = ([runs[ri - 1][2]] if ri > 0 else []) + \
                     ([runs[ri + 1][2]] if ri + 1 < len(runs) else [])
        if not candidates:
            continue
        best = max(candidates, key=lambda s: float(root_scores[start:end, s].mean()))
        out[start:end] = best
    return out


def _beat_section_labels(beats: list, sections: list) -> list:
    """One section letter per beat interval (None where unknown) — the bridge
    between detect_sections' repeat labels and the chord decode. See
    _name_root_runs for what it is for."""
    if not sections:
        return [None] * max(len(beats) - 1, 0)
    out = []
    for t in beats[:-1]:
        label = None
        for sec in sections:
            if sec["start"] <= t < sec["end"]:
                label = sec["label"]
                break
        out.append(label)
    return out


def _name_root_runs(states: "np.ndarray", main_windows: list, gate_windows_raw: list,
                     section_labels: list = None) -> list:
    """CD-8: give each decoded root RUN one chord name, from that whole run's
    chroma rather than from a single beat's.

    This is the half of CD-8 that fixes "the chord ribbon is too detailed".
    Measured on a real all-power-chord song against its published chart, a
    third of every chord change the old ribbon drew was not a chord change
    at all — it was the quality flipping on a held root (A5 -> A -> Am -> A7
    across one sustained A5). The cause is structural, not a bad threshold:
    the CD-2/CD-5 gates are hard ratio tests that veto losing templates by
    setting them to -1.0, and at CHORD_EMISSION_TEMPERATURE that is an
    absolute veto no transition prior can overrule. So every time distortion
    harmonics nudged a third-bin ratio across the gate's line, the ribbon had
    to change chord, however sticky the decode was.

    Deciding quality once per run removes that failure by construction — a
    held chord cannot change name mid-hold — and it is also the more honest
    question to ask: a chord chart names a chord per chord, not per beat, and
    a run's worth of audio is simply much better evidence about a quiet third
    than 0.5 seconds of it is.

    CD-9 then split that into two questions that want answering at different
    timescales, because answering both per beat is what made CD-8 turn a
    third of a no-power-chord song into power chords:

      "is a third (or a b7) present at all?"  — DETECTION of a weak signal.
          The third is one quiet bin that distortion, bleed, a passing vocal
          and the next chord ringing over all land on. A single 0.5s beat is
          simply not enough evidence, so this is decided once from
          aggregated chroma (CD-8 pooled a run, CD-10 pools a whole repeated
          section — see below), where averaging pulls the third up
          out of the noise. Median rather than sum across the pooled beats: a
          sum lets a handful of atypical beats drag the ratio across the
          threshold, a median asks what the chord looks like on a TYPICAL
          beat, which is the question the ratio was calibrated against.

      "major or minor?"  — CHOICE between two strong, mutually exclusive
          alternatives, each with a whole bin of its own. Decided per beat
          and then held to CHORD_MIN_QUALITY_RUN_BEATS, so a sustained
          major-to-minor move on a held root still splits the run while a
          few stray beats cannot flip its name.

    CD-8 answered the detection question per beat too, and then effectively
    majority-voted it across the run. That turns a near-tie on the weakest
    available evidence into a confident, whole-run answer — and measured
    against a chart with no power chords in it at all, it labelled 47% of
    beats as power chords where the per-beat/run split above gives 32%.
    (Both numbers are still too high; see research/chord-lane-cd8.md.)

    CD-10 widens the evidence for those presence tests one more step, from a
    single run to every run of the same root inside the same REPEATED
    SECTION. Real user report, on a song whose verse comes round twice: the
    passage at 0:15 and the identical passage at 1:08 were labelled D5 and
    Dm. detect_sections had already labelled both stretches "B" — the app
    knew they were the same music, the chord lane just never asked. Pooling
    makes repeats consistent by construction, and it is also simply more
    evidence about the weakest signal in the pipeline: one run of a chord is
    very little to judge a quiet third by, every occurrence of it in that
    section is several times more. Falls back to pooling per root across the
    whole song when there is no section reading, which is still wider than
    per-run. Measured: repeat self-contradictions 15 -> 6 on that song and
    1 -> 0 on the other benchmark, with both songs also improving on chord
    names and power-chord share, and chip counts unchanged.

    maj-vs-min is deliberately NOT pooled — a song is allowed to move
    between them, and that is a choice between two strong alternatives
    rather than the detection of a weak one.
    """
    runs = _root_runs(states)
    if section_labels is None:
        section_labels = [None] * len(states)

    # Pool each (section label, root) group's raw chroma and answer the two
    # presence questions once for the whole group.
    pooled_frames = {}
    for start, end, state in runs:
        if state == 12:
            continue
        for i in range(start, end):
            pooled_frames.setdefault((section_labels[i], state), []).append(gate_windows_raw[i])
    presence = {}
    for key, frames in pooled_frames.items():
        agg = np.median(np.array(frames), axis=0)
        presence[key] = (_third_is_present(agg, key[1]),      # CD-2
                          _seventh_is_present(agg, key[1]))    # CD-5

    labels = [None] * len(states)
    for start, end, state in runs:
        if state == 12:  # the N (no confident chord) state
            for i in range(start, end):
                labels[i] = (None, "N")
            continue

        root = KEY_NOTE_NAMES[state]
        has_third, has_seventh = presence[(section_labels[start], state)]

        if not has_third:  # power chord
            for i in range(start, end):
                labels[i] = (root, "5")
            continue

        qualities = ["maj", "min"]
        if has_seventh:
            qualities.append("7")
        cols = [CHORD_TEMPLATE_INDEX[(root, q)] for q in qualities]

        run_scores = np.zeros((end - start, len(cols)))
        for k, i in enumerate(range(start, end)):
            window = main_windows[i]
            norm = np.linalg.norm(window)
            scores = CHORD_TEMPLATE_MATRIX @ (window / norm if norm > 0 else window)
            run_scores[k] = scores[cols]

        picks = _enforce_min_run(list(np.argmax(run_scores, axis=1)), run_scores,
                                 CHORD_MIN_QUALITY_RUN_BEATS)
        for k, i in enumerate(range(start, end)):
            labels[i] = CHORD_TEMPLATE_LABELS[cols[int(picks[k])]]
    return labels


def _enforce_min_run(picks: list, scores: "np.ndarray", min_len: int) -> list:
    """Absorb every stretch shorter than min_len into its better-fitting
    neighbour, repeatedly, until nothing short is left (or one stretch spans
    everything).

    Repeatedly rather than in one pass because absorbing a short stretch
    joins its neighbours, which can leave a different stretch newly
    absorbable; a single pass would leave those behind. Each round takes the
    SHORTEST remaining stretch first, so the weakest evidence is the first
    to give way."""
    picks = list(picks)
    while True:
        runs = []
        for i, p in enumerate(picks):
            if runs and runs[-1][2] == p:
                runs[-1][1] = i + 1
            else:
                runs.append([i, i + 1, p])
        if len(runs) < 2:
            return picks
        shortest = min(range(len(runs)), key=lambda r: runs[r][1] - runs[r][0])
        start, end, _ = runs[shortest]
        if end - start >= min_len:
            return picks
        neighbours = ([runs[shortest - 1][2]] if shortest > 0 else []) + \
                     ([runs[shortest + 1][2]] if shortest + 1 < len(runs) else [])
        best = max(neighbours, key=lambda p: float(scores[start:end, p].mean()))
        for i in range(start, end):
            picks[i] = best


def _find_stems_fuzzy(out_dir: Path, exact_names: tuple, hint_words: tuple,
                       exclude_words: tuple = ()) -> list[Path]:
    """Every separation model here produces a fixed, known stem vocabulary
    (drums.wav, guitar.wav, ...) — the fast, exact path every reading in
    analyze_track originally used. An imported stem pack
    (multi-stem-import-spec.md §5) has arbitrary names instead (e.g.
    "Lead_Electric_Guitar_1"), so if none of the exact names exist, two
    fallbacks run in turn — both skipping anything matching exclude_words,
    in the same cheap, good-enough-not-guaranteed spirit as every other
    heuristic in this file. Returns every match (a caller wanting just one
    picks the first); an empty list is the normal "nothing to analyze" case
    every caller already treats as a missing reading, not an error.

    Fallback 1, TOKEN match against exact_names: split a filename on
    non-alphanumeric separators and match when any whole token equals one
    of the exact names. This catches the standard stem vocabulary wearing a
    prefix — which is exactly what this app's own export writes, since
    export_stem_files prefixes the model name and produces
    `htdemucs_6s_other.wav`. Without this step "other" was listed in every
    caller's exact_names but in nobody's hint_words, so it matched neither
    path: an exported or renamed stem pack silently lost the one stem
    carrying most of the harmony, and the chord lane analysed less audio
    than it should have while looking like it had worked. Token equality
    rather than a substring test on purpose — "other" is a substring of
    "brother" and "mother", both perfectly plausible in a hand-named pack.

    Fallback 2, SUBSTRING match against hint_words: for the genuinely
    arbitrary names an imported pack might use."""
    exact = [out_dir / f"{name}.wav" for name in exact_names]
    exact = [p for p in exact if p.exists()]
    if exact:
        return exact

    candidates = []
    for wav_path in sorted(out_dir.glob("*.wav")):
        lname = wav_path.stem.lower()
        if not any(w in lname for w in exclude_words):
            candidates.append((wav_path, lname))

    token_matches = [p for p, lname in candidates
                     if set(re.split(r"[^a-z0-9]+", lname)) & set(exact_names)]
    if token_matches:
        return token_matches

    return [p for p, lname in candidates if any(w in lname for w in hint_words)]


def _compute_chord_chroma(y: "np.ndarray", sr: int) -> tuple:
    """CD-3 (chord-detection-v2-spec.md §5.2): the standard chroma
    preprocessing every published chord-recognition pipeline since NNLS
    Chroma (2010) uses. Harmonic/percussive separation strips transient
    smear (a pick attack or palm-muted chug is broadband noise for an
    instant, landing in every chroma bin right when a chord read matters
    most); explicit tuning estimation keeps a band that's slightly off
    A440 from smearing energy across two adjacent semitone bins instead of
    one; log compression stops a single loud frame from dominating its
    beat window's averaged reading. Returns (chroma_compressed, chroma_raw,
    frame_times) — chroma_raw (pre-log-compression) exists specifically
    for CD-2's power-chord gate, which does a ratio test between bins.
    log1p is monotonic, so it preserves ORDERING between bins (fine for
    cosine template matching, and fine for key_from_chords' minor3-vs-major3
    comparison) but distorts RATIOS between bins of very different
    magnitude — it inflates a small bin's apparent share of a large bin's
    energy well beyond its real, physical proportion (verified: a genuine
    power chord with ~15% real harmonic bleed at the 3rd reads as ~19% in
    log space, nearly tripping the gate's 20% threshold that was designed
    against real physical proportions). A ratio test needs the raw
    values; only cosine similarity and orderings can safely use the
    compressed ones."""
    import librosa

    harmonic = librosa.effects.harmonic(y, margin=CHORD_HPSS_MARGIN)
    tuning = librosa.estimate_tuning(y=harmonic, sr=sr)
    chroma_raw = librosa.feature.chroma_cqt(y=harmonic, sr=sr, tuning=tuning)
    chroma = np.log1p(CHORD_CHROMA_LOG_COMPRESSION_K * chroma_raw)
    frame_times = librosa.frames_to_time(np.arange(chroma.shape[1]), sr=sr)
    return chroma, chroma_raw, frame_times


def _beat_windowed_chroma(chroma: "np.ndarray", frame_times: "np.ndarray", beats: list) -> list:
    """Averages a chroma matrix's frames into one vector per beat-grid
    interval [beats[i], beats[i+1]) — the same windowing detect_chords'
    main chroma and CD-4's bass-only chroma both need, factored out so
    they can't drift apart."""
    windows = []
    for start, end in zip(beats, beats[1:]):
        mask = (frame_times >= start) & (frame_times < end)
        windows.append(chroma[:, mask].mean(axis=1) if np.any(mask) else np.zeros(chroma.shape[0]))
    return windows


def detect_chords(out_dir: Path, beats: list, sections: list = None) -> tuple[list[dict], "np.ndarray"] | None:
    """One chord guess per beat-grid interval [beats[i], beats[i+1]).
    Chroma source is the sum of every pitched, non-percussive, non-vocal
    stem available (bass/other/guitar/piano) — deliberately excludes vocals
    (a sung melody isn't the harmony backing it) and drums (no pitch
    content, just chroma-bin noise). Returns None if there's no beat grid
    to align to, or no pitched stem to analyze — same "a missing reading is
    fine" contract as every other field in analyze_track.

    Also returns the whole-song mean chroma vector alongside the chords —
    key_from_chords needs it to judge major/minor directly from note
    content at the detected tonic, rather than trusting whichever single
    chord's template happened to win the per-beat match (see that
    function's docstring for why that's unreliable specifically on
    power-chord-heavy material)."""
    if not beats or len(beats) < 2:
        return None

    import librosa

    stem_paths = _find_stems_fuzzy(
        out_dir, exact_names=("bass", "other", "guitar", "piano"),
        hint_words=("guitar", "bass", "piano", "keys", "synth", "organ", "string"),
        exclude_words=("vocal", "vox", "voice", "drum", "kit", "perc"))

    bass_paths = _find_stems_fuzzy(
        out_dir, exact_names=("bass",), hint_words=("bass",),
        exclude_words=("vocal", "vox", "voice", "drum", "kit", "perc"))
    bass_path_set = {str(p) for p in bass_paths}

    sources = []
    harmonic_sources = []  # CD-2 gate: pitched stems EXCLUDING bass (see below)
    sr = None
    for stem_path in stem_paths:
        y, sr = librosa.load(str(stem_path), sr=None, mono=True)
        sources.append(y)
        if str(stem_path) not in bass_path_set:
            harmonic_sources.append(y)
    if not sources:
        return None

    max_len = max(len(y) for y in sources)
    mono = np.zeros(max_len, dtype=np.float32)
    for y in sources:
        mono[:len(y)] += y

    # CD-2 / CD-5 / CD-7 ("Mull of Kintyre" + "Norwegian Wood" passes): a
    # chord's IDENTITY — its root AND quality — is read from the CHORD
    # instruments, never the bass. A bass note is almost pure root energy, and
    # summed into the chroma it swamps the whole vector: it buries the third
    # (the one bin telling maj from min, and telling a triad from a power
    # chord) far below the noise floor. Measured on a clean E-major triad, the
    # major-third bin holds ~0.99 of the root guitar-only but collapses to
    # ~0.04 once an E bass is summed in — at which point random leakage in the
    # minor-third bin (~0.045) actually outscores it and a plain E major
    # decodes as E minor. Same root cause as the power-chord gate reading a
    # triad as "5". So ALL of chord recognition — template matching, the
    # power/seventh gates, and the whole-song mode chroma key_from_chords uses
    # — runs on the non-bass mix; the bass contributes only through CD-4's
    # explicit, controlled root bonus below. Falls back to the full mix when
    # there's no separable non-bass stem (a bass-only or single-stem source).
    if harmonic_sources:
        harmonic_len = max(len(y) for y in harmonic_sources)
        id_mono = np.zeros(harmonic_len, dtype=np.float32)
        for y in harmonic_sources:
            id_mono[:len(y)] += y
    else:
        id_mono = mono
    chroma, chroma_raw, frame_times = _compute_chord_chroma(id_mono, sr)
    chroma_mean = chroma.mean(axis=1)
    main_windows = _beat_windowed_chroma(chroma, frame_times, beats)
    gate_windows_raw = _beat_windowed_chroma(chroma_raw, frame_times, beats)  # raw (pre-log) ratios for the gates

    # CD-4: the bass stem states a chord's root more reliably than the full
    # mix — a small per-beat bonus toward whatever root the bass agrees
    # with, skipped silently (not an error) when there's no bass stem, or
    # its feature extraction hits an edge case (e.g. a near-silent bass
    # part on a mostly-acoustic passage).
    bass_windows = None
    if bass_paths:
        try:
            bass_y, bass_sr = librosa.load(str(bass_paths[0]), sr=None, mono=True)
            bass_chroma, _, bass_frame_times = _compute_chord_chroma(bass_y, bass_sr)
            bass_windows = _beat_windowed_chroma(bass_chroma, bass_frame_times, beats)
        except Exception:
            bass_windows = None

    # CD-8: the per-beat template scores that feed the ROOT decode are
    # deliberately UNGATED. The CD-2/CD-5 gates answer "which quality", which
    # is not the question this stage asks, and their -1.0 veto would knock a
    # root's best-fitting template out of contention on a threshold that has
    # nothing to do with whether that root is being played. CD-4's bass root
    # bonus, by contrast, is exactly a root-level piece of evidence, so it
    # still applies here.
    n_beats = len(beats) - 1
    template_scores = np.zeros((n_beats, len(CHORD_TEMPLATE_LABELS)))
    for i, window_chroma in enumerate(main_windows):
        norm = np.linalg.norm(window_chroma)
        normed_chroma = window_chroma / norm if norm > 0 else window_chroma
        scores = CHORD_TEMPLATE_MATRIX @ normed_chroma
        if bass_windows is not None:
            _apply_bass_root_bonus(scores, bass_windows[i])  # CD-4
        template_scores[i] = scores

    # Each root's evidence for a beat is its best-fitting quality's score;
    # the 13th state is N (no confident chord), held at the same floor the
    # old per-beat check used.
    root_scores = np.zeros((n_beats, 13))
    for root_pc in range(12):
        root_scores[:, root_pc] = template_scores[:, CHORD_TEMPLATE_ROOT_PC == root_pc].max(axis=1)
    root_scores[:, 12] = CHORD_CONFIDENCE_FLOOR

    root_states = _decode_root_sequence(root_scores)
    root_states = _merge_short_root_runs(root_states, root_scores)
    labels = _name_root_runs(root_states, main_windows, gate_windows_raw,
                              _beat_section_labels(beats, sections))  # CD-10

    chords = []
    for i, start in enumerate(beats[:-1]):
        root, quality = labels[i]
        # Confidence is the chosen label's OWN fit at this beat, not the best
        # fit of any template — with quality decided per run, the two are no
        # longer the same number, and the one the UI shows next to a chord
        # name should be about that chord.
        if root is None:
            confidence = float(root_scores[i, 12])
        else:
            confidence = float(template_scores[i, CHORD_TEMPLATE_INDEX[(root, quality)]])
        chords.append({"time": round(float(start), 3), "root": root, "quality": quality,
                        "confidence": round(confidence, 3)})
    return chords, chroma_mean


def key_from_chords(chords: list, chroma_mean: "np.ndarray" = None) -> dict | None:
    """A tonic-frequency key estimate from the chord lane (BT-04) itself,
    used in analyze_track to override detect_key's raw chroma-profile
    correlation when confident chords exist. Caught by a real song where
    detect_key confidently reported C# minor while the chord lane clearly
    showed A as the tonic (270/417 beats some form of A, next-most-common
    barely a fifth of that) — the classical Krumhansl major/minor profiles
    detect_key correlates against fit blues/rock's dominant-7-heavy
    harmony poorly to begin with, where this song's chords are a much
    more direct signal.

    Tonic is found by Krumhansl-Schmuckler key-profile correlation over the
    chord-content histogram (BT-03b, "Hotel California" pass), replacing an
    earlier "most frequent chord root is the tonic" rule. That rule's own
    caveat — "a real song can spend more beats on IV or bVII than I" — turned
    out to be Hotel California exactly: Bm-F#-A-E-G-D-Em-F# is plainly B minor,
    yet root-counting ranks E and F# highest and B nearly lowest and returns a
    confident "E minor". Correlating the whole pitch-class content against the
    24 rotated major/minor profiles weighs the tonal hierarchy properly and
    finds B minor even though B is the least-played chord in the loop (it also
    resolved a I-IV two-chord vamp — "That's Entertainment" — that
    root-counting left tied between the two chords).

    Mode is judged directly from minor-3rd vs major-3rd chroma energy at
    that root (whole-song mean, same chroma detect_chords already
    computed) rather than from whichever quality label the single
    most-frequent chord happened to get. This predates detect_chords having
    an explicit "5" (power chord) template (CD-2, chord-detection-v2-spec.md):
    before that, a genuine power chord (root+5th, no 3rd at all) was a tie
    between the maj (0,4,7) and min (0,3,7) templates — both share 2 of 3
    active bins and get zero contribution from the one bin that would tell
    them apart — resolved arbitrarily to whichever template was built first
    (maj), and a distorted guitar's real harmonic series naturally adds
    energy at the major-3rd overtone regardless of the chord's intended
    quality. Both effects systematically biased riff/power-chord-heavy rock
    and metal — a genre this app specifically targets — toward false
    'major' reads. Checking the actual note energy at the chosen tonic
    sidesteps that bias directly rather than inheriting it from a label —
    and stays correct now that "5"-quality chords carry no mode information
    of their own to inherit in the first place. Falls back to the naive
    quality-label rule if no chroma_mean is available (keeps this function
    usable
    without a re-run for any old caller)."""
    # Tonic via Krumhansl-Schmuckler key-profile correlation over a
    # chord-content histogram — NOT "most frequent root" (BT-03b, "Hotel
    # California" pass). A real song can play its tonic chord LEAST of all
    # while sitting on the dominant, relative major, or a bVII/bVI far more:
    # Hotel California's Bm-F#-A-E-G-D-Em-F# is plainly B minor, but counting
    # roots ranks E and F# highest and B nearly lowest, giving a confidently
    # wrong "E minor". Correlating the whole pitch-class content against the 24
    # rotated major/minor key profiles weighs the tonal hierarchy the way
    # key-finding actually works and finds B minor even though B is barely
    # played. The chord lane is a cleaner input for this than raw audio chroma
    # (no timbre, no drone, no bleed), which is exactly why key_from_chords
    # beats detect_key's audio-chroma correlation on chord-rich material.
    hist = np.zeros(12)
    for c in chords:
        if not c.get("root") or c.get("quality") == "N":
            continue
        root_pc = KEY_NOTE_NAMES.index(c["root"])
        for interval in CHORD_QUALITY_INTERVALS.get(c["quality"], (0,)):
            hist[(root_pc + interval) % 12] += 1.0
    if hist.sum() <= 0:
        return None

    scored = []  # (corr, root_pc, mode)
    for mode_name, profile in (("major", KEY_MAJOR_PROFILE), ("minor", KEY_MINOR_PROFILE)):
        profile_norm = profile / profile.sum()
        for root_pc in range(12):
            corr = float(np.corrcoef(hist, np.roll(profile_norm, root_pc))[0, 1])
            scored.append((corr, root_pc, mode_name))
    scored.sort(key=lambda t: t[0], reverse=True)
    best_corr, root_pc, mode_krum = scored[0]
    runner_corr = scored[1][0] if len(scored) > 1 else 0.0
    root = KEY_NOTE_NAMES[root_pc]

    # Margin-aware confidence (BT-03b): a high correlation isn't enough on its
    # own. A power-chord-only song fits several relative/parallel/neighbouring
    # keys almost equally, so the winner can post a high absolute score with a
    # thin margin over the next key — a confident-looking wrong answer. Scaling
    # by the margin makes those genuinely-ambiguous keys report honestly low
    # confidence ("check / correct this"), while a clear tonal centre (wide
    # margin) keeps its full score. See KEY_MARGIN_FULL_CONF.
    margin = best_corr - runner_corr
    confidence = round(max(0.0, best_corr) * min(1.0, margin / KEY_MARGIN_FULL_CONF), 3)

    # Mode: keep the CD-2-era direct chroma check (minor-3rd vs major-3rd
    # energy at the chosen tonic) when chroma is available — it's what makes
    # power-chord-heavy rock/metal read minor when it is minor (a power chord
    # carries no third, so the chord histogram alone can't tell the mode and
    # the profile correlation is a near-coin-flip there). Falls back to the
    # profile-correlation's own mode when there's no chroma to check.
    if chroma_mean is not None:
        minor3 = float(chroma_mean[(root_pc + 3) % 12])
        major3 = float(chroma_mean[(root_pc + 4) % 12])
        mode = "minor" if minor3 >= major3 else "major"
    else:
        mode = mode_krum

    return {"key": root, "mode": mode, "confidence": confidence}


# BT-20 (song-section detection, song-section-detection-spec.md): the same
# beat-synchronous, self-similarity + Foote-novelty recipe the MIR structure
# literature has used since Foote 2000 / MSAF. NOT a verse/chorus transcriber:
# it finds where the song's *texture and harmony* change enough to call a
# boundary, then labels repeated material with the same letter (A/B/C…), so
# the UI can show "this bit here comes back later" and let you jump to / loop a
# section — the same assistive-not-authoritative framing as the chord lane and
# key detection. Semantic names (intro/verse/chorus/solo) are deliberately out
# of scope for a first cut: they need reliable repetition-counting + loudness
# heuristics that mislabel more than they help, and a wrong "Chorus" tag reads
# worse than an honest "Section B".
# A fixed ~1s feature grid, NOT a beat-synchronous one. Beat-sync is the
# textbook choice, but it depends on the beat tracker covering the whole song,
# and a quiet drumless intro (Mull of Kintyre again) gets no beats there — so
# that whole passage collapses into a single feature column and can't be seen
# as its own section. A uniform time grid has no such blind spot, its
# time-mapping is trivial (column j starts at j * window seconds), and at ~1s
# resolution it's easily fine for the coarse boundaries this feature reports.
SECTION_WINDOW_SECONDS = 1.0        # feature-grid resolution: frames pooled into ~1s windows
SECTION_MIN_SECONDS = 8.0           # real-music floor: sections shorter than this get merged away (drop their weakest-novelty boundary) — a 5-second "section" is over-segmentation, not structure
SECTION_KERNEL_HALF_SECONDS = 12.0  # Foote checkerboard half-width in seconds — the timescale section changes are looked for at
SECTION_NOVELTY_DELTA = 0.06        # peak-pick threshold on the normalized novelty curve; higher = fewer, more confident boundaries
SECTION_LABEL_SIM = 0.72            # cosine similarity between two segments' mean features above which they get the SAME letter (are "the same kind of section")
SECTION_MAX_LABELS = 8              # never invent more distinct letters than this — beyond it, structure reads as noise, not sections


def _checkerboard_kernel(half: int) -> "np.ndarray":
    """A Gaussian-radially-tapered checkerboard kernel (Foote 2000): +1 in the
    top-left / bottom-right quadrants (self-similar past & future), -1 in the
    off-diagonal quadrants (past vs future differ). Slid down a self-similarity
    matrix's diagonal it peaks exactly where the block structure switches — a
    section boundary. The Gaussian taper weights the cell nearest the diagonal
    most, so a sharp local change matters more than distant material."""
    axis = np.arange(-half, half)
    xx, yy = np.meshgrid(axis, axis)
    sigma = half / 2.0
    gauss = np.exp(-(xx ** 2 + yy ** 2) / (2 * sigma ** 2))
    return np.sign(xx) * np.sign(yy) * gauss


def _foote_novelty(ssm: "np.ndarray", half: int) -> "np.ndarray":
    """Correlate the checkerboard kernel along the SSM diagonal → a novelty
    curve, one value per beat, normalized to [0,1]. Zero-padded at the ends
    (the very start/end are always boundaries anyway, so their edge artifacts
    don't matter)."""
    n = ssm.shape[0]
    ker = _checkerboard_kernel(half)
    padded = np.pad(ssm, half, mode="constant", constant_values=0.0)
    nov = np.empty(n)
    for i in range(n):
        nov[i] = float(np.sum(ker * padded[i:i + 2 * half, i:i + 2 * half]))
    nov = np.maximum(nov, 0.0)
    peak = nov.max()
    return nov / peak if peak > 0 else nov


def _label_segments(feat_norm: "np.ndarray", bounds: list) -> list:
    """Greedy cosine labeling: walk the segments in order, giving each one an
    existing letter if its mean feature vector is within SECTION_LABEL_SIM of
    that letter's centroid, otherwise a fresh letter (up to SECTION_MAX_LABELS,
    after which the nearest existing letter is reused). Repeated material
    (verse, verse-reprise) collapses to one letter; genuinely new material gets
    its own. Returns a label string per segment."""
    centroids = []  # (unit-normalized centroid, count) per letter
    labels = []
    for a, b in zip(bounds, bounds[1:]):
        m = feat_norm[:, a:b].mean(axis=1)
        m = m / (np.linalg.norm(m) + 1e-9)
        sims = [float(m @ c) for c, _ in centroids]
        best = int(np.argmax(sims)) if sims else -1
        if best >= 0 and (sims[best] >= SECTION_LABEL_SIM or len(centroids) >= SECTION_MAX_LABELS):
            c, cnt = centroids[best]
            merged = (c * cnt + m)
            centroids[best] = (merged / (np.linalg.norm(merged) + 1e-9), cnt + 1)
            labels.append(best)
        else:
            centroids.append((m, 1))
            labels.append(len(centroids) - 1)
    return [chr(ord("A") + i) for i in labels]


def detect_sections(out_dir: Path, beats: list = None) -> list | None:
    """BT-20: coarse song structure — a list of {start, end, label} regions.
    Uses the FULL mix (every stem summed, drums and vocals included) on
    purpose: instrumentation and texture changes (drums or vocals entering, a
    solo) are exactly the cues a section boundary rides on, the opposite of
    detect_chords which strips them. Works on a fixed ~1s feature grid (not the
    beat grid — see SECTION_WINDOW_SECONDS), so a quiet drumless intro is
    covered like anything else. `beats` is accepted for signature stability but
    unused. Returns None (a fine "no reading" — never fatal) when the song is
    too short to have structure worth showing."""
    import librosa

    wavs = [w for w in sorted(out_dir.glob("*.wav"))
            if w.stem.lower() not in ("click", "beat", "beats", "metronome")]
    if not wavs:
        return None

    sources = []
    sr = None
    for w in wavs:
        y, sr = librosa.load(str(w), sr=None, mono=True)
        sources.append(y)
    max_len = max(len(y) for y in sources)
    mono = np.zeros(max_len, dtype=np.float32)
    for y in sources:
        mono[:len(y)] += y

    hop = 512
    song_end = float(len(mono) / sr)
    frame_sec = hop / sr
    pool = max(1, int(round(SECTION_WINDOW_SECONDS / frame_sec)))  # frames per ~1s window
    win_sec = pool * frame_sec
    min_win = max(2, int(round(SECTION_MIN_SECONDS / win_sec)))

    # Timbre (MFCC — catches instrumentation/texture) + harmony (chroma —
    # catches a verse/chorus that differs by chords), the two complementary
    # feature families the structure literature stacks — pooled from the native
    # frame rate into fixed ~1s windows.
    mfcc = librosa.feature.mfcc(y=mono, sr=sr, n_mfcc=13, hop_length=hop)
    chroma = librosa.feature.chroma_cqt(y=mono, sr=sr, hop_length=hop)
    n_frames = min(mfcc.shape[1], chroma.shape[1])
    n = n_frames // pool
    if n < 2 * min_win:
        return None

    def _pool(x):
        usable = n * pool
        return x[:, :usable].reshape(x.shape[0], n, pool).mean(axis=2)

    def _znorm(x):
        return (x - x.mean(axis=1, keepdims=True)) / (x.std(axis=1, keepdims=True) + 1e-9)

    feat = np.vstack([_znorm(_pool(mfcc[:, :n_frames])), _znorm(_pool(chroma[:, :n_frames]))])
    feat_norm = feat / (np.linalg.norm(feat, axis=0, keepdims=True) + 1e-9)
    ssm = feat_norm.T @ feat_norm  # cosine self-similarity, one column/row per ~1s window

    half = max(2, min(int(round(SECTION_KERNEL_HALF_SECONDS / win_sec)), n // 2 - 1))
    novelty = _foote_novelty(ssm, half)

    peaks = librosa.util.peak_pick(
        novelty, pre_max=min_win, post_max=min_win,
        pre_avg=min_win, post_avg=min_win,
        delta=SECTION_NOVELTY_DELTA, wait=min_win)

    # Fixed grid → trivial time-mapping: window j starts at j * win_sec, and the
    # final boundary is the true song end.
    boundtimes = np.concatenate([np.arange(n) * win_sec, [song_end]])

    bounds = [0] + [int(p) for p in peaks if min_win <= int(p) <= n - min_win] + [n]
    bounds = sorted(set(bounds))
    if len(bounds) < 2:
        return None

    # Real-music floor: merge away any segment shorter than SECTION_MIN_SECONDS
    # by dropping the weaker (lower-novelty) of the boundaries bordering it,
    # until every surviving section clears the floor. A 5-second "section" is
    # over-segmentation from a transient (a fill, a single loud hit), not
    # structure worth showing.
    def _novelty_at(col):
        return float(novelty[col]) if 0 <= col < len(novelty) else 1.0

    while len(bounds) > 2:
        durs = [boundtimes[b] - boundtimes[a] for a, b in zip(bounds, bounds[1:])]
        i = int(np.argmin(durs))
        if durs[i] >= SECTION_MIN_SECONDS:
            break
        cands = []
        if i > 0:
            cands.append(i)          # drop the left border of segment i
        if i + 1 < len(bounds) - 1:
            cands.append(i + 1)      # drop the right border of segment i
        if not cands:
            break
        bounds.pop(min(cands, key=lambda k: _novelty_at(bounds[k])))

    labels = _label_segments(feat_norm, bounds)

    # Collapse consecutive same-letter segments (a boundary the novelty found
    # inside what turns out to be one kind of section) into a single run.
    merged_bounds = [bounds[0]]
    merged_labels = []
    for idx, label in enumerate(labels):
        if merged_labels and merged_labels[-1] == label:
            merged_bounds[-1] = bounds[idx + 1]
        else:
            merged_labels.append(label)
            merged_bounds.append(bounds[idx + 1])

    sections = []
    for (a, b), label in zip(zip(merged_bounds, merged_bounds[1:]), merged_labels):
        start = float(boundtimes[a])
        end = float(boundtimes[min(b, len(boundtimes) - 1)])
        if end - start <= 0:
            continue
        sections.append({"start": round(start, 3), "end": round(end, 3), "label": label})
    return sections or None


def analyze_track(out_dir: Path) -> dict:
    """BT-01/BT-16/BT-03/BT-04: best-effort tempo + reference-pitch + key +
    chord analysis. Tempo comes from the drums stem (present for every
    model) via librosa's tempo estimator; pitch offset from A=440 (in
    cents) and detected key both come from librosa run on the first
    harmonic-ish stem available; chords (see detect_chords) need the beat
    grid computed just above them. Any figure is simply omitted from the
    result if its stem is missing or the estimate fails — a missing
    reading is fine; this must never be the reason a separation run
    fails."""
    import librosa
    import librosa.feature.rhythm

    result = {"version": ANALYSIS_VERSION}

    drums_matches = _find_stems_fuzzy(
        out_dir, exact_names=("drums",), hint_words=("drum", "kit", "percussion"))
    drums_path = drums_matches[0] if drums_matches else None
    if drums_path is not None:
        try:
            y, sr = librosa.load(str(drums_path), sr=None, mono=True)
            # librosa's tempo estimator defaults to a start_bpm=120 prior,
            # which on fast material reliably locks onto half the true
            # tempo instead (the autocorrelation genuinely finds stronger
            # periodicity at half-speed for some drum patterns — this
            # isn't a fluke of one song). Verified against this project's
            # own real tracks: default settings misread four different
            # fast rock/metal songs at ~85-88 BPM when the true tempo is
            # ~170-178; a start_bpm=140 prior corrects all four to within
            # a few BPM of their known tempo while leaving every
            # already-correct mid-tempo track (~90-115 BPM) completely
            # unchanged — the true tempo dominates the estimate regardless
            # of prior once it's not competing with a spuriously-stronger
            # half-tempo peak.
            onset_env = librosa.onset.onset_strength(y=y, sr=sr)
            tempo = librosa.feature.rhythm.tempo(onset_envelope=onset_env, sr=sr, start_bpm=140)
            bpm = float(np.asarray(tempo).reshape(-1)[0])
            if bpm > 0:
                result["bpm"] = round(bpm, 1)

            # BT-02: the beat grid — individual beat timestamps, not just a
            # single averaged BPM figure. Reuses the same onset envelope/
            # prior as the BPM estimate above (same half-tempo failure mode
            # this start_bpm already corrects for) so the two stay
            # consistent with each other. Powers the click stem and any
            # future beat-aligned UI; a separate try so a beat-tracking
            # failure doesn't cost the BPM reading that already succeeded.
            try:
                _, beat_frames = librosa.beat.beat_track(onset_envelope=onset_env, sr=sr, start_bpm=140)
                beat_times = librosa.frames_to_time(beat_frames, sr=sr)
                if len(beat_times):
                    result["beats"] = [round(float(t), 3) for t in beat_times]
            except Exception:
                pass
        except Exception:
            pass

    # BT-02 fallback (real-song fix, "Mull of Kintyre" pass): the beat grid —
    # and therefore the whole chord lane, which is windowed per beat interval
    # — was derived ONLY from the drums stem. A drumless song (a fingerpicked
    # acoustic piece, a hymn, the quiet intro before the band comes in) has no
    # drums.wav worth tracking, so it produced no beats at all and an entirely
    # empty chord lane — nothing for the Mixer chord ribbon or AI Lab to show.
    # A plucked/strummed chord is a perfectly good onset source, so when the
    # drums stem is missing or yielded no beats, fall back to onset tracking on
    # the pitched stems (bass included — its note onsets help). Same start_bpm
    # prior as the drums path so the two stay consistent; a separate try so a
    # fallback failure never costs readings that already succeeded.
    if "beats" not in result:
        try:
            fb_paths = _find_stems_fuzzy(
                out_dir, exact_names=("other", "guitar", "piano", "bass"),
                hint_words=("guitar", "piano", "keys", "synth", "organ", "string", "bass"),
                exclude_words=("vocal", "vox", "voice", "drum", "kit", "perc"))
            fb_sources = []
            fb_sr = None
            for p in fb_paths:
                fy, fb_sr = librosa.load(str(p), sr=None, mono=True)
                fb_sources.append(fy)
            if fb_sources:
                fb_len = max(len(fy) for fy in fb_sources)
                fb_mono = np.zeros(fb_len, dtype=np.float32)
                for fy in fb_sources:
                    fb_mono[:len(fy)] += fy
                fb_onset = librosa.onset.onset_strength(y=fb_mono, sr=fb_sr)
                if "bpm" not in result:
                    fb_tempo = librosa.feature.rhythm.tempo(onset_envelope=fb_onset, sr=fb_sr, start_bpm=140)
                    fb_bpm = float(np.asarray(fb_tempo).reshape(-1)[0])
                    if fb_bpm > 0:
                        result["bpm"] = round(fb_bpm, 1)
                _, fb_frames = librosa.beat.beat_track(onset_envelope=fb_onset, sr=fb_sr, start_bpm=140)
                fb_times = librosa.frames_to_time(fb_frames, sr=fb_sr)
                if len(fb_times):
                    result["beats"] = [round(float(t), 3) for t in fb_times]
        except Exception:
            pass

    pitched_matches = _find_stems_fuzzy(
        out_dir, exact_names=("other", "guitar", "piano"),
        hint_words=("guitar", "piano", "keys", "synth", "organ", "string"),
        exclude_words=("vocal", "vox", "voice", "drum", "kit", "perc", "bass"))
    for stem_path in pitched_matches:
        try:
            y, sr = librosa.load(str(stem_path), sr=None, mono=True)
            tuning = librosa.estimate_tuning(y=y, sr=sr)
            result["pitch_offset_cents"] = round(float(tuning) * 100, 1)
            key = detect_key(y, sr)
            if key:
                result["key"] = key
            break
        except Exception:
            continue

    # BT-20: coarse song structure (see detect_sections). Its own try — a
    # segmentation failure never costs the readings above it — and, like every
    # other field here, simply omitted when there's no confident reading.
    #
    # CD-10 moved this ABOVE chord detection, because the chord lane now uses
    # the repeat labels: a section that comes round twice should not be
    # annotated two different ways (see _name_root_runs). Nothing else about
    # the ordering matters — detect_sections needs only the beat grid, which
    # is already computed, and it was already run for every track, so this
    # costs nothing extra. detect_chords treats missing sections as "pool per
    # root across the whole song", so a segmentation failure degrades the
    # chord lane's consistency rather than breaking it.
    sections = None
    try:
        sections = detect_sections(out_dir, result.get("beats"))
        if sections:
            result["sections"] = sections
    except Exception:
        sections = None

    # BT-04: needs the beat grid above it, so runs late and is skipped
    # entirely if beat tracking didn't produce one — separate try so a
    # chord-detection failure never costs the bpm/beats/key readings that
    # already succeeded.
    try:
        chord_result = detect_chords(out_dir, result.get("beats"), sections)
        if chord_result:
            chords, chroma_mean = chord_result
            result["chords"] = chords
            chord_key = key_from_chords(chords, chroma_mean)
            if chord_key:
                result["key"] = chord_key  # overrides detect_key's chroma-profile guess — see key_from_chords' docstring
    except Exception:
        pass

    return result


# Keyed by out_dir, holding (mtime at last read, parsed contents) — server.py
# calls read_analysis/ensure_analysis from most request handlers (stem info,
# trackinfo, song structure, chord/key lookups, ...), so re-reading and
# re-parsing the same JSON file from disk on every one of those adds up. A
# stat() to compare mtimes is far cheaper than the read+parse it lets us skip,
# and still picks up a change made outside this cache (e.g. a re-separation
# in another process) on the next call.
_analysis_cache: dict[Path, tuple[float, dict]] = {}


def read_analysis(out_dir: Path) -> dict:
    meta_file = out_dir / ANALYSIS_FILE
    try:
        mtime = meta_file.stat().st_mtime
    except OSError:
        _analysis_cache.pop(out_dir, None)
        return {}
    cached = _analysis_cache.get(out_dir)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        analysis = json.loads(meta_file.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    _analysis_cache[out_dir] = (mtime, analysis)
    return analysis


def write_analysis(out_dir: Path, analysis: dict) -> None:
    meta_file = out_dir / ANALYSIS_FILE
    meta_file.write_text(json.dumps(analysis))
    _analysis_cache[out_dir] = (meta_file.stat().st_mtime, analysis)


def ensure_analysis(out_dir: Path) -> dict:
    """Return cached analysis if current; otherwise (re)compute and cache.
    Lets stems separated before an analysis reading existed get backfilled
    lazily (on next 'separate', 'list', or app open) rather than requiring a
    forced re-separation. The version check matters as much as the existence
    check: a cache written before ANALYSIS_VERSION's readings existed would
    otherwise be served forever with those keys silently missing — the
    browser's click stem doing nothing because a pre-beat-grid cache never
    gains a "beats" key was exactly this bug."""
    existing = read_analysis(out_dir)
    if existing and existing.get("version", 1) >= ANALYSIS_VERSION:
        return existing
    try:
        analysis = analyze_track(out_dir)
    except Exception:
        analysis = {}
    if analysis:
        write_analysis(out_dir, analysis)
        return analysis
    return existing


# --- AI Lab "Song Structure" (SS-1, ai-lab-song-structure-spec.md) ---------
# A deterministic, per-section structural summary built entirely from the
# cached analysis + the stems — the trustworthy backbone the (later) LLM pass
# annotates. No LLM here, no network, nothing to hallucinate: just "what the
# detector already found, sliced per section and made legible for a player."

_ROMAN_BY_SEMITONE = ["I", "bII", "II", "bIII", "III", "IV", "#IV", "V", "bVI", "VI", "bVII", "VII"]


def _roman_numeral(root_pc: int, quality: str, key_root_pc: int) -> str:
    """A chord's Roman numeral relative to the song's tonic, by semitone
    degree: uppercase for major/dominant/power, lowercase for minor, with a
    flat/sharp accidental for chromatic degrees. Deliberately simple (assistive
    theory, like everything else here) but it spells the common cases the
    conventional way — in A minor, Am/F/C/G/Dm/Em read i/bVI/bIII/bVII/iv/v;
    Hotel California's Bm/F#/A/E/G/D/Em read i/V/bVII/IV/bVI/bIII/iv."""
    deg = (root_pc - key_root_pc) % 12
    num = _ROMAN_BY_SEMITONE[deg]
    if quality == "min":
        return num.lower()
    if quality in ("7", "5"):
        return num + quality
    return num


def _chord_display_name(root: str, quality: str) -> str:
    return root + ("" if quality == "maj" else "m" if quality == "min" else quality)


def _section_progression(section_chords: list, key_root_pc) -> tuple:
    """Collapse a section's per-beat chords into a compact run string of chord
    names (consecutive repeats merged) plus the parallel Roman-numeral string
    when a song tonic is known. Returns ("Am – F – C – G", "i – bVI – bIII – bVII")."""
    runs = []
    for c in section_chords:
        if not c.get("root") or c.get("quality") == "N":
            continue
        pair = (c["root"], c["quality"])
        if not runs or runs[-1] != pair:
            runs.append(pair)
    letters = " – ".join(_chord_display_name(r, q) for r, q in runs)
    roman = ""
    if key_root_pc is not None and runs:
        roman = " – ".join(
            _roman_numeral(KEY_NOTE_NAMES.index(r), q, key_root_pc)
            for r, q in runs if r in KEY_NOTE_NAMES)
    return letters, roman


STRUCTURE_FILE = "structure.json"


def _read_song_structure_cache(out_dir: Path) -> dict:
    f = out_dir / STRUCTURE_FILE
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _write_song_structure_cache(out_dir: Path, analysis_version, section_count: int, result: dict) -> None:
    (out_dir / STRUCTURE_FILE).write_text(json.dumps(
        {"analysis_version": analysis_version, "section_count": section_count, "result": result}))


def song_structure(out_dir: Path) -> dict | None:
    """SS-1: a part-by-part structural summary for a guitarist learning the
    song. One entry per detected section (BT-20) with its timing, length in
    bars, chord progression (letters + Roman numerals), its own tonal centre,
    and which stems are playing + how loud — all sliced straight from the
    cached analysis and the stems. Returns None when there are no confident
    sections to describe (the UI then falls back to the LLM's general knowledge
    of the song, clearly labelled).

    Real user report (a several-minute ripped song, multiple stems, freeze
    reported after repeatedly opening/leaving the AI Lab Song Structure mode):
    this function used to fully re-decode EVERY stem's audio via librosa on
    every single call, with no caching at all — unlike ensure_analysis, which
    is cached. Re-opening Song Structure re-triggered that full per-stem
    decode-and-RMS pass from scratch every time, real, avoidable server load
    and latency that only gets worse the longer/more-multi-stem the song is.
    Cached the same way ensure_analysis caches (a JSON file next to it),
    invalidated whenever the underlying analysis version or section count
    changes — both of which only change when analyze_track itself reruns, the
    same contract ensure_analysis already relies on."""
    import numpy as np
    import librosa

    analysis = ensure_analysis(out_dir)
    sections = analysis.get("sections")
    if not sections:
        return None

    cached = _read_song_structure_cache(out_dir)
    if cached.get("analysis_version") == analysis.get("version") and cached.get("section_count") == len(sections):
        return cached.get("result")

    chords = analysis.get("chords") or []
    beats = analysis.get("beats") or []
    song_key = analysis.get("key")
    key_root_pc = (KEY_NOTE_NAMES.index(song_key["key"])
                   if song_key and song_key.get("key") in KEY_NOTE_NAMES else None)

    # Per-stem RMS per section — the "what's playing here / how loud is it"
    # signal, ours for free from the stems the separation already produced.
    wavs = [w for w in sorted(out_dir.glob("*.wav"))
            if w.stem.lower() not in ("click", "beat", "beats", "metronome")]
    stem_rms = {}  # display name -> per-section RMS list
    for w in wavs:
        try:
            y, sr = librosa.load(str(w), sr=None, mono=True)
        except Exception:
            continue
        per = []
        for sec in sections:
            a, b = int(sec["start"] * sr), int(sec["end"] * sr)
            seg = y[max(0, a):max(0, b)]
            per.append(float(np.sqrt(np.mean(seg ** 2))) if len(seg) else 0.0)
        stem_rms[w.stem.replace("_", " ")] = per

    # A stem is "active" in a section if it's a decent fraction of that stem's
    # own loudest section (so a stem that's silent here but loud elsewhere
    # reads as out); section loudness is the summed energy vs the peak section.
    stem_active = {}
    for name, per in stem_rms.items():
        mx = max(per) if per else 0.0
        stem_active[name] = [(mx > 0 and r > 0.18 * mx and r > 1e-4) for r in per]
    total_per = [sum(stem_rms[n][i] for n in stem_rms) for i in range(len(sections))]
    mx_total = max(total_per) if total_per else 0.0

    def _loudness(i):
        if mx_total <= 0:
            return "—"
        r = total_per[i] / mx_total
        return "full" if r >= 0.75 else "medium" if r >= 0.4 else "quiet"

    parts = []
    for i, sec in enumerate(sections):
        s, e = sec["start"], sec["end"]
        sec_chords = [c for c in chords if s <= c["time"] < e]
        letters, roman = _section_progression(sec_chords, key_root_pc)
        n_beats = sum(1 for t in beats if s <= t < e)
        parts.append({
            "index": i,
            "label": sec.get("label"),
            "start": round(float(s), 3),
            "end": round(float(e), 3),
            "bars": round(n_beats / 4) if n_beats else 0,   # assumes 4/4 — no time-sig detection yet
            "beats": n_beats,
            "key": key_from_chords(sec_chords) if sec_chords else None,
            "progression": letters,
            "progression_roman": roman,
            "dynamics": {
                "active_stems": [n for n in stem_rms if stem_active[n][i]],
                "loudness": _loudness(i),
            },
        })

    result = {"song": {"key": song_key, "tempo": analysis.get("bpm")}, "parts": parts}
    _write_song_structure_cache(out_dir, analysis.get("version"), len(sections), result)
    return result


# V4-R1a (rate-my-take-spec.md §3/§6): the research spike's scoring core.
# Confidence-weighted per-beat agreement between a dry take and the
# isolated guitar stem it's meant to match — pitch via chroma cosine
# similarity (octave/tone-blind, so a Strat take vs. a Les Paul record
# compares fairly), timing via onset-envelope cross-correlation in a small
# window, confidence via reference-stem RMS (a beat where the reference
# guitar is nearly silent shouldn't be scored as if it were authoritative).
RATE_ONSET_LAG_WINDOW_MS = 150  # widened from spec §3's original 80ms — see timing_score's comment below
RATE_PITCH_WEIGHT = 0.6
RATE_TIMING_WEIGHT = 0.4
RATE_CONFIDENCE_FLOOR = 0.02  # reference RMS below this = no real signal to score against, excluded from the aggregate
# Vibrato spreads a note's pitch content across its own neighboring semitone
# bins in the chroma vector — two independent vibrato sweeps on "the same"
# note don't line up bin-for-bin, which can read as pitch disagreement even
# though a listener hears the same note. A small circular smoothing kernel
# blurs each chroma bin's energy slightly into its immediate neighbors
# before comparing, so real player-to-player vibrato/intonation variance
# costs a bit less than getting the wrong note outright.
#
# Deliberately weak, after measuring the tradeoff directly: a synthetic
# genuinely-wrong-note take (root shifted 1-4 semitones, no vibrato at all)
# scored pitch=0.68 with no smoothing, but 0.84 at the first version's
# (0.15, 0.70, 0.15) weights — the smoothing was blurring wrong-note
# discrimination away almost as much as it helped real vibrato, and
# realistic vibrato/intonation wobble (+-30-50 cents, well under a full
# semitone) barely benefited from smoothing at all either way (>=0.98 with
# or without it) — raw chroma cosine similarity already tolerates that much
# on its own, since it falls mostly within the same bin. The only case
# smoothing meaningfully helped was extreme (70-100 cent) mistuning, which
# reads more as playing sharp/flat than vibrato. Kept small rather than
# removed entirely, as a modest safety margin for that extreme case,
# without meaningfully compromising wrong-note discrimination the way the
# original weights did.
CHROMA_VIBRATO_SMOOTH_KERNEL = (0.05, 0.90, 0.05)  # (prev semitone, self, next semitone)

# Real-audio finding (rate-my-take-spec.md's Update): chroma cosine
# similarity is octave-blind and averaged across a whole beat window, which
# is exactly right for chords/rhythm but far too coarse for a monophonic
# solo — proven with a "guitar stem vs. itself, 5 seconds misaligned"
# sanity test, which SHOULD read as ~0% (completely different content) but
# read as 59% on chroma alone, since a solo that stays in one key/scale
# still shares most of its pitch classes with any other few-second excerpt
# of itself. Real pitch-tracking (fundamental frequency, not aggregate
# pitch-class energy) discriminates a specific wrong note the way a
# listener does; the same sanity test reads ~100% at zero offset and ~0%
# at 5 seconds off once real F0 comparison is used instead.
#
# Confidence filtering (RATE_PITCH_VOICED_PROB_FLOOR) turned out to matter
# as much as the F0 tracking itself: a home-recorded dry take is noisier
# than the pristine separated reference stem, and low-confidence pyin
# frames (bends mid-slide, palm-muted transients, string noise, silence)
# produce essentially random pitch estimates that read as wild "wrong
# note" cents differences even on a genuinely well-played take if left
# unfiltered. Measured directly on a real Good/Bad take pair: unfiltered
# F0 gave mean pitch 0.41 (Good) vs. 0.10 (Bad) — real discrimination,
# but noisy; filtering to only high-confidence frames on both sides
# sharpened that to median 0.84 (Good) vs. 0.00 (Bad).
#
# A beat with no confident F0 reading on either side (a chord strum, a
# palm-muted chug, near-silence) falls back to the chroma method above —
# monophonic pitch tracking doesn't apply there, chroma still does.
RATE_PITCH_FMIN_HZ = 82.4    # E2, low E string open
RATE_PITCH_FMAX_HZ = 1318.5  # E6, generous headroom for high frets/bends
RATE_PITCH_VOICED_PROB_FLOOR = 0.5  # pyin frames below this confidence are excluded, not just low-weighted
RATE_PITCH_CENTS_WINDOW = 100  # cents (~1 semitone); beyond this a note reads as genuinely different, not intonation/vibrato

# First real-data calibration pass (rate-my-take-spec.md's third Update).
# Still not "done" — one real Good/Bad pair is enough to move off the
# original arbitrary 0.3/0.9 (which was never checked against anything
# real), not enough to fit precisely. A real Good/Bad pair with monophonic
# pitch-tracking (see RATE_PITCH_CENTS_WINDOW above) scored raw 0.688
# (Good) and 0.572 (Bad) — a genuine but narrow gap. Deliberately NOT
# fit exactly to those two numbers (e.g. floor/ceiling chosen so Good
# lands on some target percentage and Bad on another): with only two data
# points, any straight line can be solved to hit two arbitrary targets
# exactly, which would prove nothing about whether the mapping
# generalizes to a third take — that's overfitting, not calibration.
# Instead these bracket the observed raw range with margin on both sides:
# floor sits just below Bad's raw score (so Bad reads low but doesn't get
# slammed to a literal 0%, leaving room below for a genuinely worse take
# to still read lower), ceiling sits comfortably above Good's raw score
# (so a better take than this "Good" one still has room to climb, rather
# than every reasonably-good take maxing out at 100%). Needs more real
# Good/Bad/Variation triples to tighten further — see cmd_rate's printed
# reminder of exactly that.
# Second real-data calibration pass, after RATE_CHROMA_SHARPEN_POWER's
# fallback-pitch fix above changed the raw-score distribution (as expected —
# see that fix's comment). Same three real dry takes, this time scored by
# the app itself (correct per-take offset, unlike this session's own earlier
# guessed-offset reproduction): good take raw 0.59 (16% under the old 0.55/
# 0.80 mapping), best take raw 0.763 (85.2%), bad take unknown exact raw
# (clamped to 0% — was at or below the old 0.55 floor). User's own ears:
# bad "could score a few percent higher" (not literal 0%), good "should be
# over 50% at least", best "OK, could be up to 90%". Floor/ceiling solved
# from the two known-exact raw values against those two targets (good ->
# ~55%, best -> ~88%, leaving headroom on both sides rather than snapping
# exactly to 50/90): span = (0.763-0.59)/(0.88-0.55) = 0.524, floor =
# 0.59-0.55*0.524 = 0.302. Rounded to 0.30/0.83. Bad take's exact raw score
# still isn't known (only bounded above by the *old* floor, which no longer
# applies post-sharpening) — `overall_raw` is now also shown in the AI Lab
# UI (see ailab.js) specifically so this doesn't require guessing next
# time; still needs one more real check that the bad take's new pct lands
# in the few-percent range its raw score is expected to produce.
RATE_CALIBRATION_FLOOR = 0.30   # raw blended score presumed to map to ~0%
RATE_CALIBRATION_CEILING = 0.83  # raw blended score presumed to map to ~100%
RATE_OFFSET_SEARCH_MIN_QUALITY = 0.15  # below this, refine_offset's match is noise, not a real alignment


def _smooth_chroma_for_vibrato(vec: "np.ndarray") -> "np.ndarray":
    """Circularly blurs a 12-bin chroma vector across its own semitone
    neighbors — see CHROMA_VIBRATO_SMOOTH_KERNEL's comment for why. Circular
    (np.roll, not a plain shift) because chroma bins wrap: the semitone
    'below' bin 0 (C) is bin 11 (B), not nothing."""
    prev_w, self_w, next_w = CHROMA_VIBRATO_SMOOTH_KERNEL
    return self_w * vec + prev_w * np.roll(vec, 1) + next_w * np.roll(vec, -1)


# Real-data bug (three real takes of the same solo): whenever pyin can't get
# a confident monophonic reading on both sides for a beat (chords, palm
# mutes, pick noise, quiet passages — the majority of beats on a real "bad"
# take, since sloppy playing is exactly what breaks a clean monophonic pitch
# read), pitch scoring falls back to plain chroma cosine similarity — and
# that fallback turned out to be almost uninformative: measured directly on
# the real takes' own chroma-fallback beats, a plainly *bad* take's fallback
# scores ran 0.60-0.98 (mean 0.84), while a genuinely good take's ran barely
# any higher (0.72-0.99, mean 0.95) — nowhere near the ~5%-vs-~80% spread a
# guitarist hears. Root cause: raw chroma vectors from real guitar audio
# share so much broadband harmonic energy that cosine similarity between
# almost any two of them clusters high regardless of whether the actual
# notes match — the same coarseness already documented in
# RATE_PITCH_CENTS_WINDOW's docstring for whole-take chroma comparison, just
# resurfacing here in the fallback path. Raising each (already
# vibrato-smoothed) chroma vector to a power before the cosine similarity
# sharpens it — bins near the peak keep dominating, everything else shrinks
# toward zero — without touching the vibrato-tolerant smoothing above it.
# Power 4 was picked by directly comparing the fallback-beat score
# distributions across powers 1/2/4/8 on the three real takes: power 4 pulls
# the bad take's mean down substantially (0.84 -> 0.33) while the good take
# stays clearly separated (0.95 -> 0.77); power 8 over-sharpens and starts
# collapsing every take's fallback scores toward zero, losing the
# separation it's meant to preserve.
RATE_CHROMA_SHARPEN_POWER = 4


def _sharpen_chroma(vec: "np.ndarray") -> "np.ndarray":
    sharpened = np.clip(vec, 0.0, None) ** RATE_CHROMA_SHARPEN_POWER
    norm = np.linalg.norm(sharpened)
    return sharpened / norm if norm > 0 else sharpened


def _extract_confident_f0(y: "np.ndarray", sr: int, time_offset: float) -> tuple:
    """Monophonic pitch contour via pyin, confidence-filtered — see
    RATE_PITCH_VOICED_PROB_FLOOR's docstring for why the filtering matters
    as much as the tracking itself. Returns (f0_hz, times) with every
    low-confidence/unvoiced frame already dropped, so callers never see
    them. time_offset shifts the returned times into the same song-time
    axis every other reading in score_take already uses (take audio needs
    +offset_sec; a reference excerpt that doesn't start at song-time 0
    needs its own excerpt start — same idiom as chroma/onset above)."""
    import librosa

    f0, _, voiced_prob = librosa.pyin(y, fmin=RATE_PITCH_FMIN_HZ, fmax=RATE_PITCH_FMAX_HZ, sr=sr)
    times = librosa.times_like(f0, sr=sr) + time_offset
    confident = ~np.isnan(f0) & (voiced_prob >= RATE_PITCH_VOICED_PROB_FLOOR)
    return f0[confident], times[confident]


def score_take(take_path: Path, reference_path: Path, beats: list, offset_sec: float = 0.0) -> dict:
    """offset_sec: take.wav's sample 0 corresponds to song-time offset_sec
    — substitutes here for the shared-transport-clock alignment the real
    in-app capture (R1b) will provide for free (see spec §1.2/§3); this
    spike takes an already-recorded WAV with no such clock, so the caller
    has to say where it starts. NOT auto-detected — get this wrong and
    every score in the run is meaningless, not just off by a little."""
    import librosa

    take_y, sr = librosa.load(str(take_path), sr=None, mono=True)
    ref_y, _ = librosa.load(str(reference_path), sr=sr, mono=True)  # resampled to the take's rate

    if not beats or len(beats) < 2:
        # No beat grid — fixed 0.5s windows, per spec §3's fallback. The
        # overlap is bounded by the take's own duration and by however much
        # of the reference remains after offset_sec (not the reference's
        # full duration) — a take starting late in a long reference file
        # would otherwise get a duration bigger than what's actually left
        # to compare against, and negative "duration" was even possible on
        # a real test (a fixed offset applied to a take longer than the
        # remaining reference), silently producing 0 beats.
        duration = min(len(take_y) / sr, len(ref_y) / sr - offset_sec)
        beats = list(np.arange(0, max(duration, 0), 0.5))
        if len(beats) < 2:
            return {"beats": [], "overall_pct": None, "overall_raw": None,
                     "overall_pitch": None, "overall_timing": None}

    take_chroma = librosa.feature.chroma_cqt(y=take_y, sr=sr)
    take_chroma_t = librosa.frames_to_time(np.arange(take_chroma.shape[1]), sr=sr) + offset_sec
    ref_chroma = librosa.feature.chroma_cqt(y=ref_y, sr=sr)
    ref_chroma_t = librosa.frames_to_time(np.arange(ref_chroma.shape[1]), sr=sr)

    take_onset = librosa.onset.onset_strength(y=take_y, sr=sr)
    take_onset_t = librosa.frames_to_time(np.arange(len(take_onset)), sr=sr) + offset_sec
    ref_onset = librosa.onset.onset_strength(y=ref_y, sr=sr)
    ref_onset_t = librosa.frames_to_time(np.arange(len(ref_onset)), sr=sr)

    # Monophonic pitch tracking (see RATE_PITCH_CENTS_WINDOW's docstring for
    # why chroma alone is too coarse for a solo) — used per-beat below
    # whenever both sides have a confident reading; falls back to chroma
    # otherwise (a chord strum, a palm-muted chug, near-silence). pyin is
    # meaningfully slower than chroma/onset, so it only ever runs over the
    # take's own span of the reference (beats is already trimmed to that
    # span by the caller — trim_beats_to_take_span) rather than the whole
    # reference file, which can be several minutes for one scored take.
    ref_pitch_lo = max(0.0, beats[0] - 1.0)
    ref_pitch_hi = min(len(ref_y) / sr, beats[-1] + 1.0)
    ref_y_for_pitch = ref_y[int(ref_pitch_lo * sr):int(ref_pitch_hi * sr)]
    take_f0, take_f0_t = _extract_confident_f0(take_y, sr, offset_sec)
    ref_f0, ref_f0_t = _extract_confident_f0(ref_y_for_pitch, sr, ref_pitch_lo)
    onset_hop_sec = librosa.frames_to_time(1, sr=sr)

    lag_window_sec = RATE_ONSET_LAG_WINDOW_MS / 1000
    beat_scores = []
    for start, end in zip(beats, beats[1:]):
        take_mask = (take_chroma_t >= start) & (take_chroma_t < end)
        ref_mask = (ref_chroma_t >= start) & (ref_chroma_t < end)
        if not np.any(take_mask) or not np.any(ref_mask):
            beat_scores.append({"time": round(float(start), 3), "score": None, "confidence": 0.0})
            continue

        take_f0_beat = take_f0[(take_f0_t >= start) & (take_f0_t < end)]
        ref_f0_beat = ref_f0[(ref_f0_t >= start) & (ref_f0_t < end)]
        if len(take_f0_beat) and len(ref_f0_beat):
            # Confident monophonic pitch on both sides — compare the actual
            # note, not aggregate pitch-class energy (see
            # RATE_PITCH_CENTS_WINDOW's docstring for why this matters).
            cents = 1200 * np.log2(np.median(take_f0_beat) / np.median(ref_f0_beat))
            pitch_score = max(0.0, 1.0 - (abs(cents) / RATE_PITCH_CENTS_WINDOW) ** 2)
        else:
            # No confident monophonic reading on one or both sides (a chord,
            # a palm-muted chug, near-silence) — chroma still applies here.
            # Sharpened (see RATE_CHROMA_SHARPEN_POWER's docstring) after the
            # vibrato-tolerant smoothing, not instead of it.
            take_c = _sharpen_chroma(_smooth_chroma_for_vibrato(take_chroma[:, take_mask].mean(axis=1)))
            ref_c = _sharpen_chroma(_smooth_chroma_for_vibrato(ref_chroma[:, ref_mask].mean(axis=1)))
            take_norm, ref_norm = np.linalg.norm(take_c), np.linalg.norm(ref_c)
            pitch_score = (float(np.dot(take_c, ref_c)) / (take_norm * ref_norm)) if take_norm > 0 and ref_norm > 0 else 0.0
            pitch_score = max(0.0, min(1.0, pitch_score))

        # Interpolate both onset envelopes onto one shared, fine time grid
        # covering this beat + the lag search margin, rather than
        # correlating each source's own independently-quantized frame
        # grid directly. Without this, whenever offset_sec isn't an exact
        # multiple of the onset hop (~11.6ms at typical sample rates —
        # true for almost any real offset), the take's and reference's
        # frame grids sit a fraction of a hop apart from each other, which
        # cross-correlation reads as a spurious constant lag even for
        # genuinely simultaneous audio. Caught by this spike's own
        # self-take sanity check: an identical take scored ~0.855 timing
        # agreement instead of 1.0, a systematic ~11ms "lag" on zero-lag
        # audio, before this fix.
        common_hop_sec = onset_hop_sec / 2  # oversample a bit for interpolation accuracy
        grid = np.arange(start - lag_window_sec, end + lag_window_sec, common_hop_sec)
        timing_score = 0.0
        if len(grid) > 1:
            take_seg = np.interp(grid, take_onset_t, take_onset, left=0.0, right=0.0)
            ref_seg = np.interp(grid, ref_onset_t, ref_onset, left=0.0, right=0.0)
            if np.any(take_seg) and np.any(ref_seg):
                corr = np.correlate(take_seg - take_seg.mean(), ref_seg - ref_seg.mean(), mode="full")
                # BUG (found on a real Gary Moore solo test): mode="full"
                # correlates over the ENTIRE grid, so its lag range is as
                # wide as the whole beat interval plus margin (often
                # several hundred ms for a slow song), not the intended
                # ±RATE_ONSET_LAG_WINDOW_MS. Sustained/legato lead playing
                # has closely-spaced micro-transients (vibrato ripples,
                # slides, pick noise on a bend) that can correlate more
                # strongly at a large, spurious lag than the true
                # near-zero one — confirmed on real takes: raw signed
                # lags ranged -843ms to +789ms despite a correct offset,
                # essentially uncorrelated with actual timing quality, so
                # good and bad takes came back statistically
                # indistinguishable (~51% vs ~49%) instead of the ~80%
                # vs ~5% a guitarist would call it. Restricting the
                # argmax search to the intended window BEFORE picking a
                # winner (not just clamping the score after the fact)
                # means "best lag" is actually the best lag within the
                # window the score is supposed to represent, not whatever
                # happened to win a much wider, unintended search.
                center = len(ref_seg) - 1
                lag_limit_samples = max(1, int(round(lag_window_sec / common_hop_sec)))
                lo = max(0, center - lag_limit_samples)
                hi = min(len(corr), center + lag_limit_samples + 1)
                windowed_corr = corr[lo:hi]
                best_lag_idx = int(np.argmax(windowed_corr)) + lo - center
                best_lag_ms = abs(best_lag_idx * common_hop_sec * 1000)
                # Squared falloff, not linear: felt too harsh in practice —
                # a linear penalty means a lag at, say, half the window
                # already costs half the score, which punishes ordinary
                # human timing variation (not just genuine sloppiness) more
                # than it should. Squaring keeps small, real-world lags
                # (a few tens of ms either side of the reference) close to
                # full credit while still reaching 0 at the same window
                # edge as before — the window widened too (150ms, was
                # 80ms), but the curve shape is most of what "harsh" was.
                lag_fraction = min(1.0, best_lag_ms / RATE_ONSET_LAG_WINDOW_MS)
                timing_score = max(0.0, 1.0 - lag_fraction ** 2)

        ref_start_sample, ref_end_sample = int(start * sr), min(int(end * sr), len(ref_y))
        ref_segment = ref_y[ref_start_sample:ref_end_sample]
        confidence = float(np.sqrt(np.mean(ref_segment ** 2))) if len(ref_segment) else 0.0

        agreement = RATE_PITCH_WEIGHT * pitch_score + RATE_TIMING_WEIGHT * timing_score
        beat_scores.append({
            "time": round(float(start), 3), "score": round(agreement, 3),
            "pitch": round(pitch_score, 3), "timing": round(timing_score, 3),
            "confidence": round(confidence, 4),
        })

    confident = [b for b in beat_scores if b["score"] is not None and b["confidence"] >= RATE_CONFIDENCE_FLOOR]
    if confident:
        weights = np.array([b["confidence"] for b in confident])
        scores = np.array([b["score"] for b in confident])
        overall_raw = float(np.average(scores, weights=weights))
        span = RATE_CALIBRATION_CEILING - RATE_CALIBRATION_FLOOR
        overall_pct = max(0.0, min(100.0, (overall_raw - RATE_CALIBRATION_FLOOR) / span * 100)) if span > 0 else None
        # Diagnostic breakdown, same weighting as overall_raw itself — lets
        # a surprising overall score (e.g. "this is clearly a bad take, why
        # is it scoring ~50?") be traced to pitch vs. timing specifically,
        # rather than guessing which side of the 60/40 blend is the culprit.
        overall_pitch = float(np.average([b["pitch"] for b in confident], weights=weights))
        overall_timing = float(np.average([b["timing"] for b in confident], weights=weights))
    else:
        overall_raw = overall_pct = overall_pitch = overall_timing = None

    return {
        "beats": beat_scores,
        "overall_raw": round(overall_raw, 3) if overall_raw is not None else None,
        "overall_pct": round(overall_pct, 1) if overall_pct is not None else None,
        "overall_pitch": round(overall_pitch, 3) if overall_pitch is not None else None,
        "overall_timing": round(overall_timing, 3) if overall_timing is not None else None,
    }


def cmd_separate(args: argparse.Namespace) -> None:
    input_path = Path(args.input).resolve()
    if not input_path.exists():
        sys.exit(f"Error: input file not found: {input_path}")

    out_dir = track_stem_dir(input_path, args.model)
    if has_cached_stems(out_dir) and not args.force:
        print(f"Stems already exist at {out_dir} (use --force to redo).")
        warn_if_stale(out_dir, input_path)
        export_stem_files(list(out_dir.glob("*.wav")), input_path.stem, args.model)
        print_analysis(ensure_analysis(out_dir))
        return

    if args.model in AUDIO_SEPARATOR_MODELS:
        run_audio_separator_backend(input_path, args.model, out_dir)
    else:
        run_demucs_backend(input_path, args.model, out_dir)

    write_fingerprint(out_dir, input_path)
    export_stem_files(list(out_dir.glob("*.wav")), input_path.stem, args.model)
    print(f"\nDone. Stems written to: {out_dir}")
    print(f"Stems also copied to: {track_output_dir(input_path.stem)}")
    print_analysis(ensure_analysis(out_dir))


def print_analysis(analysis: dict) -> None:
    if "bpm" in analysis:
        print(f"Detected tempo: {analysis['bpm']:.1f} BPM")
    if "pitch_offset_cents" in analysis:
        offset = analysis["pitch_offset_cents"]
        if abs(offset) >= PITCH_OFFSET_NOTE_THRESHOLD_CENTS:
            print(f"This song appears to be {offset:+.1f} cents from A=440 — "
                  f"consider applying it via Tune.")
        else:
            print(f"Reference pitch: {offset:+.1f} cents from A=440 (close enough to ignore).")
    if "key" in analysis:
        key = analysis["key"]
        print(f"Detected key: {key['key']} {key['mode']} (confidence {key['confidence']:.2f} — "
              f"a heuristic starting point, not guaranteed; check by ear).")
    if "beats" in analysis:
        print(f"Beat grid: {len(analysis['beats'])} beats detected — powers the click stem in the browser UI.")


def cmd_list(args: argparse.Namespace) -> None:
    input_path = Path(args.input).resolve()
    out_dir = track_stem_dir(input_path, args.model)
    if not has_cached_stems(out_dir):
        sys.exit(
            f"No stems found for {input_path.name} with model '{args.model}'. "
            f"Run 'separate' first."
        )
    warn_if_stale(out_dir, input_path)

    print(f"Stems for {input_path.name}:")
    for stem_file in sorted(out_dir.glob("*.wav")):
        info = sf.info(str(stem_file))
        mins, secs = divmod(int(info.duration), 60)
        print(f"  {stem_file.stem:10s}  {mins}:{secs:02d}  {info.samplerate} Hz")
    print_analysis(ensure_analysis(out_dir))


def parse_gains(mute_arg: str, gain_arg: str, valid_stems: tuple) -> dict:
    """Build a per-stem linear gain map. Defaults to 1.0 for every stem,
    --mute forces a stem to 0.0, and --gain overrides with an explicit
    linear multiplier (applied after --mute, so an explicit --gain value
    wins if a stem is listed in both)."""
    gains = {stem: 1.0 for stem in valid_stems}

    muted = set(s.strip().lower() for s in mute_arg.split(",") if s.strip())
    unknown = muted - set(valid_stems)
    if unknown:
        sys.exit(f"Unknown stem name(s) in --mute: {', '.join(unknown)}. "
                  f"Available stems: {', '.join(valid_stems)}")
    for stem in muted:
        gains[stem] = 0.0

    if gain_arg:
        for entry in gain_arg.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if "=" not in entry:
                sys.exit(f"Invalid --gain entry '{entry}'. Use stem=value, e.g. drums=0.5")
            stem, _, value = entry.partition("=")
            stem = stem.strip().lower()
            if stem not in valid_stems:
                sys.exit(f"Unknown stem name in --gain: '{stem}'. "
                          f"Available stems: {', '.join(valid_stems)}")
            try:
                gains[stem] = float(value)
            except ValueError:
                sys.exit(f"Invalid gain value for '{stem}': '{value}' is not a number")

    return gains


def parse_timestamp(value: str) -> float:
    """Parse M:SS, H:MM:SS, or raw seconds into a float number of seconds."""
    value = value.strip()
    if ":" in value:
        parts = value.split(":")
        try:
            parts = [float(p) for p in parts]
        except ValueError:
            sys.exit(f"Invalid timestamp '{value}': expected M:SS, H:MM:SS, or seconds")
        if len(parts) == 2:
            minutes, seconds = parts
            return minutes * 60 + seconds
        if len(parts) == 3:
            hours, minutes, seconds = parts
            return hours * 3600 + minutes * 60 + seconds
        sys.exit(f"Invalid timestamp '{value}': expected M:SS, H:MM:SS, or seconds")
    try:
        return float(value)
    except ValueError:
        sys.exit(f"Invalid timestamp '{value}': expected M:SS, H:MM:SS, or seconds")


def format_timestamp(seconds: float) -> str:
    minutes, secs = divmod(max(seconds, 0.0), 60)
    return f"{int(minutes)}:{secs:04.1f}"


def parse_mute_ranges(arg: str, valid_stems: tuple) -> dict:
    """Parse --mute-range into {stem: [(start_sec, end_sec), ...]}. A stem
    can appear multiple times to mute several ranges (e.g. two solos)."""
    ranges = {stem: [] for stem in valid_stems}
    if not arg:
        return ranges

    for entry in arg.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            sys.exit(f"Invalid --mute-range entry '{entry}'. Use stem=start-end, "
                      f"e.g. guitar=1:15-1:45")
        stem, _, span = entry.partition("=")
        stem = stem.strip().lower()
        if stem not in valid_stems:
            sys.exit(f"Unknown stem name in --mute-range: '{stem}'. "
                      f"Available stems: {', '.join(valid_stems)}")
        if "-" not in span:
            sys.exit(f"Invalid --mute-range span '{span}' for '{stem}'. "
                      f"Use start-end, e.g. 1:15-1:45")
        start_str, end_str = span.split("-", 1)
        start_sec = parse_timestamp(start_str)
        end_sec = parse_timestamp(end_str)
        if end_sec <= start_sec:
            sys.exit(f"Invalid --mute-range for '{stem}': end ({end_str}) must be "
                      f"after start ({start_str})")
        ranges[stem].append((start_sec, end_sec))

    return ranges


def build_mute_envelope(num_samples: int, samplerate: int, ranges: list) -> np.ndarray:
    """Build a per-sample gain envelope (1.0 = audible, 0.0 = muted) with a
    short fade at each mute boundary so cuts don't click."""
    envelope = np.ones(num_samples, dtype=np.float32)
    fade_len = max(1, int(samplerate * MUTE_RANGE_FADE_SECONDS))

    for start_sec, end_sec in ranges:
        start = max(0, min(int(start_sec * samplerate), num_samples))
        end = max(0, min(int(end_sec * samplerate), num_samples))
        if end <= start:
            continue

        fade_out_start = max(0, start - fade_len)
        if start > fade_out_start:
            ramp = np.linspace(1.0, 0.0, start - fade_out_start, dtype=np.float32)
            envelope[fade_out_start:start] = np.minimum(envelope[fade_out_start:start], ramp)

        envelope[start:end] = 0.0

        fade_in_end = min(num_samples, end + fade_len)
        if fade_in_end > end:
            ramp = np.linspace(0.0, 1.0, fade_in_end - end, dtype=np.float32)
            envelope[end:fade_in_end] = np.minimum(envelope[end:fade_in_end], ramp)

    return envelope


def midside_pan_split(left: np.ndarray, right: np.ndarray) -> tuple:
    """Blunt whole-track split: everything identical in both channels goes
    to 'center', everything different goes to 'sides', with one fixed
    50/50 weighting applied across the entire signal. Works when a track
    is cleanly mixed with one part dead-center and the other hard-panned,
    but can't adapt if panning is partial or inconsistent across the
    frequency range."""
    mid = (left + right) / 2
    side = (left - right) / 2
    return mid, side


def spectral_pan_split(left: np.ndarray, right: np.ndarray, samplerate: int) -> tuple:
    """Frequency-adaptive version of the same idea: for each time/frequency
    bin, estimate how centered vs. panned that bin is (from the relative
    magnitude of L and R), and weight the mid/side split per-bin instead of
    applying one fixed 50/50 split to the whole track. This can separate
    partially- or inconsistently-panned mixes better than the blunt
    time-domain version, since a bin that's mostly centered contributes
    almost entirely to 'center' and vice versa."""
    nperseg = min(SPECTRAL_SPLIT_NPERSEG, len(left))
    if nperseg < 8:
        return midside_pan_split(left, right)

    stft_kwargs = dict(fs=samplerate, nperseg=nperseg, noverlap=nperseg * 3 // 4)
    _, _, left_f = scipy.signal.stft(left, **stft_kwargs)
    _, _, right_f = scipy.signal.stft(right, **stft_kwargs)

    mag_l, mag_r = np.abs(left_f), np.abs(right_f)
    total = mag_l + mag_r + 1e-9
    balance = mag_l / total  # 0.5 = centered, 0 or 1 = hard-panned to one side
    centeredness = 1.0 - 2.0 * np.abs(balance - 0.5)  # 1 = centered, 0 = panned

    mid_f = (left_f + right_f) / 2
    side_f = (left_f - right_f) / 2

    istft_kwargs = dict(fs=samplerate, nperseg=nperseg, noverlap=nperseg * 3 // 4)
    _, center = scipy.signal.istft(centeredness * mid_f, **istft_kwargs)
    _, sides = scipy.signal.istft((1.0 - centeredness) * side_f, **istft_kwargs)

    return _match_length(center, len(left)), _match_length(sides, len(left))


def _match_length(signal: np.ndarray, target_len: int) -> np.ndarray:
    """ISTFT framing can return a slightly different length than the
    original signal; pad or trim so all stems still line up sample-for-sample."""
    if len(signal) < target_len:
        return np.pad(signal, (0, target_len - len(signal)))
    return signal[:target_len]


def normalize_split_outputs(center_mono: np.ndarray, sides_mono: np.ndarray,
                             left: np.ndarray, right: np.ndarray) -> tuple:
    """Real user report: the 'sides' (rhythm) proxy from a lead/rhythm split
    came out too quiet to use even at the mixer's already-elevated 300% gain
    cap for split stems, on a real song ('Blackbird,' Alter Bridge). Root
    cause: 'sides' is literally half the L-R difference signal — for a
    source that's only lightly/partially panned rather than hard stereo-
    spread, that difference is naturally much smaller in amplitude than
    'center' (half the L+R sum), with nothing here evening them out before
    now. Peak-normalizing both outputs to the ORIGINAL stem's own peak (same
    'peak-normalized on load' idiom Cab IR already uses, so a quiet source
    file doesn't read as globally quieter) means neither proxy needs an
    extreme gain boost regardless of how hard the source happened to be
    panned — and since both are scaled against the SAME target peak, the
    real loudness balance between the two parts is preserved, not flattened
    to equal volume."""
    target_peak = float(max(np.max(np.abs(left)), np.max(np.abs(right)), 1e-6))
    return _peak_normalize_mono(center_mono, target_peak), _peak_normalize_mono(sides_mono, target_peak)


def _peak_normalize_mono(mono: np.ndarray, target_peak: float) -> np.ndarray:
    peak = float(np.max(np.abs(mono))) if len(mono) else 0.0
    if peak < 1e-6:
        return mono  # near-silent proxy (e.g. a fully-centered source's "sides") — nothing to scale
    return (mono * (target_peak / peak)).astype(np.float32)


def _peak_normalize_stereo_pair(left: np.ndarray, right: np.ndarray, target_peak: float) -> tuple:
    """Like _peak_normalize_mono, but scales L and R by the SAME factor so
    their relative balance (a genuine stereo image, not a synthesized L/-R
    pair) is preserved rather than each channel being normalized to its own
    independent peak."""
    peak = float(max(np.max(np.abs(left)) if len(left) else 0.0,
                      np.max(np.abs(right)) if len(right) else 0.0, 1e-6))
    if peak < 1e-6:
        return left, right
    scale = target_peak / peak
    return (left * scale).astype(np.float32), (right * scale).astype(np.float32)


def _onset_regularity_curve(mono: np.ndarray, samplerate: int, beat_times: list,
                             frame_times: np.ndarray) -> np.ndarray:
    """How tightly note onsets in `mono` cluster around the beat grid,
    resampled onto `frame_times` (hybrid_pan_split's STFT time axis). 1.0 =
    an onset lands right on a beat (strummed/chordal rhythm playing usually
    looks like this over a whole passage); 0.0 = no onset nearby, or one
    that lands well off the grid (sustained notes, bends, freer lead
    lines). Purely a confidence signal for hybrid_pan_split to lean on —
    not a lead/rhythm classifier by itself."""
    import librosa
    if not beat_times or len(mono) == 0:
        return np.zeros(len(frame_times), dtype=np.float32)

    onset_times = librosa.onset.onset_detect(y=mono, sr=samplerate, units="time")
    if len(onset_times) == 0:
        return np.zeros(len(frame_times), dtype=np.float32)

    beats = np.asarray(beat_times, dtype=np.float64)
    # Tolerance for "on the grid" is half the median beat spacing — roughly
    # how far ahead of/behind the click a strum still reads as locked-in.
    spacing = float(np.median(np.diff(beats))) if len(beats) > 1 else 0.5
    tolerance = max(spacing / 2, 1e-3)

    nearest_beat_dist = np.array([np.min(np.abs(beats - t)) for t in onset_times])
    onset_grid_score = np.clip(1.0 - nearest_beat_dist / tolerance, 0.0, 1.0)

    # Spread each onset's score across a tolerance-wide window around it and
    # average onto the STFT frame grid, turning the sparse onset list into a
    # continuous per-frame curve.
    curve = np.zeros(len(frame_times), dtype=np.float32)
    counts = np.zeros(len(frame_times), dtype=np.float32)
    for onset_t, score in zip(onset_times, onset_grid_score):
        mask = np.abs(frame_times - onset_t) <= tolerance
        curve[mask] += score
        counts[mask] += 1
    return np.where(counts > 0, curve / np.maximum(counts, 1), 0.0).astype(np.float32)


def hybrid_pan_split(left: np.ndarray, right: np.ndarray, samplerate: int,
                      beat_times: list) -> tuple:
    """Option D (research/guitar-separation-upgrade-spec.md,
    research/post-v3-backlog-audit.md): spectral_pan_split sharpened using
    onset-to-beat-grid alignment. Still no ML and no lead/rhythm
    classification — the beat grid is BT-02's existing tempo/beat output,
    reused rather than trained on. During passages where note onsets land
    tightly on the beat (typically strummed/chordal rhythm playing), the
    per-bin center/sides weighting gets pushed further toward whichever
    side the panning read already favors, on the theory that rhythm
    playing tends to sit at a more decisively fixed stereo position than
    lead lines wandering under bends/vibrato. Falls back to plain
    spectral_pan_split when there's no beat grid to work with (e.g. no
    drums stem, or beat tracking failed) — same fallback spectral_pan_split
    itself uses for a too-short signal."""
    nperseg = min(SPECTRAL_SPLIT_NPERSEG, len(left))
    if nperseg < 8 or not beat_times:
        return spectral_pan_split(left, right, samplerate)

    stft_kwargs = dict(fs=samplerate, nperseg=nperseg, noverlap=nperseg * 3 // 4)
    _, frame_times, left_f = scipy.signal.stft(left, **stft_kwargs)
    _, _, right_f = scipy.signal.stft(right, **stft_kwargs)

    mag_l, mag_r = np.abs(left_f), np.abs(right_f)
    total = mag_l + mag_r + 1e-9
    balance = mag_l / total
    centeredness = 1.0 - 2.0 * np.abs(balance - 0.5)

    mono = (left + right) / 2
    regularity = _onset_regularity_curve(mono, samplerate, beat_times, frame_times)
    sharpen = HYBRID_SHARPEN_STRENGTH * regularity[np.newaxis, :]
    centeredness = np.clip(centeredness + sharpen * (centeredness - 0.5), 0.0, 1.0)

    mid_f = (left_f + right_f) / 2
    side_f = (left_f - right_f) / 2

    istft_kwargs = dict(fs=samplerate, nperseg=nperseg, noverlap=nperseg * 3 // 4)
    _, center = scipy.signal.istft(centeredness * mid_f, **istft_kwargs)
    _, sides = scipy.signal.istft((1.0 - centeredness) * side_f, **istft_kwargs)

    return _match_length(center, len(left)), _match_length(sides, len(left))


def coherent_subtract(target: np.ndarray, ref: np.ndarray, samplerate: int,
                       window: int = COHERENT_SUB_WINDOW,
                       gain_cap: float = COHERENT_SUB_GAIN_CAP) -> np.ndarray:
    """Local, PHASE-AWARE cancellation of `ref` out of `target`.

    A magnitude-only mask (tried first, rejected by ear) works purely on
    |target| vs. |ref| — "how loud is the reference here" — and throws the
    phase away. That conflates "the reference has energy at this bin" with
    "the reference's content at this bin explains what's in target," which
    are different things: if the reference carries any low-level broadband
    content across the spectrum, a magnitude mask has to treat it as real
    leakage everywhere, which is what produced runs of near-silence at high
    suppression strength on real material.

    This instead estimates a COMPLEX gain g(f,t) = <target, ref> / <ref, ref>,
    averaged over a short SLIDING window (a single frame is too unstable and
    degenerate; the whole track can't track drift — both tried and dropped).
    Where target's content at a bin is not actually phase-correlated with the
    reference there, the correlation-based numerator stays small even if the
    reference's raw magnitude is not, so content only gets attenuated where
    it's ACTUALLY explained by the reference, not wherever the reference
    happens to have any energy at all."""
    nperseg = min(COHERENT_SUB_NPERSEG, len(target))
    if nperseg < 8:
        return target.copy()

    stft_kwargs = dict(fs=samplerate, nperseg=nperseg, noverlap=nperseg * 3 // 4)
    _, _, target_f = scipy.signal.stft(target, **stft_kwargs)
    _, _, ref_f = scipy.signal.stft(ref, **stft_kwargs)

    num = target_f * np.conj(ref_f)
    den = (ref_f * np.conj(ref_f)).real
    # Smooth numerator/denominator SEPARATELY over a short time window before
    # dividing (not the raw single-frame ratio) — a moving average, which is
    # what makes this "local" rather than either single-frame (unstable) or
    # whole-track (can't track drift).
    kernel = np.ones(window) / window
    num_smooth = scipy.signal.convolve2d(num, kernel[np.newaxis, :], mode="same", boundary="symm")
    den_smooth = scipy.signal.convolve2d(den, kernel[np.newaxis, :], mode="same", boundary="symm")
    # Regularize relative to this signal's own average power, not a fixed
    # tiny constant — keeps the gain from blowing up wherever the reference
    # is momentarily near-silent (a second plausible source of the
    # near-silence failure mode above).
    eps = 1e-6 * np.mean(den_smooth)
    gain = num_smooth / (den_smooth + eps)
    # Cap |gain| rather than clipping a magnitude mask to [0, 1] — this is a
    # genuine subtraction, not a gate, so an over-confident gain needs a
    # ceiling instead of a floor.
    gain_mag = np.abs(gain)
    gain = np.where(gain_mag > gain_cap, gain * (gain_cap / (gain_mag + 1e-12)), gain)

    residual_f = target_f - gain * ref_f
    _, residual = scipy.signal.istft(residual_f, **stft_kwargs)
    return _match_length(residual.astype(np.float32), len(target))


def coherent_pan_split(left: np.ndarray, right: np.ndarray, samplerate: int) -> tuple:
    """Real user report: on a track where the lead solo is genuinely mixed
    dead-center, spectral_pan_split's 'center' proxy is close to a clean
    lead-only separation — but its 'sides' proxy still carries strong lead
    bleed, because 'sides' is a panning-position guess, not a lead-content
    guess. Given a clean center/lead estimate, this cancels it directly out
    of the ORIGINAL left/right channels (not the already-lossy 'sides'
    proxy) with coherent_subtract's local phase-coherent gain. A plain
    magnitude spectral-subtraction version of this was tried and rejected on
    real material — it was either still audibly full of lead bleed, or
    (pushed more aggressively) collapsed into near-silent 'squeaks', because
    magnitude alone can't tell "the reference has energy here" apart from
    "the reference's content here is what's actually in this channel."
    Returns real stereo channels for 'sides' (not a synthesized L/-R pair),
    since each channel is cancelled against the reference independently."""
    center_mono, _ = spectral_pan_split(left, right, samplerate)
    sides_left = coherent_subtract(left, center_mono, samplerate)
    sides_right = coherent_subtract(right, center_mono, samplerate)
    return center_mono, sides_left, sides_right


def cmd_split_guitar(args: argparse.Namespace) -> None:
    """Experimental: split a stereo guitar stem by panning position rather
    than timbre. This is NOT a real lead/rhythm separation model — no such
    model exists off the shelf. It's a stereo mid/side heuristic: content
    that's identical in both channels (the 'center' proxy) vs. content that
    differs between channels (the 'sides' proxy). It only works to the
    extent the source was actually mixed with lead centered and rhythm
    hard-panned (or vice versa) — some mixes won't split usefully at all,
    which the printed correlation figure is meant to help you judge."""
    input_path = Path(args.input).resolve()
    out_dir = track_stem_dir(input_path, args.model)
    if not has_cached_stems(out_dir):
        sys.exit(
            f"No stems found for {input_path.name} with model '{args.model}'. "
            f"Run 'separate' first."
        )
    warn_if_stale(out_dir, input_path)

    stem_path = out_dir / f"{args.stem}.wav"
    if not stem_path.exists():
        sys.exit(f"No '{args.stem}' stem found in {out_dir}. This split needs a "
                  f"guitar stem — try 'separate --model htdemucs_6s' first.")

    audio, sr = sf.read(str(stem_path), dtype="float32")
    if audio.ndim < 2 or audio.shape[1] < 2:
        sys.exit(f"'{args.stem}' stem is mono — a panning-based split needs stereo "
                  f"audio to have anything to work with.")

    left, right = audio[:, 0], audio[:, 1]
    if np.std(left) > 0 and np.std(right) > 0:
        correlation = float(np.corrcoef(left, right)[0, 1])
    else:
        correlation = 1.0

    if args.method == "coherent":
        center_mono, sides_left, sides_right = coherent_pan_split(left, right, sr)
        target_peak = float(max(np.max(np.abs(left)), np.max(np.abs(right)), 1e-6))
        center_mono = _peak_normalize_mono(center_mono, target_peak)
        sides_left, sides_right = _peak_normalize_stereo_pair(sides_left, sides_right, target_peak)
        center = np.stack([center_mono, center_mono], axis=1)
        sides = np.stack([sides_left, sides_right], axis=1)
    else:
        if args.method == "spectral":
            center_mono, sides_mono = spectral_pan_split(left, right, sr)
        elif args.method == "hybrid":
            beats = ensure_analysis(out_dir).get("beats", [])
            center_mono, sides_mono = hybrid_pan_split(left, right, sr, beats)
        else:
            center_mono, sides_mono = midside_pan_split(left, right)
        center_mono, sides_mono = normalize_split_outputs(center_mono, sides_mono, left, right)
        center = np.stack([center_mono, center_mono], axis=1)
        sides = np.stack([sides_mono, -sides_mono], axis=1)

    center_path = out_dir / f"{args.stem}_center.wav"
    sides_path = out_dir / f"{args.stem}_sides.wav"
    sf.write(str(center_path), center, sr)
    sf.write(str(sides_path), sides, sr)

    print(f"Split method: {args.method}")
    print(f"Inter-channel correlation of '{args.stem}': {correlation:.2f} "
          f"(1.0 = fully mono/centered, 0.0 = fully independent stereo channels). "
          f"In practice this hasn't reliably predicted split quality — treat it as "
          f"informational, and judge by listening.")
    export_stem_files([center_path, sides_path], input_path.stem, args.model)

    print(f"Wrote {center_path.name} — proxy for whatever's mixed dead-center "
          f"(often lead, if the mix puts solos in the middle)")
    print(f"Wrote {sides_path.name} — proxy for whatever's hard-panned/stereo-spread "
          f"(often rhythm, if it's double-tracked left/right)")
    print(f"Both copied to: {track_output_dir(input_path.stem)}")
    print(f"\nBoth are now usable as stems in 'mix', e.g.:\n"
          f"  --mute {args.stem},{args.stem}_center   (keep the 'sides' proxy, drop the rest)\n"
          f"  --mute {args.stem},{args.stem}_sides    (keep the 'center' proxy, drop the rest)")


def cmd_mix(args: argparse.Namespace) -> None:
    input_path = Path(args.input).resolve()
    out_dir = track_stem_dir(input_path, args.model)
    if not has_cached_stems(out_dir):
        sys.exit(
            f"No stems found for {input_path.name} with model '{args.model}'. "
            f"Run 'separate' first."
        )
    warn_if_stale(out_dir, input_path)

    valid_stems = existing_stems(out_dir)
    gains = parse_gains(args.mute, args.gain, valid_stems)
    mute_ranges = parse_mute_ranges(args.mute_range, valid_stems)
    active_stems = [s for s in valid_stems if gains[s] != 0.0]
    if not active_stems:
        sys.exit("All stems muted/zeroed — nothing to mix.")

    summary = ", ".join(f"{s}({gains[s]:.2f})" for s in active_stems)
    silent = [s for s in valid_stems if gains[s] == 0.0]
    print(f"Mixing stems: {summary} (muted: {', '.join(silent) or 'none'})")

    for stem, spans in mute_ranges.items():
        if not spans:
            continue
        span_str = ", ".join(f"{format_timestamp(s)}-{format_timestamp(e)}" for s, e in spans)
        if stem in silent:
            print(f"  Note: '{stem}' is already muted entirely — --mute-range for it has no effect.")
        else:
            print(f"  Time-muting {stem} during: {span_str}")

    mix = None
    samplerate = None
    for stem in active_stems:
        stem_path = out_dir / f"{stem}.wav"
        if not stem_path.exists():
            sys.exit(f"Missing stem file: {stem_path}")
        audio, sr = sf.read(str(stem_path), dtype="float32")
        if samplerate is None:
            samplerate = sr
        elif sr != samplerate:
            sys.exit(f"Sample rate mismatch in {stem_path.name}: {sr} vs {samplerate}")

        audio = audio * gains[stem]
        if mute_ranges.get(stem):
            envelope = build_mute_envelope(len(audio), sr, mute_ranges[stem])
            audio = audio * envelope[:, np.newaxis]
        if mix is None:
            mix = audio
        else:
            # Pad shorter arrays with silence so lengths always match.
            if len(audio) < len(mix):
                audio = np.pad(audio, ((0, len(mix) - len(audio)), (0, 0)))
            elif len(mix) < len(audio):
                mix = np.pad(mix, ((0, len(audio) - len(mix)), (0, 0)))
            mix += audio

    mix, norm_info = normalize_loudness(mix, samplerate, args.target_lufs,
                                         normalize=args.normalize,
                                         max_boost_db=args.max_boost_db)
    if not args.normalize:
        pass
    elif norm_info["measured_lufs"] is None:
        print("Mix is effectively silent — skipping loudness normalization.")
    else:
        print(f"Measured loudness {norm_info['measured_lufs']:.1f} LUFS — applying "
              f"{norm_info['applied_gain_db']:+.1f} dB to reach target {args.target_lufs:.1f} LUFS.")
        if norm_info["boost_capped"]:
            print(f"  (boost capped at +{args.max_boost_db:.1f} dB — target loudness not fully reached)")
    if norm_info["peak_clamped"]:
        print("Peak level exceeded 0 dBFS — normalizing to avoid clipping.")

    out_path = resolve_output_path(args.output, input_path.stem)
    write_audio(mix, samplerate, out_path)
    print(f"Backing track written to: {out_path}")


def _render_rate_heatmap(beat_scores: list, out_path: Path, take_name: str, song_name: str,
                          overall_pct: float = None) -> None:
    import matplotlib
    matplotlib.use("Agg")  # headless — no display server needed, this just writes a PNG
    import matplotlib.pyplot as plt

    times = [b["time"] for b in beat_scores]
    scores = [b["score"] if b["score"] is not None else np.nan for b in beat_scores]
    scores_arr = np.array(scores).reshape(1, -1)

    cmap = plt.get_cmap("RdYlGn").copy()
    cmap.set_bad(color="#888888")  # unscored beats (no reference/take signal) — visually distinct, not just missing

    span = (times[-1] - times[-2]) if len(times) > 1 else 1.0
    fig, ax = plt.subplots(figsize=(max(6, len(beat_scores) * 0.15), 2.2))
    im = ax.imshow(scores_arr, aspect="auto", cmap=cmap, vmin=0, vmax=1,
                    extent=[times[0], times[-1] + span, 0, 1])
    ax.set_yticks([])
    ax.set_xlabel("Song time (s)")
    ax.set_title(f"Rate My Take spike — {take_name} vs. {song_name}\n"
                 f"green = agreement, red = drift, gray = no confident read")

    # Overall closeness front and center — the actual go/no-go number
    # (rate-my-take-spec.md §6), not just buried in the console output the
    # heatmap is meant to be judged alongside.
    score_label = f"{overall_pct}%" if overall_pct is not None else "--"
    ax.text(0.99, 0.97, f"Overall: {score_label}", transform=ax.transAxes,
            ha="right", va="top", fontsize=15, fontweight="bold", color="#1a1a1a",
            bbox=dict(boxstyle="round,pad=0.35", facecolor="white", edgecolor="#333333", alpha=0.9))

    fig.colorbar(im, ax=ax, orientation="horizontal", pad=0.35, label="per-beat agreement (raw, uncalibrated)")
    fig.tight_layout()
    fig.savefig(str(out_path), dpi=150)
    plt.close(fig)


RATE_OFFSET_SEARCH_CANDIDATES = 5  # top onset-correlation peaks to disambiguate with chroma
RATE_OFFSET_SEARCH_MIN_PEAK_GAP_SEC = 0.35  # candidate peaks closer than this are treated as one


def refine_offset(take_path: Path, reference_path: Path, rough_offset: float,
                   search_radius: float = 3.0) -> dict:
    """Cross-correlates onset-strength envelopes to snap a rough, by-ear
    --offset guess (scrubbing a transport, or trial-and-error re-running
    'rate' at a few candidate values and eyeballing the heatmap — exactly
    the manual process this replaces) to the actual best-aligned value,
    within +/-search_radius seconds of the guess. Same idea as score_take's
    per-beat onset-envelope cross-correlation (used there for the timing
    sub-score), just over a much wider window: that one asks 'how tight is
    this one beat,' this one asks 'where does the take actually start.'

    Onset timing alone is genuinely ambiguous on rhythmically repetitive
    material — a steady rock rhythm or a riff that repeats every bar can
    correlate just as strongly a full cycle early/late as at the true
    offset, since the onset envelope alone can't tell two similarly-timed
    bars apart. Caught by a synthetic test with a semi-regular ~0.6s pulse
    train: onset-only correlation locked onto a peak 7 cycles (~4.3s) off,
    with a deceptively high correlation score. Fixed by taking the top
    RATE_OFFSET_SEARCH_CANDIDATES onset-correlation peaks and re-ranking
    them by chroma similarity (actual pitch content, which two different
    bars of a riff usually don't share identically even when their rhythm
    does) — the same pitch-vs-timing blend score_take itself uses per
    beat, just applied once here to pick the right global alignment first.

    Returns the refined offset plus a normalized quality score (0-1,
    blending onset-correlation and chroma-similarity) so a bad rough guess
    or unrelated audio reads as low-confidence instead of a silently wrong
    answer — cmd_rate uses this to warn rather than trust a poor match."""
    import librosa

    take_y, sr = librosa.load(str(take_path), sr=None, mono=True)
    take_duration = len(take_y) / sr

    window_start = max(0.0, rough_offset - search_radius)
    window_duration = take_duration + 2 * search_radius
    ref_y, _ = librosa.load(str(reference_path), sr=sr, mono=True,
                             offset=window_start, duration=window_duration)

    take_onset = librosa.onset.onset_strength(y=take_y, sr=sr)
    ref_onset = librosa.onset.onset_strength(y=ref_y, sr=sr)
    hop_sec = librosa.frames_to_time(1, sr=sr)

    # Both onto one fine shared time grid — same reasoning as score_take's
    # per-beat lag search: two independent librosa.load calls' frame grids
    # don't line up sample-for-sample, which cross-correlating them
    # directly would misread as a spurious lag.
    fine_hop = hop_sec / 2
    take_t = librosa.frames_to_time(np.arange(len(take_onset)), sr=sr)
    ref_t = librosa.frames_to_time(np.arange(len(ref_onset)), sr=sr)
    fine_take_t = np.arange(0, take_duration, fine_hop)
    fine_ref_t = np.arange(0, window_duration, fine_hop)
    take_fine = np.interp(fine_take_t, take_t, take_onset, left=0.0, right=0.0)
    ref_fine = np.interp(fine_ref_t, ref_t, ref_onset, left=0.0, right=0.0)

    clipped = len(ref_fine) < len(take_fine)  # reference window ran off the start/end of the song
    if clipped or not np.any(take_fine) or not np.any(ref_fine):
        return {"offset": rough_offset, "quality": 0.0, "clipped": clipped}

    take_centered = take_fine - take_fine.mean()
    ref_centered = ref_fine - ref_fine.mean()
    corr = np.correlate(ref_centered, take_centered, mode="valid")
    denom = np.linalg.norm(ref_centered) * np.linalg.norm(take_centered)
    corr_norm = corr / denom if denom > 0 else np.zeros_like(corr)

    # Top candidate peaks, at least RATE_OFFSET_SEARCH_MIN_PEAK_GAP_SEC
    # apart (greedy: take the best remaining peak, zero out its neighbors,
    # repeat) — a periodic signal's true peaks all show up within one or
    # two correlation-array samples of each other otherwise, which would
    # just re-pick the same cycle RATE_OFFSET_SEARCH_CANDIDATES times.
    gap_samples = max(1, int(RATE_OFFSET_SEARCH_MIN_PEAK_GAP_SEC / fine_hop))
    work = corr_norm.copy()
    candidates = []
    for _ in range(RATE_OFFSET_SEARCH_CANDIDATES):
        idx = int(np.argmax(work))
        if not np.isfinite(work[idx]) or work[idx] <= -np.inf:
            break
        candidates.append(idx)
        lo, hi = max(0, idx - gap_samples), min(len(work), idx + gap_samples + 1)
        work[lo:hi] = -np.inf

    # Frame-by-frame chroma similarity, not a single averaged vector over
    # the whole take: averaging first throws away note ORDER, which is
    # exactly what's needed to tell "this riff, this way round" apart from
    # a shifted/rotated repeat of the same pitch classes — caught by a
    # synthetic test where a cyclic melody's mean chroma vector looked
    # almost identical a few note-periods off, even though the actual note
    # sequence at that offset was wrong.
    take_chroma = librosa.feature.chroma_cqt(y=take_y, sr=sr)
    take_chroma_norms = np.linalg.norm(take_chroma, axis=0)

    best_idx, best_combined, best_onset, best_chroma_sim = candidates[0], -1.0, 0.0, 0.0
    for idx in candidates:
        candidate_offset = window_start + idx * fine_hop
        start_sample = int(round((candidate_offset - window_start) * sr))
        ref_slice = ref_y[start_sample:start_sample + len(take_y)]
        if len(ref_slice) < len(take_y):
            continue
        ref_chroma = librosa.feature.chroma_cqt(y=ref_slice, sr=sr)
        n_frames = min(take_chroma.shape[1], ref_chroma.shape[1])
        ref_chroma_norms = np.linalg.norm(ref_chroma[:, :n_frames], axis=0)
        dots = np.sum(take_chroma[:, :n_frames] * ref_chroma[:, :n_frames], axis=0)
        denom_frames = take_chroma_norms[:n_frames] * ref_chroma_norms
        frame_sims = np.divide(dots, denom_frames, out=np.zeros(n_frames), where=denom_frames > 0)
        chroma_sim = max(0.0, min(1.0, float(np.mean(frame_sims)))) if n_frames else 0.0
        onset_score = max(0.0, min(1.0, float(corr_norm[idx])))
        # Chroma weighted higher — it's what actually disambiguates two
        # similarly-timed repeats of a riff; onset correlation alone can't.
        combined = 0.35 * onset_score + 0.65 * chroma_sim
        if combined > best_combined:
            best_idx, best_combined, best_onset, best_chroma_sim = idx, combined, onset_score, chroma_sim

    refined_offset = window_start + best_idx * fine_hop
    return {
        "offset": round(refined_offset, 3),
        "quality": round(max(0.0, min(1.0, best_combined)), 3),
        "onset_quality": round(best_onset, 3),
        "chroma_quality": round(best_chroma_sim, 3),
        "clipped": False,
    }


def trim_beats_to_take_span(beats: list, offset: float, take_path: Path) -> list | None:
    """A take is usually a short section of a full song (a solo, a verse)
    — scoring/rendering against the WHOLE song's beat grid produces one
    gray (unscored) entry per beat outside the take's actual span,
    drowning the real result in noise on both the printed table and the
    heatmap. Trims to just the beats bounding the take's actual time
    range: the last beat at-or-before the take's start (so the first
    window still starts in the right place) through the first beat
    at-or-after its end (so the last window has a real closing edge, not
    a hard cut mid-window). Returns None if there aren't at least 2 beats
    left, so callers can trigger the fixed-window fallback the same way a
    missing beat grid already does.

    Shared by cmd_rate and the /api/rate/score HTTP endpoint (server.py)
    so both trim identically rather than keeping two copies in sync."""
    if not beats:
        return None
    import librosa

    # librosa.get_duration(path=...), not raw soundfile — a take can be a
    # video file (the Play Along video-take feature saves .mp4), which
    # libsndfile can't open at all; get_duration falls back to audioread
    # the same way librosa.load already does elsewhere in scoring, instead
    # of crashing on a format soundfile alone can't read.
    take_duration = librosa.get_duration(path=str(take_path))
    end_time = offset + take_duration
    idx_start = 0
    for i, b in enumerate(beats):
        if b <= offset:
            idx_start = i
        else:
            break
    idx_end = len(beats)
    for i, b in enumerate(beats):
        if b >= end_time:
            idx_end = i + 1
            break
    return beats[idx_start:idx_end] or None


def cmd_rate(args: argparse.Namespace) -> None:
    """Phase R1a (rate-my-take-spec.md §6): the go/no-go research spike.
    No UI — prints per-beat scores and renders a heatmap PNG. The only
    test that actually matters: record three real takes of a part you
    know (one tight, one deliberately sloppy, one tasteful variation) and
    check the scores rank tight > variation > sloppy, with the heatmap's
    red zones landing where your own ears say the sloppy take fell apart.
    This command cannot make that call for you — that judgment is the
    entire point of a spike, not a formality on top of it."""
    take_path = Path(args.take).resolve()
    if not take_path.exists():
        sys.exit(f"Take file not found: {take_path}")

    song_path = Path(args.song).resolve()
    out_dir = track_stem_dir(song_path, args.model)
    if not has_cached_stems(out_dir):
        sys.exit(f"No stems found for {song_path.name} with model '{args.model}'. Run 'separate' first.")
    reference_path = out_dir / f"{args.stem}.wav"
    if not reference_path.exists():
        sys.exit(f"No '{args.stem}' stem found in {out_dir}. This needs a guitar stem — "
                  f"try 'separate --model htdemucs_6s' or 'bs_roformer_sw' first.")

    analysis = ensure_analysis(out_dir)
    beats = analysis.get("beats")
    if beats:
        print(f"Using the detected beat grid ({len(beats)} beats).")
    else:
        print("No beat grid available — falling back to fixed 0.5s scoring windows (rate-my-take-spec.md §3).")

    offset = args.offset
    if args.offset_search > 0:
        refined = refine_offset(take_path, reference_path, args.offset, search_radius=args.offset_search)
        if refined["clipped"]:
            print(f"\n--offset-search {args.offset_search}s around {args.offset}s ran off the start/end of "
                  f"{song_path.name} — using your --offset as given.")
        elif refined["quality"] < RATE_OFFSET_SEARCH_MIN_QUALITY:
            print(f"\n--offset-search found its best alignment at {refined['offset']}s, but the match quality "
                  f"({refined['quality']}) is too low to trust — using your --offset as given. Try a wider "
                  f"--offset-search, or your rough --offset guess may be further off than the search radius.")
        else:
            print(f"\n--offset-search refined {args.offset}s -> {refined['offset']}s (match quality {refined['quality']}).")
            offset = refined["offset"]

    beats = trim_beats_to_take_span(beats, offset, take_path)

    result = score_take(take_path, reference_path, beats, offset_sec=offset)
    beat_scores = result["beats"]
    scored = [b for b in beat_scores if b["score"] is not None]
    if not scored:
        sys.exit(f"No beats could be scored — check --offset (does take.wav's start really line up "
                  f"with song time {offset}s?) and that both files have real audio in them.")

    print(f"\nScored {len(scored)}/{len(beat_scores)} beats.")
    if result["overall_pct"] is not None:
        print(f"Overall closeness: {result['overall_pct']}% "
              f"(raw blended score: {result['overall_raw']} — UNCALIBRATED, see "
              f"RATE_CALIBRATION_FLOOR/CEILING in backing_track.py)")
        print(f"  Pitch (weight {RATE_PITCH_WEIGHT}): {result['overall_pitch']}   "
              f"Timing (weight {RATE_TIMING_WEIGHT}): {result['overall_timing']}")
    else:
        print("Overall closeness: -- (every scored beat was below the reference-confidence floor; "
              "the reference guitar may be silent/very quiet throughout the scored range)")

    print(f"\n{'time':>8}  {'score':>6}  {'pitch':>6}  {'timing':>6}  {'conf':>6}")
    for b in beat_scores:
        if b["score"] is None:
            print(f"{b['time']:8.2f}  {'--':>6}  {'--':>6}  {'--':>6}  {'--':>6}")
        else:
            print(f"{b['time']:8.2f}  {b['score']:6.3f}  {b['pitch']:6.3f}  {b['timing']:6.3f}  {b['confidence']:6.4f}")

    out_path = Path(args.out) if args.out else take_path.with_name(f"{take_path.stem}_rate_heatmap.png")
    _render_rate_heatmap(beat_scores, out_path, take_path.name, song_path.name, result["overall_pct"])
    print(f"\nHeatmap written to: {out_path}")
    print("\nGo/no-go call (rate-my-take-spec.md §6): does this ranking and heatmap match what your "
          "ears say happened? That judgment call is the actual point of this command — nothing above "
          "makes it for you.")


def normalize_loudness(mix: np.ndarray, samplerate: int, target_lufs: float,
                       normalize: bool = True, max_boost_db: float = None) -> tuple:
    """Normalize to a target integrated loudness (LUFS) so backing tracks
    with different stems muted/gained still feel consistently loud, then
    apply a hard peak-safety clamp since loudness normalization can still
    push transient peaks over 0 dBFS.

    'normalize=False' skips the LUFS step entirely (still peak-clamps) —
    a first-class off switch, not buried, since large corrective gain on
    quiet/solo mixes is a known way to make separation artifacts more
    audible (see the "known open issue" this was designed around).
    'max_boost_db' caps how much gain a quiet mix can get boosted by, for
    the same reason; reported back via 'boost_capped' when it fires.

    Returns (normalized_mix, info) rather than printing directly, so both
    the CLI and the HTTP API's JSON response derive their user-facing
    numbers from one place instead of each re-deriving them from the audio
    after the fact."""
    meter = pyln.Meter(samplerate)
    loudness = meter.integrated_loudness(mix)
    info = {
        "measured_lufs": float(loudness) if np.isfinite(loudness) else None,
        "applied_gain_db": 0.0,
        "peak_clamped": False,
        "boost_capped": False,
    }

    if normalize and np.isfinite(loudness):
        gain_db = target_lufs - loudness
        if max_boost_db is not None and gain_db > max_boost_db:
            gain_db = max_boost_db
            info["boost_capped"] = True
        info["applied_gain_db"] = gain_db
        mix = mix * (10 ** (gain_db / 20))

    peak = np.max(np.abs(mix)) if mix.size else 0.0
    if peak > 1.0:
        mix = mix / peak * 0.98
        info["peak_clamped"] = True

    return mix, info


def find_ffmpeg() -> str | None:
    """Robust lookup beyond shutil.which(): GUI-launched processes (a
    double-clicked .app bundle, this project's own dev-preview tooling)
    often don't inherit the PATH an interactive shell would — notably
    missing Homebrew's /opt/homebrew/bin on Apple Silicon, where ffmpeg can
    be genuinely installed and still invisible to shutil.which(). Returns
    None (not a bare "ffmpeg" guess) when truly not found, so callers can
    give a clear error instead of a confusing subprocess failure."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if Path(candidate).exists():
            return candidate
    return None


def write_audio(audio: np.ndarray, samplerate: int, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = out_path.suffix.lower()
    if suffix == ".wav":
        sf.write(str(out_path), audio, samplerate)
        return

    if suffix == ".mp3":
        # soundfile can't write MP3 directly; write a temp WAV then use ffmpeg.
        tmp_wav = out_path.with_suffix(".tmp.wav")
        sf.write(str(tmp_wav), audio, samplerate)
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            tmp_wav.unlink(missing_ok=True)
            raise EngineError("ffmpeg not found. Is it installed? (brew install ffmpeg)")
        result = subprocess.run(
            [ffmpeg, "-y", "-i", str(tmp_wav), "-q:a", "2", str(out_path)],
            capture_output=True, text=True,
        )
        tmp_wav.unlink(missing_ok=True)
        if result.returncode != 0:
            raise EngineError(f"ffmpeg MP3 export failed:\n{result.stderr}\n"
                               f"Is ffmpeg installed? (brew install ffmpeg)")
        return

    raise EngineError(f"Unsupported output format: {suffix}. Use .wav or .mp3.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backing track creator (Step 1 prototype)")
    sub = parser.add_subparsers(dest="command", required=True)

    def model_help(default: str) -> str:
        return (f"Separation model to use (default: {default}). "
                f"Demucs models: {', '.join(MODEL_STEMS)}. "
                f"audio-separator models: {', '.join(AUDIO_SEPARATOR_MODELS)} "
                f"(BT-13: much better guitar-stem quality — see "
                f"guitar-separation-upgrade-spec.md). "
                f"Use htdemucs_6s or bs_roformer_sw to get separate guitar/piano stems.")

    p_sep = sub.add_parser("separate", help="Run Demucs source separation on a track")
    p_sep.add_argument("input", help="Path to input MP3/WAV file")
    p_sep.add_argument("--model", default=DEFAULT_MODEL, help=model_help(DEFAULT_MODEL))
    p_sep.add_argument("--force", action="store_true", help="Re-run even if stems already exist")
    p_sep.set_defaults(func=cmd_separate)

    p_list = sub.add_parser("list", help="List stems already separated for a track")
    p_list.add_argument("input", help="Path to input MP3/WAV file")
    p_list.add_argument("--model", default=DEFAULT_MODEL, help=model_help(DEFAULT_MODEL))
    p_list.set_defaults(func=cmd_list)

    p_split = sub.add_parser("split-guitar",
                              help="Experimental: split a guitar stem by stereo panning "
                                   "into 'center' and 'sides' proxies")
    p_split.add_argument("input", help="Path to input MP3/WAV file")
    p_split.add_argument("--model", default="htdemucs_6s", help=model_help("htdemucs_6s"))
    p_split.add_argument("--stem", default="guitar",
                          help="Name of the stereo stem to split (default: guitar)")
    p_split.add_argument("--method", choices=["spectral", "midside", "hybrid", "coherent"],
                          default=DEFAULT_SPLIT_METHOD,
                          help="Split algorithm (default: spectral). 'spectral' adapts the "
                               "center/sides split per frequency bin, which can separate "
                               "partially- or inconsistently-panned mixes better than the "
                               "blunt whole-track 'midside' split. 'hybrid' (Option D) further "
                               "sharpens 'spectral' using onset-to-beat-grid alignment — falls "
                               "back to plain 'spectral' if no beat grid is available. 'coherent' "
                               "is for the case where 'spectral' already gives a clean 'center' "
                               "but its 'sides' still has strong bleed from center's content: it "
                               "phase-coherently cancels 'spectral''s center estimate out of the "
                               "original left/right channels directly, usually leaving much less "
                               "bleed in 'sides' than the other methods.")
    p_split.set_defaults(func=cmd_split_guitar)

    p_mix = sub.add_parser("mix", help="Mix down a backing track with stems muted/gained")
    p_mix.add_argument("input", help="Path to input MP3/WAV file (used to locate its stems)")
    p_mix.add_argument("--model", default=DEFAULT_MODEL, help=model_help(DEFAULT_MODEL))
    p_mix.add_argument("--mute", default="",
                        help=f"Comma-separated stems to remove, from: {', '.join(DEFAULT_STEM_NAMES)} "
                             f"(depends on --model; see 'list')")
    p_mix.add_argument("--gain", default="",
                        help="Comma-separated stem=value linear gain overrides, e.g. "
                             "'drums=0.4,other=1.2'. Applied after --mute; a stem "
                             "given both is muted unless --gain overrides it.")
    p_mix.add_argument("--mute-range", default="",
                        help="Comma-separated stem=start-end time ranges to mute within "
                             "(instead of muting the whole stem), e.g. "
                             "'guitar=1:15-1:45' to cut just a solo. Timestamps accept "
                             "M:SS, H:MM:SS, or raw seconds. Repeat the stem for multiple "
                             "ranges: 'guitar=1:15-1:45,guitar=3:00-3:20'.")
    p_mix.add_argument("--target-lufs", type=float, default=DEFAULT_TARGET_LUFS,
                        help=f"Target integrated loudness in LUFS for the export "
                             f"(default: {DEFAULT_TARGET_LUFS})")
    p_mix.add_argument("--no-normalize", dest="normalize", action="store_false",
                        help="Skip loudness normalization entirely (still peak-clamps). "
                             "Large corrective gain on quiet/solo mixes can make separation "
                             "artifacts more audible — this is a first-class off switch, not "
                             "a hidden default.")
    p_mix.add_argument("--max-boost-db", type=float, default=DEFAULT_MAX_BOOST_DB,
                        help=f"Cap how much a quiet mix can be boosted to reach the target "
                             f"loudness, for the same reason as --no-normalize (default: "
                             f"{DEFAULT_MAX_BOOST_DB})")
    p_mix.add_argument("-o", "--output", default="backing_track.wav",
                        help="Output file path (.wav or .mp3)")
    p_mix.set_defaults(func=cmd_mix)

    p_rate = sub.add_parser("rate", help="V4-R1a research spike: score a dry take against the song's guitar stem")
    p_rate.add_argument("take", help="Path to the dry take WAV to score")
    p_rate.add_argument("song", help="Path to the original song file (used to locate its guitar stem)")
    p_rate.add_argument("--model", default=DEFAULT_MODEL, help=model_help(DEFAULT_MODEL))
    p_rate.add_argument("--stem", default="guitar", help="Reference stem to score against (default: guitar)")
    p_rate.add_argument("--offset", type=float, default=0.0,
                         help="Song-time (seconds) that take.wav's sample 0 corresponds to — "
                              "get this wrong and every score is meaningless (default: 0.0, "
                              "i.e. the take starts at the top of the song). With --offset-search, "
                              "this only needs to be a rough, by-ear guess.")
    p_rate.add_argument("--offset-search", type=float, default=0.0,
                         help="Seconds to search around --offset for the actual best-aligned start "
                              "(onset-envelope cross-correlation), instead of trusting --offset exactly. "
                              "0 (default) disables this and uses --offset as given; try 2-3 if your "
                              "--offset is a rough guess (e.g. eyeballed from a transport or scrubbing "
                              "video) rather than a known-exact value.")
    p_rate.add_argument("--out", default=None,
                         help="Heatmap PNG output path (default: <take>_rate_heatmap.png next to the take)")
    p_rate.set_defaults(func=cmd_rate)

    return parser



# ---------------------------------------------------------------------------
# Audio -> Guitar Pro tab (research/audio-to-tab-spec.md)
#
# Transcribes a separated guitar stem into notes with string/fret positions.
# v1 targets LEAD LINES: librosa.pyin is monophonic, so chords and power
# chords come out as one note or as nonsense. That is a property of the
# pitch tracker, not a rough edge to be polished later.
#
# Measured limits, from the synthetic fixtures this was built against (a
# known MIDI phrase rendered to plucked-string audio, so there is real
# ground truth rather than an ear judgement):
#
#   note length          frame 2048   frame 3072   frame 4096
#   16ths @120 (0.125s)     100%         100%         100%
#   16ths @160 (0.094s)      57%          29%           7%
#   16ths @200 (0.075s)       0%          14%          21%
#
# Two things fall out of that and drive the design below:
#
#   1. Roughly 0.125s per note (16ths at 120 BPM) is the reliable floor.
#      Faster than that degrades sharply no matter how it is configured.
#      TAB_RELIABLE_NOTE_SEC records it so the UI can say so honestly
#      instead of quietly producing a bad tab.
#   2. Long analysis frames are needed for LOW strings (a 73Hz drop-D note
#      needs more periods than a 2048-sample frame holds) but actively hurt
#      FAST notes. Rather than pick one compromise constant, the frame
#      length is derived from the tuning the user selected — see
#      _tab_frame_length. A standard-tuning lead line gets the short frame
#      that suits fast playing; a drop-C riff gets the long one it needs.
# ---------------------------------------------------------------------------

TAB_FMIN_HZ = 61.7           # B1 — covers 7-string low B and drop-B/C 6-strings
TAB_FMAX_HZ = 1318.5         # E6, same ceiling Rate My Take uses
TAB_VOICED_FLOOR = 0.5       # pyin confidence floor, calibrated for RATE_PITCH_VOICED_PROB_FLOOR
TAB_HOP_LENGTH = 256         # ~5.8ms — keeps onset timing tight regardless of frame length
TAB_MEDIAN_FILTER_SEC = 0.05 # kills vibrato wobble / octave glitches
TAB_MIN_NOTE_SEC = 0.06      # shorter than this is an artifact, not a note
TAB_GAP_SEC = 0.06           # confidence dropout longer than this ends a note
TAB_RELIABLE_NOTE_SEC = 0.125  # measured; below this, recall falls off a cliff

# Open-string MIDI numbers, LOW string (6) first. Deliberately explicit
# rather than derived: these are the tunings this app's users actually play,
# and a wrong tuning produces a tab that is worse than no tab at all.
TAB_TUNINGS = {
    "E standard":  [40, 45, 50, 55, 59, 64],
    "Drop D":      [38, 45, 50, 55, 59, 64],
    "D standard":  [38, 43, 48, 53, 57, 62],
    "Drop C":      [36, 43, 48, 53, 57, 62],
    "C# standard": [39, 44, 49, 54, 58, 63],
    "Drop C#":     [37, 44, 49, 54, 58, 63],
    "B standard":  [35, 40, 45, 50, 54, 59],
    "Drop B":      [34, 41, 46, 51, 55, 60],
    "7-string B":  [35, 40, 45, 50, 55, 59, 64],
}
TAB_MAX_FRET = 24


def _tab_frame_length(tuning_midi: list) -> int:
    """pyin frame length chosen from how low the tuning goes — see this
    section's header for the measurements behind the thresholds. Two periods
    of the lowest pitch must fit inside the frame or pyin's confidence
    collapses (measured: drop-D's low D read 0.23 confidence at 2048, below
    the 0.5 floor, so those notes vanished entirely)."""
    lowest_hz = 440.0 * 2 ** ((min(tuning_midi) - 69) / 12.0)
    if lowest_hz >= 80:   # E standard and up
        return 2048
    if lowest_hz >= 65:   # drop D / D standard
        return 3072
    return 4096           # drop C and below, 7-string


# Mean pyin voiced-probability below this reads as polyphonic material.
# Measured on controlled synthetic input: single notes 0.911, power chords
# 0.010, full triads 0.010 — a gap wide enough that this needs no tuning.
# It exists so a chordal stem produces an explanation instead of an empty
# tab; the first real separated guitar stem tried here was rhythm guitar and
# returned zero notes with no hint as to why.
TAB_POLYPHONY_VOICED_MEAN = 0.15


def _tab_extract_notes(y, sr: int, frame_length: int, tuning_offset_semitones: float = 0.0) -> list:
    """F0 -> discrete notes. Three independent things end a note, and all
    three are needed: a sustained semitone change (a slide or a new note), a
    confidence dropout (a rest), and an ONSET inside the note (it was
    re-picked). The third is easy to miss and the fixtures caught it — a
    repeated same note has no pitch change and no dropout, and recall on that
    case measured 12.5% without onset splitting and 100% with it."""
    import librosa

    # pyin scores HARMONIC content; a distorted guitar stem carries a lot of
    # broadband noise (the distortion itself, plus separation artifacts) that
    # drags its confidence down until nothing clears the floor. Measured on a
    # real separated Iron Maiden lead stem: mean voiced probability 0.0105 raw
    # (nothing at all above the 0.5 floor) vs 0.0613 after taking the harmonic
    # component — a 6x improvement on the exact material that was producing
    # unusable transcriptions.
    #
    # A high-pass was tried alongside this and dropped: at 180Hz it helped
    # again (0.098), but 180Hz is above the fundamental of every note on the
    # low string of a drop tuning, so it would delete real notes. Set safely
    # from the tuning instead (0.8x the lowest fundamental) it measured
    # 0.0627 — inside the noise, and not worth the extra failure mode.
    #
    # Costs about 11% of real time on top of pyin. Onsets stay on the
    # ORIGINAL signal: the harmonic component is precisely the part with the
    # transients taken out, which is what onset detection needs.
    harmonic = librosa.effects.harmonic(y, margin=3.0)

    f0, _, voiced = librosa.pyin(
        harmonic, fmin=TAB_FMIN_HZ, fmax=TAB_FMAX_HZ, sr=sr,
        frame_length=frame_length, hop_length=TAB_HOP_LENGTH,
    )
    times = librosa.times_like(f0, sr=sr, hop_length=TAB_HOP_LENGTH)
    ok = ~np.isnan(f0) & (voiced >= TAB_VOICED_FLOOR)
    onsets = librosa.onset.onset_detect(y=y, sr=sr, units="time", backtrack=True)
    _tab_extract_notes.last_voiced_mean = float(np.nanmean(voiced)) if len(voiced) else 0.0

    midi = np.full(len(f0), np.nan)
    midi[ok] = 69 + 12 * np.log2(f0[ok] / 440.0) - tuning_offset_semitones

    # Median-filter the confident frames so vibrato doesn't split notes.
    dt = float(np.median(np.diff(times))) if len(times) > 1 else 0.01
    w = max(1, int(round(TAB_MEDIAN_FILTER_SEC / dt)) | 1)
    idx = np.where(ok)[0]
    if len(idx):
        padded = np.pad(midi[idx], w // 2, mode="edge")
        midi[idx] = np.array([np.median(padded[i:i + w]) for i in range(len(idx))])

    notes, cur = [], None
    for i, t in enumerate(times):
        if not ok[i]:
            if cur and (t - cur["last_t"]) > TAB_GAP_SEC:
                cur["offset"] = cur["last_t"]
                notes.append(cur)
                cur = None
            continue
        m = midi[i]
        if cur is None:
            cur = {"onset": float(t), "last_t": float(t), "vals": [m], "conf": [voiced[i]]}
            continue
        repicked = False
        if len(onsets):
            hit = onsets[(onsets > cur["onset"] + TAB_MIN_NOTE_SEC) & (onsets <= t)]
            if len(hit) and hit[-1] > cur.get("last_split", cur["onset"]):
                repicked = True
                cur["last_split"] = float(hit[-1])
        if repicked or abs(m - np.median(cur["vals"][-5:])) >= 0.5:
            cur["offset"] = cur["last_t"]
            notes.append(cur)
            cur = {"onset": float(t), "last_t": float(t), "vals": [m], "conf": [voiced[i]]}
        else:
            cur["vals"].append(m)
            cur["conf"].append(voiced[i])
            cur["last_t"] = float(t)
    if cur:
        cur.setdefault("offset", cur["last_t"])
        notes.append(cur)

    out = []
    for n in notes:
        dur = n["offset"] - n["onset"]
        if dur < TAB_MIN_NOTE_SEC:
            continue
        out.append({
            "onset": round(n["onset"], 4),
            "offset": round(n["offset"], 4),
            # median, not mean: a bend skews the mean off the fretted pitch
            "midi": int(round(float(np.median(n["vals"])))),
            "confidence": round(float(np.mean(n["conf"])), 3),
        })
    return out



# Subdivisions tried per bar, as (divisions-per-beat, is_triplet, gp_duration).
# gp_duration is alphaTab/Guitar Pro's own denominator (4=quarter, 8=eighth...).
TAB_SUBDIVISIONS = [(1, False, 4), (2, False, 8), (4, False, 16), (3, True, 8), (6, True, 16)]
TAB_GRID_TOLERANCE = 1.25  # a coarser grid wins unless it is >25% worse


def _tab_quantize(notes: list, beats: list) -> list:
    """Snap onsets/durations to the existing beat grid.

    The grid is chosen PER BAR, not once for the song: metal alternates
    straight and triplet feels constantly, and forcing one grid on a whole
    song is the classic way a transcription becomes unreadable. Within
    tolerance the COARSER grid wins, so a bar of straight 16ths doesn't get
    notated as 32nd-triplets because two notes landed 8ms late.
    """
    if not beats or len(beats) < 2 or not notes:
        return notes
    beats = [float(b) for b in beats]
    spb = float(np.median(np.diff(beats)))  # seconds per beat

    # Group notes into bars of 4 beats (v1 assumes 4/4 — see the caller's note)
    bar_edges = beats[::4] + [beats[-1] + spb]
    out = []
    for bi in range(len(bar_edges) - 1):
        b0, b1 = bar_edges[bi], bar_edges[bi + 1]
        inbar = [n for n in notes if b0 <= n["onset"] < b1]
        if not inbar:
            continue
        best = None
        for div, is_trip, gp_dur in TAB_SUBDIVISIONS:
            step = spb / div
            err = sum(abs(n["onset"] - (b0 + round((n["onset"] - b0) / step) * step)) for n in inbar)
            err /= len(inbar)
            if best is None or err * TAB_GRID_TOLERANCE < best[0]:
                best = (err, step, gp_dur, is_trip, div)
        err, step, gp_dur, is_trip, div = best
        bar_steps = 4 * div  # v1 is 4/4, so four beats of `div` steps each

        # Position AND length are both expressed in grid steps. The writer
        # needs the position: without it the only way to place a note is
        # "next to the previous one", which packs every bar against beat 1
        # and destroys the rhythm. It needs the length for the same reason —
        # a held note that gets written as one grid unit is what makes the
        # playback sound staccato.
        placed = []
        for n in sorted(inbar, key=lambda x: x["onset"]):
            k = min(bar_steps - 1, max(0, round((n["onset"] - b0) / step)))
            steps = max(1, int(round((n["offset"] - n["onset"]) / step)))
            placed.append({**n, "gp_step": k, "gp_steps": steps})

        # The transcription is monophonic, so two notes can never sound at
        # once. Rounding can still push one note's tail past the next one's
        # onset; clip rather than emit an overlap the writer can't notate.
        for i, n in enumerate(placed):
            limit = placed[i + 1]["gp_step"] if i + 1 < len(placed) else bar_steps
            n["gp_steps"] = max(1, min(n["gp_steps"], limit - n["gp_step"]))
            q_on = b0 + n["gp_step"] * step
            n.update({"onset": round(q_on, 4),
                      "duration": round(n["gp_steps"] * step, 4),
                      "gp_duration": gp_dur,
                      "bar_steps": bar_steps,
                      "triplet": is_trip,
                      "bar": bi})
        out.extend(placed)
    out.sort(key=lambda n: n["onset"])
    return out


def _tab_assign_frets(notes: list, tuning_midi: list) -> list:
    """String/fret assignment as a shortest path over the fretboard.

    The same pitch is playable in up to 6 places, so this is a real
    optimisation rather than a lookup. Costs are shaped the way a hand moves:
    sliding the hand is expensive, crossing strings is cheap, open strings are
    slightly preferred (they anchor a position and players do use them), and
    the dusty end above fret 12 is avoided unless the pitch forces it.

    Same Viterbi idiom detect_chords already uses — see that function for the
    house style on this.
    """
    if not notes:
        return notes
    n_strings = len(tuning_midi)

    def options(midi):
        opts = []
        for s_idx, open_midi in enumerate(tuning_midi):
            fret = midi - open_midi
            if 0 <= fret <= TAB_MAX_FRET:
                # string 1 = highest in Guitar Pro numbering
                opts.append((n_strings - s_idx, fret))
        return opts

    # Trellis
    prev_states, prev_cost, back = None, None, []
    for n in notes:
        states = options(n["midi"])
        if not states:
            states = [(1, 0)]  # out of range for this tuning — flagged below
        local = [0.0 if f > 0 else -0.5 for (_s, f) in states]           # open-string bonus
        local = [c + (2.0 if f > 12 else 0.0) for c, (_s, f) in zip(local, states)]  # high-fret penalty
        if prev_states is None:
            prev_cost = list(local)
            back.append([-1] * len(states))
        else:
            cost, bp = [], []
            for j, (s_j, f_j) in enumerate(states):
                best_i, best_c = 0, float("inf")
                for i, (s_i, f_i) in enumerate(prev_states):
                    # hand movement dominates; string crossing is cheap
                    c = prev_cost[i] + abs(f_j - f_i) * 1.0 + abs(s_j - s_i) * 0.25
                    if c < best_c:
                        best_c, best_i = c, i
                cost.append(best_c + local[j])
                bp.append(best_i)
            prev_cost, back = cost, back + [bp]
        prev_states = states
        n["_states"] = states

    # Backtrace
    j = int(np.argmin(prev_cost))
    picks = [None] * len(notes)
    for i in range(len(notes) - 1, -1, -1):
        picks[i] = notes[i]["_states"][j]
        j = back[i][j] if back[i][j] >= 0 else 0

    out = []
    for n, (string, fret) in zip(notes, picks):
        playable = any(0 <= n["midi"] - om <= TAB_MAX_FRET for om in tuning_midi)
        d = {k: v for k, v in n.items() if k != "_states"}
        d["string"] = string
        d["fret"] = fret
        if not playable:
            d["out_of_range"] = True
        out.append(d)
    return out


def transcribe_stem_to_tab(stem_path, beats: list, tuning: str = "E standard",
                           start_sec: float = None, end_sec: float = None) -> dict:
    """Full audio -> tab-ready note list. See this section's header for what
    v1 can and cannot do (short version: lead lines yes, chords no, and
    nothing faster than about 16ths at 120 BPM)."""
    import librosa

    tuning_midi = TAB_TUNINGS.get(tuning) or TAB_TUNINGS["E standard"]
    frame_length = _tab_frame_length(tuning_midi)

    offset = float(start_sec) if start_sec else 0.0
    duration = (float(end_sec) - offset) if end_sec else None
    y, sr = librosa.load(str(stem_path), sr=None, mono=True, offset=offset, duration=duration)
    if not len(y):
        return {"notes": [], "tuning": tuning, "error": "That section of the stem is empty."}

    # A stem recorded slightly sharp/flat would otherwise quantise a semitone
    # off across the whole transcription.
    tuning_offset = float(librosa.estimate_tuning(y=y, sr=sr))

    notes = _tab_extract_notes(y, sr, frame_length, tuning_offset_semitones=tuning_offset)
    for n in notes:  # back into song time
        n["onset"] = round(n["onset"] + offset, 4)
        n["offset"] = round(n["offset"] + offset, 4)

    windowed = [b for b in (beats or []) if (not end_sec or b <= float(end_sec) + 2)]
    notes = _tab_quantize(notes, windowed)
    notes = _tab_assign_frets(notes, tuning_midi)

    # Bar indices come out numbered from the SONG's first beat, so
    # transcribing a solo at 2:00 would otherwise emit ~60 leading empty bars
    # before the first note. Renumber from the first bar that actually has
    # something in it, and report the offset so the UI can still say which
    # part of the song this came from.
    first_bar = min((n["bar"] for n in notes), default=0)
    for n in notes:
        n["bar"] -= first_bar

    voiced_mean = getattr(_tab_extract_notes, "last_voiced_mean", 0.0)
    polyphonic = voiced_mean < TAB_POLYPHONY_VOICED_MEAN

    fast = sum(1 for n in notes if n.get("duration", 1) < TAB_RELIABLE_NOTE_SEC)
    return {
        "notes": notes,
        "start_sec": round(offset, 2),
        "end_sec": round(float(end_sec), 2) if end_sec else None,
        "polyphonic": polyphonic,
        "voiced_mean": round(voiced_mean, 3),
        "tuning": tuning,
        "tuning_midi": tuning_midi,
        "tuning_offset_cents": round(tuning_offset * 100, 1),
        "frame_length": frame_length,
        "note_count": len(notes),
        "fast_note_count": fast,
        "reliable_note_sec": TAB_RELIABLE_NOTE_SEC,
    }


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except EngineError as exc:
        # Restores the sys.exit(message) UX these engine helpers used to
        # have directly — a clean one-line message and exit code 1, no
        # traceback — now that they raise a normal exception instead (so
        # server.py's svc_* callers see an ordinary exception too).
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
