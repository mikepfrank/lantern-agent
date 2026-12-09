"""One supervised OpenAI image per generation, with room-bound storage and UTC accounting."""

import base64
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys

from .attachments import parse_image
from .coding_tools import DEFAULT_SOCKET
from .image_sources import normalize_image


MODEL = "gpt-image-2.6-sunburst"
MAX_PROMPT_CHARS = 4000
DEADLINE_SECONDS = 180
_MAX_REPLY = 8 * 1024 * 1024
_MICRO_USD = 1_000_000
# USD per million tokens, equivalently microdollars per token. This tool sends
# text only. Source: https://developers.openai.com/api/docs/models/gpt-image-2.6-sunburst
_TEXT_RATE = 5
_IMAGE_RATE = 30
# OpenAI's calculator estimates 1,449 image tokens ($0.04347) for this size
# and quality. Hold extra headroom until the Images API returns measured usage.
_OUTPUT_HOLD = 100_000
_AMBIGUOUS = "OpenAI may have processed this generation. The reservation is held; this call will not be sent again."


def image_generation_limit():
    try:
        limit = Decimal(os.environ.get("LANTERN_IMAGE_DAILY_USD", "0"))
        if not limit.is_finite() or not 0 <= limit <= 1_000_000:
            raise ValueError
        return limit
    except (ValueError, InvalidOperation):
        raise ValueError("LANTERN_IMAGE_DAILY_USD must be a finite nonnegative amount up to 1000000 USD.") from None


def _usd(micros):
    return str(Decimal(micros).scaleb(-6))


@contextmanager
def _db(state):
    directory = Path(state) / "image-generation"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "images.sqlite"
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS generations (
            image_id TEXT PRIMARY KEY, thread TEXT NOT NULL, call_id TEXT NOT NULL, digest TEXT NOT NULL,
            day TEXT NOT NULL, reserved INTEGER NOT NULL, cost INTEGER, input_tokens INTEGER, output_tokens INTEGER,
            status TEXT NOT NULL, error TEXT, image BLOB, UNIQUE(thread, call_id))""")
        db.execute("CREATE INDEX IF NOT EXISTS generation_day ON generations(day)")
        yield db


def _today():
    return datetime.now(timezone.utc).date().isoformat()


def _totals(db, day):
    return db.execute("""SELECT COALESCE(SUM(cost),0),
        COALESCE(SUM(CASE WHEN cost IS NULL THEN reserved ELSE 0 END),0)
        FROM generations WHERE day=?""", (day,)).fetchone()


def image_generation_status(state, daily_limit):
    day = _today()
    with _db(state) as db:
        estimated, held = _totals(db, day)
    available = max(Decimal(0), daily_limit - Decimal(estimated + held).scaleb(-6))
    return {"day_utc": day, "model": MODEL, "limit_usd": str(daily_limit),
            "estimated_usd": _usd(estimated), "held_usd": _usd(held), "available_usd": str(available)}


def _admit(state, thread, call_id, encoded_prompt, limit):
    digest = hashlib.sha256(encoded_prompt).hexdigest()
    with _db(state) as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT image_id,digest,status,error FROM generations WHERE thread=? AND call_id=?",
                         (thread, call_id)).fetchone()
        if old is not None:
            if old["digest"] != digest:
                raise ValueError("This generation call ID was already used with a different prompt.")
            if old["status"] == "pending":
                raise ValueError("This generation has already been dispatched. A duplicate request was withheld.")
            if old["error"]:
                raise ValueError(old["error"])
            return old["image_id"], False
        day = _today()
        hold = _OUTPUT_HOLD + (len(encoded_prompt) + 128) * _TEXT_RATE
        used = sum(_totals(db, day))
        if used + hold > int(limit * _MICRO_USD):
            raise ValueError(f"This generation needs a ${_usd(hold)} reservation from the UTC image allowance.")
        image_id = "img_" + secrets.token_hex(8)
        db.execute("""INSERT INTO generations(image_id,thread,call_id,digest,day,reserved,status)
                      VALUES(?,?,?,?,?,?,'pending')""", (image_id, thread, call_id, digest, day, hold))
        return image_id, True


class _APIError(ValueError):
    def __init__(self, message, *, rejected=False):
        super().__init__(message)
        self.rejected = rejected


def _http_child():
    """The parent enforces the wall deadline. No redirects, proxies or model-selected endpoint."""
    try:
        key, prompt = json.load(sys.stdin.buffer)
        body = json.dumps({"model": MODEL, "prompt": prompt, "n": 1, "size": "1024x1024",
                           "quality": "medium", "output_format": "png"}).encode()
        with closing(http.client.HTTPSConnection("api.openai.com", timeout=DEADLINE_SECONDS)) as conn:
            conn.request("POST", "/v1/images/generations", body=body,
                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
            with conn.getresponse() as response:
                if response.status != 200:
                    # Secrets, prompts and provider-supplied error text never reach tool results.
                    code = str(response.status)
                    if response.status == 400:
                        try:
                            error = json.loads(response.read(4097)).get("error", {})
                            if isinstance(error, dict) and error.get("code") == "moderation_blocked":
                                code = "moderation_blocked"
                        except (ValueError, AttributeError, RecursionError):
                            pass
                    sys.stderr.write(code)
                    return 1
                raw = response.read(_MAX_REPLY + 1)
                if len(raw) > _MAX_REPLY:
                    return 1
                sys.stdout.buffer.write(raw)
    except (UnicodeError, OSError, ValueError, http.client.HTTPException):
        return 1
    return 0


def _request(key, prompt):
    runner = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from lantern.image_generation import _http_child; sys.exit(_http_child())")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    try:
        response = subprocess.run([sys.executable, "-I", "-c", runner, str(Path(__file__).resolve().parent.parent)],
                                  input=json.dumps([key, prompt]).encode(), env=env,
                                  capture_output=True, timeout=DEADLINE_SECONDS)
    except subprocess.TimeoutExpired:
        raise _APIError("The image generation deadline expired. " + _AMBIGUOUS) from None
    except OSError:
        raise _APIError("The image request process could not start.", rejected=True) from None
    if response.returncode:
        code = response.stderr.decode("ascii", errors="replace")
        if code == "moderation_blocked":
            # OpenAI can block a completed output as well as an input. HTTP 400
            # supplies no token receipt for either stage.
            raise _APIError("OpenAI's content policy blocked this image. Its charge is unknown, so the image "
                            "reservation is held. This call will not be sent again.")
        if code in ("401", "403", "404", "429"):
            raise _APIError(f"OpenAI rejected the image request (HTTP {code}). Check model access and quota.",
                            rejected=True)
        prefix = f"OpenAI returned HTTP {code}. " if re.fullmatch("[1-5][0-9]{2}", code) else ""
        raise _APIError(prefix + _AMBIGUOUS)
    try:
        payload = json.loads(response.stdout)
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (ValueError, RecursionError):
        raise _APIError("Invalid image API response. " + _AMBIGUOUS) from None


def _usage(payload):
    usage = payload.get("usage")
    if isinstance(usage, dict):
        tokens = (usage.get("input_tokens"), usage.get("output_tokens"))
        if all(type(v) is int and 0 <= v < 10_000_000 for v in tokens) and tokens[1] > 0:
            return tokens[0] * _TEXT_RATE + tokens[1] * _IMAGE_RATE, *tokens
    return None, None, None


def _save_response(state, image_id, payload):
    price, inputs, outputs = _usage(payload)
    try:
        data = payload.get("data")
        if not isinstance(data, list) or len(data) != 1:
            raise ValueError
        encoded = data[0]["b64_json"]
        if not isinstance(encoded, str) or not 0 < len(encoded) <= _MAX_REPLY:
            raise ValueError
        raw = base64.b64decode(encoded, validate=True)
        if not raw:
            raise ValueError
        error = None
    except (ValueError, KeyError, TypeError):
        raw, error = None, "OpenAI returned an incomplete image. See the image budget for the charge or outstanding hold."
    with _db(state) as db:
        db.execute("""UPDATE generations SET status=?,error=?,image=?,cost=?,input_tokens=?,output_tokens=?
                      WHERE image_id=?""", ("failed" if error else "received", error, raw, price, inputs,
                                             outputs, image_id))
    if error:
        raise ValueError(error)


def load_generated_image(state, thread, image_id, *, socket_path=DEFAULT_SOCKET):
    if not isinstance(image_id, str) or not re.fullmatch(r"img_[0-9a-f]{16}", image_id):
        raise ValueError("Use the image_id returned by generate_image.")
    with _db(state) as db:
        row = db.execute("SELECT image,status FROM generations WHERE thread=? AND image_id=?",
                         (thread, image_id)).fetchone()
    if row is None or row["status"] not in ("received", "ready"):
        raise ValueError("This room has no available generated image with that ID.")
    if row["status"] == "ready":
        return parse_image({"mime_type": "image/png", "data": base64.b64encode(row["image"]).decode("ascii")})
    # Commit the paid source before normalization so a broker outage can be
    # recovered through this image ID without submitting another paid generation.
    image = normalize_image(row["image"], socket_path=socket_path)
    with _db(state) as db:
        db.execute("UPDATE generations SET image=?,status='ready' WHERE image_id=? AND status='received'",
                   (image.data, image_id))
    return image


def generate_image(state, thread, call_id, arguments, *, daily_limit, socket_path=DEFAULT_SOCKET):
    if not isinstance(arguments, dict) or set(arguments) != {"prompt"}:
        return {"error": "Supply one image prompt."}
    prompt = arguments["prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS:
        return {"error": f"Use a nonempty image prompt of at most {MAX_PROMPT_CHARS} characters."}
    if not thread or not call_id:
        return {"error": "A bound room and tool call are required for image generation."}
    key = os.environ.get("OPENAI_API_KEY")
    if not key or not daily_limit.is_finite() or daily_limit <= 0:
        return {"error": "OpenAI image generation is disabled. Check the image allowance and worker credential."}
    try:
        encoded = prompt.encode("utf-8")
    except UnicodeEncodeError:
        return {"error": "The image prompt must be valid UTF-8 text."}
    try:
        image_id, dispatch = _admit(state, thread, call_id, encoded, daily_limit)
        if dispatch:
            try:
                payload = _request(key, prompt)
            except _APIError as exc:
                with _db(state) as db:
                    db.execute("UPDATE generations SET status='failed',error=?,cost=? WHERE image_id=?",
                               (str(exc), 0 if exc.rejected else None, image_id))
                raise
            _save_response(state, image_id, payload)
        try:
            image = load_generated_image(state, thread, image_id, socket_path=socket_path)
        except (OSError, ValueError):
            return {"image_id": image_id, "model": MODEL, "error": "The generated source was saved, but preparing "
                    "its chat image failed. Retry sharing this image_id without generating it again."}
        with _db(state) as db:
            row = db.execute("SELECT cost,reserved FROM generations WHERE image_id=?", (image_id,)).fetchone()
        return {"image_id": image_id, "model": MODEL, "width": image.width, "height": image.height,
                "sha256": image.sha256, "estimated_usd": _usd(row["cost"]) if row["cost"] is not None else None,
                "held_usd": _usd(row["reserved"]) if row["cost"] is None else "0"}
    except (OSError, sqlite3.Error):
        return {"error": "The private image generation store is unavailable. Check its ledger before retrying."}
    except ValueError as exc:
        return {"error": str(exc)}
