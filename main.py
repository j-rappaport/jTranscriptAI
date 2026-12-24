import uuid
import os
import re
import struct
import threading
import time
import asyncio
import shutil
import errno
import io
import zipfile
import hmac
import hashlib
import boto3
from botocore.config import Config as BotoConfig
import psycopg2
import psycopg2.extras
import assemblyai as aai
import stripe
import ffmpeg
from datetime import datetime, timezone, timedelta
from docx import Document
from docx.shared import Pt
from docx.enum.text import WD_LINE_SPACING, WD_ALIGN_PARAGRAPH
from fastapi import FastAPI, UploadFile, File, HTTPException, Header, Request, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, StreamingResponse, FileResponse
from dotenv import load_dotenv
from fastapi import Depends
from typing import List
import mimetypes
import httpx
from jose import jwt as jose_jwt, JWTError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from postprocess import postprocess_blocks, postprocess_text, OPTIONAL_RULES

load_dotenv()

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")

# Audio is stored in this S3 bucket; without one (local development) it goes in LOCAL_STORAGE_DIR
AUDIO_BUCKET = os.getenv("AUDIO_BUCKET")
LOCAL_STORAGE_DIR = os.path.join(os.path.dirname(__file__), "storage")
LOCAL_STORAGE_URL = os.getenv("LOCAL_STORAGE_URL", "http://localhost:8000")
STORAGE_MAX_BYTES = 500_000_000
# Mono courtroom audio loses nothing at 64 kbps, and ~29 MB/hour keeps uploads small
MIXDOWN_BITRATE = "64k"
UPLOAD_ATTEMPTS = 3
AUDIO_URL_TTL_SECONDS = 12 * 3600  # signed audio link for the Review page; long enough for a session
DEFAULT_AUDIO_RETENTION_DAYS = 10
# Jobs uploaded before the 10-day policy keep the old 5-year retention
SHORT_RETENTION_START = datetime(2026, 11, 16, tzinfo=timezone.utc)
LEGACY_AUDIO_RETENTION_DAYS = 1825
# Bump TERMS_VERSION whenever legal/terms-of-service.html changes; every user must accept it again
TERMS_VERSION = "2026-11-15"
TERMS_PATH = os.path.join(os.path.dirname(__file__), "legal", "terms-of-service.html")

CREDIT_PACKS = {
    "30m": {"hours": 0.5, "price_cents": 100,  "label": "30 minutes"},
    "5h":  {"hours": 5,   "price_cents": 1000, "label": "5 hours"},
    "15h": {"hours": 15,  "price_cents": 2500, "label": "15 hours"},
    "50h": {"hours": 50,  "price_cents": 7000, "label": "50 hours"},
}

app = FastAPI(title="Court Record Pro")

@app.on_event("startup")
async def mark_stuck_jobs():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET status='error', error='Interrupted — server restarted during transcription' "
                "WHERE status IN ('pending', 'transcribing')"
            )
    threading.Thread(target=run_retention_cleanup_loop, daemon=True).start()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_jwks_cache = None

def _get_jwks():
    global _jwks_cache
    if _jwks_cache is None:
        _jwks_cache = httpx.get(os.getenv("CLERK_JWKS_URL")).json()
    return _jwks_cache

def _verify_token(token: str) -> str:
    global _jwks_cache
    jwks = _get_jwks()
    try:
        kid = jose_jwt.get_unverified_header(token).get("kid")
        key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
        if key is None:
            _jwks_cache = None
            jwks = _get_jwks()
            key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
        if key is None:
            raise HTTPException(status_code=401, detail="Unknown signing key")
        payload = jose_jwt.decode(token, key, algorithms=["RS256"], options={"verify_aud": False})
        return payload["sub"]
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Authentication error")

def require_auth(authorization: str = Header(default=None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated",
                            headers={"WWW-Authenticate": "Bearer"})
    return _verify_token(authorization[7:])

aai.settings.api_key = os.getenv("ASSEMBLYAI_API_KEY")


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_conn():
    return psycopg2.connect(os.getenv("DATABASE_URL"))


def db_create_job(job_id: str, filename: str, audio_path: str, user_id: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO jobs (id, status, filename, audio_path, user_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (job_id, "pending", filename, audio_path, user_id)
            )


def db_update_audio_path(job_id: str, audio_path: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE jobs SET audio_path=%s WHERE id=%s", (audio_path, job_id))


def db_delete_job(job_id: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM jobs WHERE id=%s", (job_id,))


def db_update_filename(job_id: str, filename: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE jobs SET filename=%s WHERE id=%s", (filename, job_id))


def db_update_info(job_id: str, info: dict):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE jobs SET info=%s WHERE id=%s", (psycopg2.extras.Json(info), job_id))


def db_update_audio_meta(job_id: str, segment_map: list, channel_mix: list):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET segment_map=%s, channel_mix=%s WHERE id=%s",
                (psycopg2.extras.Json(segment_map) if segment_map else None,
                 psycopg2.extras.Json(channel_mix) if channel_mix else None, job_id)
            )


def db_update_status(job_id: str, status: str, error: str = None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE jobs SET status=%s, error=%s WHERE id=%s",
                (status, error, job_id)
            )


def db_update_done(job_id: str, blocks: list, original_blocks: list, duration_ms: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE jobs
                SET status='done', utterances=%s, original_utterances=%s, audio_duration_ms=%s
                WHERE id=%s
                """,
                (psycopg2.extras.Json(blocks), psycopg2.extras.Json(original_blocks), duration_ms, job_id)
            )


def db_get_job(job_id: str) -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT *, md5(utterances::text) AS blocks_version FROM jobs WHERE id=%s", (job_id,))
            row = cur.fetchone()
            return dict(row) if row else None

def db_update_blocks(job_id: str, blocks: list, base_version: str = None):
    """Saves the editable transcript and returns its new version (an md5 of the stored
    JSON). With base_version, saves only if the transcript is still at that version and
    returns None otherwise, so a stale Review tab can't overwrite newer changes."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            sql = "UPDATE jobs SET utterances=%s WHERE id=%s"
            params = [psycopg2.extras.Json(blocks), job_id]
            if base_version is not None:
                sql += " AND md5(utterances::text)=%s"
                params.append(base_version)
            cur.execute(sql + " RETURNING md5(utterances::text)", params)
            row = cur.fetchone()
            return row[0] if row else None


def db_get_all_jobs(user_id: str) -> list:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, status, filename, audio_duration_ms, created_at, audio_path FROM jobs WHERE user_id=%s ORDER BY created_at DESC",
                (user_id,)
            )
            rows = [dict(row) for row in cur.fetchall()]
            for row in rows:
                row["audio_available"] = bool(row["audio_path"])
                del row["audio_path"]
            return rows


def db_get_credits(user_id: str) -> int:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT credits_ms FROM user_credits WHERE user_id=%s", (user_id,))
            row = cur.fetchone()
            return row[0] if row else 0

def db_add_credits(user_id: str, ms: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_credits (user_id, credits_ms)
                VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET credits_ms = user_credits.credits_ms + EXCLUDED.credits_ms
                """,
                (user_id, ms)
            )

def db_deduct_credits(user_id: str, ms: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE user_credits SET credits_ms = credits_ms - %s WHERE user_id = %s",
                (ms, user_id)
            )


def db_get_settings(user_id: str) -> dict:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT settings FROM user_settings WHERE user_id=%s", (user_id,))
            row = cur.fetchone()
            return row[0] if row else {}


def db_update_settings(user_id: str, settings: dict) -> dict:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_settings (user_id, settings)
                VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET settings = user_settings.settings || EXCLUDED.settings, updated_at = now()
                RETURNING settings
                """,
                (user_id, psycopg2.extras.Json(settings))
            )
            return cur.fetchone()[0]


def read_tutc_timestamp(data: bytes):
    idx = data.find(b'TUTC')
    if idx >= 0 and idx + 16 <= len(data):
        return struct.unpack('<Q', data[idx+8:idx+16])[0]
    return None

_FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)

def read_tloc_local_ms(data: bytes):
    """Read the TRM 'TLOC' chunk (local recording time, Windows FILETIME: 100ns
    ticks since 1601-01-01) and return it as a "floating" epoch-ms value -- i.e.
    the literal wall-clock digits (hour/min/sec) reinterpreted as if UTC, so that
    formatting it with UTC-based methods anywhere reproduces those same digits
    regardless of server/browser timezone. Not a real UTC instant."""
    idx = data.find(b'TLOC')
    if idx < 0 or idx + 16 > len(data):
        return None
    raw = struct.unpack('<Q', data[idx+8:idx+16])[0]
    dt = _FILETIME_EPOCH + timedelta(microseconds=raw / 10)
    return int(dt.timestamp() * 1000)

# Multichannel mixdown. Courtroom recorders (e.g. .trm, 8 channels) give each mic its own
# channel, and how many are wired up, live, or just room noise varies job to job. Without
# explicit handling ffmpeg guesses a surround layout and downmixes by surround rules, which
# drops some mics into one ear only. Instead, measure every channel and mix only the live ones.
DEAD_CHANNEL_DB = 30      # loudest moment this far below the loudest channel's -> dead/unused mic
NOISE_ONLY_RANGE_DB = 5   # loudest moment this close to the channel's average -> steady hum, no speech

def _audio_stream(paths: list):
    inputs = [ffmpeg.input(p).audio for p in paths]
    return inputs[0] if len(inputs) == 1 else ffmpeg.concat(*inputs, v=0, a=1)

def measure_channels(paths: list) -> dict:
    """Per-channel stats (dB) over the whole job: {channel_number: {"RMS level", "RMS peak", "Peak level"}}.
    "RMS peak" is the loudest 0.5s window, so a mic used only briefly still registers as live."""
    _, err = (_audio_stream(paths)
              .filter('astats', length=0.5, measure_overall='none',
                      measure_perchannel='RMS_level+RMS_peak+Peak_level')
              .output('-', format='null')
              .run(quiet=True))
    stats, ch = {}, None
    for line in err.decode(errors='replace').splitlines():
        if m := re.search(r"Channel: (\d+)", line):
            ch = int(m.group(1))
            stats[ch] = {}
        elif ch is not None and (m := re.search(r"(RMS level|RMS peak|Peak level) dB: (\S+)", line)):
            stats[ch][m.group(1)] = max(float(m.group(2)), -200.0)
    return stats

def pick_live_channels(stats: dict) -> list:
    loudest = max(s["RMS peak"] for s in stats.values())
    audible = [c for c, s in stats.items() if s["RMS peak"] >= loudest - DEAD_CHANNEL_DB]
    speech = [c for c in audible if stats[c]["RMS peak"] - stats[c]["RMS level"] >= NOISE_ONLY_RANGE_DB]
    return speech or audible

def merge_audio_files(paths: list, output_path: str):
    """Returns the per-channel mix decision for multichannel input (None for mono):
    [{"channel", "used", "rms_peak_db", "rms_level_db"}, ...]"""
    stream = _audio_stream(paths)
    channel_mix = None
    probe = ffmpeg.probe(paths[0])
    channels = next(s["channels"] for s in probe["streams"] if s["codec_type"] == "audio")
    if channels > 1:
        stats = measure_channels(paths)
        live = pick_live_channels(stats)
        # Equal-weight sum; scale down only if the live channels' combined peaks could clip
        peak_sum = sum(10 ** (stats[c]["Peak level"] / 20) for c in live)
        gain = min(1.0, 0.95 / peak_sum) if peak_sum > 0 else 1.0
        channel_mix = [{"channel": c, "used": c in live,
                        "rms_peak_db": round(s["RMS peak"], 1), "rms_level_db": round(s["RMS level"], 1)}
                       for c, s in sorted(stats.items())]
        print(f"Audio mixdown: {channels} channels, mixing {live}, gain {gain:.2f}")
        # pan's "<" averages the channels (ffmpeg-python would escape the "=" form); volume restores the sum
        stream = (stream
                  .filter('pan', 'mono|c0<' + '+'.join(f'c{c - 1}' for c in live))
                  .filter('volume', round(len(live) * gain, 4)))
    (stream
     .output(output_path, acodec='libmp3lame', audio_bitrate=MIXDOWN_BITRATE)
     .run(overwrite_output=True, quiet=True))
    return channel_mix

def build_segment_map(sorted_file_data):
    """Map each source file's position in the merged audio to its real-world local
    start time, from the (ts, local_ms, filename, path) tuples in merge order.
    Returns None if any file lacks a TLOC timestamp -- a partial map isn't useful."""
    if any(d[1] is None for d in sorted_file_data):
        return None
    segments = []
    cursor_ms = 0
    for _ts, local_ms, _filename, path in sorted_file_data:
        probe = ffmpeg.probe(path)
        duration_ms = int(float(probe['format']['duration']) * 1000)
        segments.append({"start_ms": cursor_ms, "end_ms": cursor_ms + duration_ms, "local_start_ms": local_ms})
        cursor_ms += duration_ms
    return segments

def audio_duration_ms(path: str) -> int:
    return int(float(ffmpeg.probe(path)['format']['duration']) * 1000)

def format_duration(ms: int, round_up: bool = False) -> str:
    minutes = -(-max(0, ms) // 60_000) if round_up else max(0, ms) // 60_000
    hours, minutes = divmod(minutes, 60)
    return f"{hours} hr {minutes} min" if hours else f"{minutes} min"

def extract_case_name(filename: str) -> str:
    m = re.match(r'^(.+?)_\d{8}-\d{4}_', filename)
    return m.group(1) if m else os.path.splitext(filename)[0]


# ---------------------------------------------------------------------------
# Audio storage: S3 in production (the server's IAM role grants access), a local folder in development
# ---------------------------------------------------------------------------

if not AUDIO_BUCKET and os.getenv("LOCAL_STORAGE") != "1":
    raise RuntimeError("Set AUDIO_BUCKET (S3), or LOCAL_STORAGE=1 for local development")
AWS_REGION = os.getenv("AWS_REGION", "us-east-2")
# The regional endpoint: links on the global one (bucket.s3.amazonaws.com) fail for a new bucket outside us-east-1
s3 = boto3.client(
    "s3", region_name=AWS_REGION, endpoint_url=f"https://s3.{AWS_REGION}.amazonaws.com",
    config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "virtual"}),
) if AUDIO_BUCKET else None
# Local links only need to outlive a uvicorn reload, not to be secret from anyone but this machine
LOCAL_SIGNING_KEY = os.getenv("LOCAL_STORAGE_SECRET", "local-dev").encode()


def _local_path(key: str) -> str:
    if not re.fullmatch(r"[\w-]+/[\w-]+\.\w+", key):
        raise ValueError(f"bad storage key: {key}")
    return os.path.join(LOCAL_STORAGE_DIR, key)


def _local_signature(key: str, expires: int) -> str:
    return hmac.new(LOCAL_SIGNING_KEY, f"{key}:{expires}".encode(), hashlib.sha256).hexdigest()


def storage_upload(key: str, local_path: str):
    if s3:
        mime_type, _ = mimetypes.guess_type(local_path)
        # upload_file streams from disk in parts and retries failed parts itself
        s3.upload_file(local_path, AUDIO_BUCKET, key,
                       ExtraArgs={"ContentType": mime_type or "application/octet-stream"})
    else:
        dest = _local_path(key)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(local_path, dest)


def with_upload_retries(fn, *args):
    """Large uploads sometimes drop mid-request ("Server disconnected without sending a
    response"); retry dropped connections and server errors a few times before failing."""
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            return fn(*args)
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            retryable = not isinstance(e, httpx.HTTPStatusError) or e.response.status_code >= 500
            if not retryable or attempt == UPLOAD_ATTEMPTS:
                raise
            print(f"{fn.__name__} failed ({e}), retrying ({attempt}/{UPLOAD_ATTEMPTS - 1})")
            time.sleep(5 * attempt)


def storage_sign_url(key: str, expires_in: int = 3600) -> str:
    if s3:
        return s3.generate_presigned_url("get_object", Params={"Bucket": AUDIO_BUCKET, "Key": key}, ExpiresIn=expires_in)
    expires = int(time.time()) + expires_in
    return f"{LOCAL_STORAGE_URL}/local-audio/{key}?expires={expires}&sig={_local_signature(key, expires)}"


def storage_delete(key: str):
    if s3:
        s3.delete_object(Bucket=AUDIO_BUCKET, Key=key)
    elif os.path.exists(_local_path(key)):
        os.remove(_local_path(key))


def cleanup_expired_audio():
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id, user_id, audio_path, created_at FROM jobs WHERE audio_path IS NOT NULL")
            jobs = cur.fetchall()

    for job in jobs:
        default_days = DEFAULT_AUDIO_RETENTION_DAYS if job["created_at"] >= SHORT_RETENTION_START else LEGACY_AUDIO_RETENTION_DAYS
        retention_days = db_get_settings(job["user_id"]).get("audio_retention_days", default_days)
        if retention_days is None:
            continue  # explicit "keep forever"
        age_days = (datetime.now(timezone.utc) - job["created_at"]).days
        if age_days <= retention_days:
            continue
        try:
            storage_delete(job["audio_path"])
        except Exception as e:
            print(f"Retention cleanup: failed to delete audio for job {job['id']}: {e}")
            continue
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE jobs SET audio_path=NULL WHERE id=%s", (job["id"],))


def run_retention_cleanup_loop():
    while True:
        try:
            cleanup_expired_audio()
        except Exception as e:
            print(f"Retention cleanup loop failed: {e}")
        time.sleep(24 * 60 * 60)


# ---------------------------------------------------------------------------
# Docx generation
# ---------------------------------------------------------------------------

TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "Transcript.dotm")
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_ABBREV_RE = re.compile(r"\b(Mr|Mrs|Ms|Dr|Jr|Sr|vs|etc|No|St|[ap]\.m)\.  ", re.IGNORECASE)

def _open_dotm():
    with open(TEMPLATE_PATH, "rb") as f:
        data = f.read()
    inp = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for item in inp.infolist():
            content = inp.read(item.filename)
            if item.filename == "[Content_Types].xml":
                content = content.replace(
                    b"application/vnd.ms-word.template.macroEnabledTemplate.main+xml",
                    b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                )
            out.writestr(item, content)
    buf.seek(0)
    return Document(buf)

def _normalize(text):
    # Two spaces after a sentence end, placed after a closing quote ('."  ' and '?"  ')
    text = re.sub(r'([.?!]["”]?) +', r"\1  ", text)  # spaces only: a "\n" (Shift+Enter) stays a line break
    text = _ABBREV_RE.sub(r"\1. ", text)
    return text.rstrip()

def _compute_roles(blocks):
    qa_on, next_role, roles = False, "Q", []
    for b in blocks:
        if b.get("type") == "utterance":
            marked = bool(b.get("qa"))
            if marked and not qa_on:
                next_role = "Q"
            qa_on = marked
            if qa_on:
                r = next_role
                next_role = "A" if r == "Q" else "Q"
                roles.append(r)
            else:
                roles.append("")
        else:
            roles.append("")
    return roles

def _add_para(doc, text=""):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    pf.line_spacing = 1.9
    pf.space_before = Pt(0)
    pf.space_after = Pt(0)
    if text:
        run = p.add_run(text)
        run.font.name = "Courier New"
        run.font.size = Pt(12)
    return p

def _preamble_line(info):
    """The template's "(Volume X, XXday, XX, XX, XXXX, X:XX a.m.)" line from the transcript
    info: "(Volume 1, Monday, March 15, 2021, 9:36 a.m.)". Unspecified parts are left out;
    None if nothing is known, so the placeholder stays for filling in by hand."""
    info = info or {}
    parts = []
    if info.get("volume"):
        parts.append(f"Volume {info['volume']}")
    try:
        d = datetime.strptime(info.get("date") or "", "%Y-%m-%d")
        parts.append(f"{d:%A}, {d:%B} {d.day}, {d.year}")
    except ValueError:
        pass
    try:
        parts.append(_clock(datetime.strptime(info.get("time") or "", "%H:%M")))
    except ValueError:
        pass
    return f"({', '.join(parts)})" if parts else None


# Utterances become paragraphs: each "\n" (Shift+Enter on the Review page) starts a new
# one, and a long stretch is split further, only at a sentence end, aiming for paragraphs
# of about PARAGRAPH_LINES lines. Up to MAX_PARAGRAPH_LINES stays whole, and a split never
# leaves fewer than MIN_FINAL_PARAGRAPH_LINES behind, so 7 lines stay one paragraph and
# 8 become about 5 + 3. Lines are counted by simulating Word's wrapping, which is exact
# in a monospaced font (checked against Word on full transcripts).
# The template's 6" text width holds 60 characters of 12pt Courier New, but Word wraps a
# word that would end exactly at the margin.
LINE_CHARS = 59
TAB_CHARS = 5    # the template's 0.5" default tab stops
PARAGRAPH_LINES = 5
MAX_PARAGRAPH_LINES = 7
MIN_FINAL_PARAGRAPH_LINES = 3
# A sentence end, after _normalize: it puts two spaces after ". ? !" (and a closing quote),
# but one after abbreviations like "Mr." and "p.m.". Never a "--" or mid-sentence.
_SENTENCE_BREAK = re.compile(r'[.?!]["”]?  ')


def _line_count(prefix, text):
    """How many lines Word wraps text to after prefix (whose tabs advance to the next tab stop)."""
    col = 0
    for ch in prefix:
        col = (col // TAB_CHARS + 1) * TAB_CHARS if ch == "\t" else col + 1
    lines = 1
    for token in re.findall(r"[^ ]+ *", text):
        if col > 0 and col + len(token.rstrip(" ")) > LINE_CHARS:
            lines += 1
            col = 0
        col += len(token)  # trailing spaces may run past the margin, as in Word
    return lines


def _utterance_paragraphs(prefix, text):
    """An utterance as paragraph strings; continuation paragraphs start with a tab."""
    paragraphs = []
    for chunk in (c.strip() for c in text.split("\n")):
        if chunk:
            paragraphs += _split_at_sentences(prefix, chunk)
            prefix = "\t"
    return paragraphs or [prefix]


def _split_at_sentences(prefix, text):
    paragraphs = []
    while _line_count(prefix, text) > MAX_PARAGRAPH_LINES:
        best = None  # (distance from PARAGRAPH_LINES, head, rest)
        for m in _SENTENCE_BREAK.finditer(text):
            head, rest = text[:m.end()].rstrip(), text[m.end():]
            head_lines = _line_count(prefix, head)
            if head_lines > MAX_PARAGRAPH_LINES or _line_count("\t", rest) < MIN_FINAL_PARAGRAPH_LINES:
                break
            if best is None or abs(head_lines - PARAGRAPH_LINES) < best[0]:
                best = (abs(head_lines - PARAGRAPH_LINES), head, rest)
        if best is None:
            break  # no sentence end to split at: keep it whole rather than cut mid-sentence
        paragraphs.append(prefix + best[1])
        prefix, text = "\t", best[2]
    return paragraphs + [prefix + text]


def _clock(t):
    return f"{t.hour % 12 or 12}:{t:%M} {'a.m.' if t.hour < 12 else 'p.m.'}"


def _closing_lines(blocks, info, segment_map):
    """The closing lines: "(Conclusion of Grand Jury proceedings," / "Volume 1, 10-8-26 at
    12:20 p.m.)". The end time is the real clock time of the last utterance, known for TRM
    recordings (segment_map). Unknown parts are left out; with none known it's one line,
    "(Conclusion of Grand Jury proceedings.)"."""
    info = info or {}
    kind = "Grand Jury proceedings" if info.get("type") == "grand_jury" else "proceedings"
    try:
        d = datetime.strptime(info.get("date") or "", "%Y-%m-%d")
        date = f"{d.month}-{d.day}-{d:%y}"
    except ValueError:
        date = None
    time = None
    end_ms = max((b.get("end_ms") or 0 for b in blocks if b.get("type", "utterance") == "utterance"), default=0)
    if segment_map and end_ms:
        seg = next((s for s in segment_map if end_ms <= s["end_ms"]), segment_map[-1])
        # local_start_ms is local wall-clock time stored as if it were UTC
        time = _clock(datetime.fromtimestamp((seg["local_start_ms"] + end_ms - seg["start_ms"]) / 1000, timezone.utc))
    when = " at ".join(p for p in (date, time) if p)
    details = ", ".join(p for p in (f"Volume {info['volume']}" if info.get("volume") else None, when) if p)
    if not details:
        return [f"(Conclusion of {kind}.)"]
    return [f"(Conclusion of {kind},", f"{details})"]


def generate_docx(blocks, info=None, segment_map=None):
    doc = _open_dotm()

    # Keep first 4 preamble paragraphs, drop the rest
    body = doc.element.body
    paras = body.findall(f"{{{_W_NS}}}p")
    for p in paras[4:]:
        body.remove(p)

    def set_text(p, text):
        # Keep the first run's formatting; template text may be split across runs
        p.runs[0].text = text
        for run in p.runs[1:]:
            run._r.getparent().remove(run._r)

    preamble = _preamble_line(info)
    grand_jury = (info or {}).get("type") == "grand_jury"
    gj_number = (info or {}).get("gj_number")
    grand_jury_line = f"held before Grand Jury No. {gj_number}:)" if gj_number else "held before Grand Jury:)"
    for p in doc.paragraphs[:4]:
        if not p.runs:
            continue
        if preamble and p.text.startswith("(Volume"):
            set_text(p, preamble)
        elif grand_jury and p.text.strip() == "held in open court:)":
            set_text(p, grand_jury_line)

    roles = _compute_roles(blocks)
    prev_role = ""

    for i, block in enumerate(blocks):
        btype = block.get("type", "utterance")
        role = roles[i]

        if btype == "utterance":
            text = _normalize(block.get("text", ""))
            if role == "Q" and prev_role == "":
                _add_para(doc, f"BY {block['speaker']}:")
            prefix = f"\t{role}\t" if role else f"\t\t{block['speaker']}:  "
            for para in _utterance_paragraphs(prefix, text):
                _add_para(doc, para)
            prev_role = role
            continue

        # Meta blocks always break the Q/A "BY" header chain
        prev_role = ""

        lines = block.get("text", "").split("\n")

        if btype in ("witness_sworn", "witness_sworn_gj"):
            # First line is the witness name (centered, underlined, italic); the rest is body text
            p = _add_para(doc)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = p.add_run(lines[0])
            run.font.name = "Courier New"
            run.font.size = Pt(12)
            run.underline = True
            run.italic = True
            for line in lines[1:]:
                _add_para(doc, line)

        elif btype == "header":
            for line in lines:
                if not line:
                    continue
                p = _add_para(doc)
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                run = p.add_run(line)
                run.font.name = "Courier New"
                run.font.size = Pt(12)
                run.underline = True
                run.bold = True

        elif btype in ("pause_in_proceedings", "recess_taken", "whispered_discussion", "exhibit_received"):
            for line in lines:
                p = _add_para(doc, line)
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER

    for line in ["* * *", *_closing_lines(blocks, info, segment_map)]:
        _add_para(doc, line).alignment = WD_ALIGN_PARAGRAPH.CENTER

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.post("/jobs")
async def create_job(files: List[UploadFile] = File(...), word_boost: str = Form(default=""), user: str = Depends(require_auth)):
    if not terms_accepted(user):
        raise HTTPException(status_code=403, detail="Please accept the Terms of Service to continue.")
    if db_get_credits(user) <= 0:
        raise HTTPException(status_code=402, detail="No credits remaining. Please purchase more to continue.")

    audio_files = [f for f in files if not f.filename.lower().endswith('.trs')]
    if not audio_files:
        raise HTTPException(status_code=400, detail="No audio files provided.")

    free_bytes = shutil.disk_usage(UPLOAD_DIR).free
    if free_bytes < 150 * 1024 * 1024:
        raise HTTPException(status_code=507, detail="Server storage is full — contact administrator.")

    job_id = str(uuid.uuid4())

    needs_ffmpeg = len(audio_files) > 1 or any(f.filename.lower().endswith('.trm') for f in audio_files)

    try:
        if needs_ffmpeg:
            file_data = []
            for i, f in enumerate(audio_files):
                content = await f.read()
                ext = os.path.splitext(f.filename)[1]
                temp_path = os.path.join(UPLOAD_DIR, f"{job_id}_{i}{ext}")
                with open(temp_path, "wb") as fp:
                    fp.write(content)
                ts = read_tutc_timestamp(content[:512])
                local_ms = read_tloc_local_ms(content[:512])
                file_data.append((ts if ts is not None else float('inf'), local_ms, f.filename, temp_path))

            file_data.sort(key=lambda x: (x[0], x[2]))
            sorted_paths = [d[3] for d in file_data]

            audio_path = os.path.join(UPLOAD_DIR, f"{job_id}.mp3")
            channel_mix = await asyncio.to_thread(merge_audio_files, sorted_paths, audio_path)
            segment_map = await asyncio.to_thread(build_segment_map, file_data)

            for p in sorted_paths:
                if os.path.exists(p):
                    os.remove(p)

            filename = extract_case_name(file_data[0][2])
        else:
            f = audio_files[0]
            content = await f.read()
            ext = os.path.splitext(f.filename)[1]
            audio_path = os.path.join(UPLOAD_DIR, f"{job_id}{ext}")
            with open(audio_path, "wb") as fp:
                fp.write(content)
            filename = f.filename
            segment_map = channel_mix = None
    except OSError as e:
        if e.errno == errno.ENOSPC:
            raise HTTPException(status_code=507, detail="Server storage is full — contact administrator.")
        raise

    # Credits must cover the whole recording, not just be above zero
    credits_ms = db_get_credits(user)
    audio_ms = await asyncio.to_thread(audio_duration_ms, audio_path)
    if audio_ms > credits_ms:
        os.remove(audio_path)
        raise HTTPException(status_code=402, detail=(
            f"This recording is {format_duration(audio_ms, round_up=True)} long, but you have "
            f"{format_duration(credits_ms)} of credit left. Please purchase more to continue."))

    storage_key = f"{user}/{job_id}{os.path.splitext(audio_path)[1]}"
    db_create_job(job_id, filename, None, user)
    if segment_map or channel_mix:
        db_update_audio_meta(job_id, segment_map, channel_mix)

    boost_words = [w.strip() for w in word_boost.splitlines() if w.strip()]

    threading.Thread(
        target=run_transcription,
        args=(job_id, audio_path, storage_key, user, boost_words),
        daemon=True
    ).start()

    return {"job_id": job_id, "status": "pending"}


def get_owned_job(job_id: str, user: str) -> dict:
    """The job, if it belongs to the signed-in user. Someone else's job is reported as
    not found rather than forbidden, so job IDs can't be probed."""
    job = db_get_job(job_id)
    if not job or job.get("user_id") != user:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.get("/jobs/{job_id}")
def get_job(job_id: str, user: str = Depends(require_auth)):
    failed = failed_jobs.get(job_id)
    if failed and failed["user_id"] == user:  # a job that failed and was deleted (see fail_job)
        return {"id": job_id, "status": "error", "error": failed["error"]}
    job = get_owned_job(job_id, user)
    job["blocks"] = job.pop("utterances")
    return job


@app.get("/jobs")
def get_all_jobs(user: str = Depends(require_auth)):
    return db_get_all_jobs(user)


# Transcript info filled in on the Review page; blank fields are stored as null (unspecified)
JOB_INFO_FIELDS = ("date", "time", "type", "county", "case_number", "volume", "gj_number")
JOB_TYPES = ("court_proceeding", "grand_jury", "interview")


@app.delete("/jobs/{job_id}")
def delete_job(job_id: str, user: str = Depends(require_auth)):
    """Deletes a job and its stored audio. Not while it's still being transcribed."""
    job = get_owned_job(job_id, user)
    if job.get("status") in ("pending", "transcribing"):
        raise HTTPException(status_code=409, detail="This transcription is still in progress.")
    if job.get("audio_path"):
        try:
            storage_delete(job["audio_path"])
        except Exception as e:  # the job goes either way; at worst the audio file is left over
            print(f"Delete job {job_id}: failed to delete audio: {e}")
    db_delete_job(job_id)
    return {"ok": True}


@app.patch("/jobs/{job_id}")
def update_job(job_id: str, body: dict, user: str = Depends(require_auth)):
    """Renames a job ({"filename"}) and/or saves its transcript info ({"info"})."""
    get_owned_job(job_id, user)
    result = {"ok": True}
    if "filename" in body:
        filename = (body.get("filename") or "").strip()[:200]
        if not filename:
            raise HTTPException(status_code=400, detail="Name can't be empty")
        db_update_filename(job_id, filename)
        result["filename"] = filename
    if "info" in body:
        raw = body.get("info") or {}
        info = {k: (str(raw[k]).strip()[:100] or None) if raw.get(k) is not None else None for k in JOB_INFO_FIELDS}
        if info["type"] not in (None, *JOB_TYPES):
            raise HTTPException(status_code=400, detail="Unknown transcript type")
        db_update_info(job_id, info)
        result["info"] = info
    return result


@app.put("/jobs/{job_id}/blocks")
def update_blocks(job_id: str, body: dict, user: str = Depends(require_auth)):
    get_owned_job(job_id, user)
    version = db_update_blocks(job_id, body["blocks"], body.get("version"))
    if version is None:
        raise HTTPException(status_code=409, detail="The transcript was changed elsewhere. Reload to get the latest version.")
    return {"ok": True, "version": version}


@app.get("/jobs/{job_id}/docx")
def get_docx(job_id: str, user: str = Depends(require_auth)):
    job = get_owned_job(job_id, user)
    blocks = job.get("utterances") or []
    # Strip only an audio extension: a renamed job like "Smith v. Jones" keeps its period
    base = re.sub(r"\.(mp3|wav|m4a|mp4|aac|flac|ogg|wma|trm)$", "", job.get("filename") or "transcript", flags=re.I)
    buf = generate_docx(blocks, job.get("info"), job.get("segment_map"))
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{base}_transcript.docx"'},
    )


@app.get("/jobs/{job_id}/audio-available")
def audio_available(job_id: str, user: str = Depends(require_auth)):
    job = get_owned_job(job_id, user)
    if not job["audio_path"]:
        return {"available": False, "url": None}
    return {"available": True, "url": storage_sign_url(job["audio_path"], AUDIO_URL_TTL_SECONDS)}


@app.post("/postprocess/{rule}")
def run_optional_postprocessing(rule: str, body: dict, user: str = Depends(require_auth)):
    """Optional post-processing: applies one rule to the blocks sent and returns them
    unsaved, so the Review page can apply the result as an ordinary, undoable edit."""
    if rule not in OPTIONAL_RULES:
        raise HTTPException(status_code=404, detail="Unknown post-processing rule")
    rules = [OPTIONAL_RULES[rule]]
    blocks = body.get("blocks") or []
    changed = sum(1 for b in blocks if b.get("type", "utterance") == "utterance"
                  and postprocess_text(b.get("text", ""), rules) != b.get("text", ""))
    return {"blocks": postprocess_blocks(blocks, rules), "changed": changed}


@app.get("/credits")
def get_credits(user: str = Depends(require_auth)):
    ms = db_get_credits(user)
    return {"credits_ms": ms, "credits_hours": round(ms / 3_600_000, 2)}


@app.get("/settings")
def get_settings(user: str = Depends(require_auth)):
    return db_get_settings(user)


@app.put("/settings")
def update_settings(body: dict, user: str = Depends(require_auth)):
    body.pop("terms_accepted", None)  # only POST /terms/accept records acceptance
    return db_update_settings(user, body)


def terms_accepted(user_id: str) -> bool:
    accepted = db_get_settings(user_id).get("terms_accepted") or {}
    return accepted.get("version") == TERMS_VERSION


@app.get("/local-audio/{key:path}")
def get_local_audio(key: str, expires: int, sig: str):
    """Serves audio from the local storage folder (development only), like an S3 presigned link."""
    if s3 or expires < time.time() or not hmac.compare_digest(sig, _local_signature(key, expires)):
        raise HTTPException(status_code=403, detail="Link expired or invalid")
    if not os.path.exists(_local_path(key)):
        raise HTTPException(status_code=404, detail="Audio not found")
    return FileResponse(_local_path(key))


@app.get("/terms", response_class=HTMLResponse)
def get_terms():
    with open(TERMS_PATH, encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/terms/status")
def get_terms_status(user: str = Depends(require_auth)):
    return {"version": TERMS_VERSION, "accepted": terms_accepted(user)}


@app.post("/terms/accept")
def accept_terms(body: dict, request: Request, user: str = Depends(require_auth)):
    if body.get("version") != TERMS_VERSION:
        raise HTTPException(status_code=409, detail="The Terms of Service have changed. Please reload and review them again.")
    db_update_settings(user, {"terms_accepted": {
        "version": TERMS_VERSION,
        "accepted_at": datetime.now(timezone.utc).isoformat(),
        "ip": request.client.host if request.client else None,
        "user_agent": request.headers.get("user-agent"),
    }})
    return {"version": TERMS_VERSION, "accepted": True}


@app.post("/billing/checkout")
async def create_checkout(body: dict, user: str = Depends(require_auth)):
    pack = CREDIT_PACKS.get(body.get("pack"))
    if not pack:
        raise HTTPException(status_code=400, detail="Invalid pack")
    app_url = os.getenv("APP_URL", "http://localhost:5173")
    session = stripe.checkout.Session.create(
        payment_method_types=["card"],
        line_items=[{
            "price_data": {
                "currency": "usd",
                "product_data": {"name": f"Court Record Pro — {pack['label']} transcription credit"},
                "unit_amount": pack["price_cents"],
            },
            "quantity": 1,
        }],
        mode="payment",
        success_url=f"{app_url}/?payment=success",
        cancel_url=f"{app_url}/?payment=cancelled",
        client_reference_id=user,
        metadata={"user_id": user, "credits_ms": str(int(pack["hours"] * 3_600_000))},
    )
    return {"url": session.url}


@app.post("/billing/webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig = request.headers.get("stripe-signature")
    try:
        event = stripe.Webhook.construct_event(
            payload, sig, os.getenv("STRIPE_WEBHOOK_SECRET")
        )
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid webhook signature")
    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        user_id = session["metadata"]["user_id"]
        credits_ms = int(session["metadata"]["credits_ms"])
        db_add_credits(user_id, credits_ms)
    return {"ok": True}

# ---------------------------------------------------------------------------
# Transcription
# ---------------------------------------------------------------------------

# AssemblyAI's prompt asks for verbatim speech, keeping the short responses it otherwise drops
# ("mm-hmm", "yeah"), each as its own speaker turn. Measured on a proofread grand jury transcript,
# it caught 15-16 of 55 mm-hmms instead of 6, with no loss elsewhere. A prompt can't be combined
# with word_boost, so the user's vocabulary goes into the prompt instead.
VERBATIM_PROMPT = (
    "Verbatim transcript of a legal proceeding, such as a court hearing, grand jury session or "
    "interview, with several speakers. Transcribe every word exactly as spoken, including short "
    "responses such as mm-hmm, uh-huh, yeah, okay and no, each as its own speaker turn when a "
    "different person says it, even when it overlaps or briefly interrupts the other speaker. "
    "Keep repetitions and false starts."
)
PROMPT_VOCABULARY_LIMIT = 200  # words and phrases from the user's vocabulary


def transcription_prompt(vocabulary: list) -> str:
    terms = [t for t in dict.fromkeys(vocabulary) if t][:PROMPT_VOCABULARY_LIMIT]
    if not terms:
        return VERBATIM_PROMPT
    return VERBATIM_PROMPT + " Words and names that may come up: " + ", ".join(terms) + "."


# Failed jobs aren't kept: fail_job deletes the job and any audio already stored, and holds the
# error here (in memory, so lost on restart) for the upload page's polling to show.
failed_jobs: dict = {}


def fail_job(job_id: str, user_id: str, message: str, storage_key: str = None):
    failed_jobs[job_id] = {"user_id": user_id, "error": message}
    if storage_key:
        try:
            storage_delete(storage_key)
        except Exception as e:
            print(f"Failed job {job_id}: couldn't delete stored audio: {e}")
    db_delete_job(job_id)


def run_transcription(job_id: str, audio_path: str, storage_key: str, user_id: str, boost_words: list = []):
    try:
        size = os.path.getsize(audio_path)
        if size > STORAGE_MAX_BYTES:
            raise RuntimeError(f"the audio is {size / 1e6:.0f} MB after processing, over the "
                               f"{STORAGE_MAX_BYTES / 1e6:.0f} MB storage limit")
        with_upload_retries(storage_upload, storage_key, audio_path)
        db_update_audio_path(job_id, storage_key)
    except Exception as e:
        fail_job(job_id, user_id, f"Audio upload failed: {e}")
        if os.path.exists(audio_path):
            os.remove(audio_path)
        return

    transcript = None
    try:
        db_update_status(job_id, "transcribing")

        config = aai.TranscriptionConfig(
            speaker_labels=True,
            speech_models=["universal-3-5-pro", "universal-3-pro", "universal-2"],
            prompt=transcription_prompt(boost_words),
        )
        transcriber = aai.Transcriber()
        audio_url = with_upload_retries(transcriber.upload_file, audio_path)
        transcript = transcriber.transcribe(audio_url, config=config)

        if transcript.status == aai.TranscriptStatus.error:
            raise RuntimeError(transcript.error)

        # Speakers are identified by speaker_id; "speaker" is only the display name and may repeat
        speaker_ids = {label: str(uuid.uuid4()) for label in {u.speaker for u in transcript.utterances}}
        # AssemblyAI labels speakers A, B, C...; we number them in order of first appearance
        speaker_numbers = {}
        for u in transcript.utterances:
            speaker_numbers.setdefault(u.speaker, len(speaker_numbers) + 1)
        blocks = [
            {
                "type": "utterance",
                "speaker_id": speaker_ids[u.speaker],
                "speaker": f"SPEAKER {speaker_numbers[u.speaker]}",
                "text": u.text,
                "start_ms": u.start,
                "end_ms": u.end
            }
            for u in transcript.utterances
        ]

        duration_ms = int(transcript.audio_duration * 1000)
        db_update_done(job_id, postprocess_blocks(blocks), blocks, duration_ms)
        db_deduct_credits(user_id, duration_ms)

    except Exception as e:
        fail_job(job_id, user_id, str(e), storage_key)
    finally:
        if os.path.exists(audio_path):
            os.remove(audio_path)
        # Nothing stays at AssemblyAI: the result is saved here, and deleting the transcript also
        # deletes the audio uploaded for it (per AssemblyAI's docs), whether it worked or failed
        if transcript is not None and transcript.id:
            try:
                aai.Transcript.delete_by_id(transcript.id)
            except Exception as e:
                print(f"Job {job_id}: couldn't delete AssemblyAI transcript {transcript.id}: {e}")

FRONTEND_DIST = os.path.join(os.path.dirname(__file__), "frontend", "dist")
UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

app.mount("/assets", StaticFiles(directory=os.path.join(FRONTEND_DIST, "assets")), name="assets")

@app.get("/")
async def serve_root():
    with open(os.path.join(FRONTEND_DIST, "index.html")) as f:
        return HTMLResponse(f.read())

@app.get("/{full_path:path}", response_class=HTMLResponse)
async def serve_frontend(full_path: str):
    with open(os.path.join(FRONTEND_DIST, "index.html")) as f:
        return HTMLResponse(f.read())