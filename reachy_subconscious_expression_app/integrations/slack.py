"""M95 — Slack integration: categorisation event → channel post.

When enabled, each NEW categorised utterance (from the dispatcher) is posted to
a Slack channel as a one-line analysis summary (intent / primitives / intensity /
truncated heard text) plus a deep link back to the WebUI ``/diary``. Utterance
summaries are text only — no gallery GIF. Camera images (detection frames)
post only when guard mode detects an intruder and ``post_detections`` is on.

Config & secret model
---------------------
* **Secrets** (masked, via the M16 credentials family — never echoed):
    - ``SLACK_BOT_TOKEN`` (``xoxb-…``)  — the POSTING token (chat.postMessage +
      files upload). REQUIRED.
    - ``SLACK_APP_TOKEN`` (``xapp-…``)  — STORED for a future socket-mode /
      inbound path. **UNUSED for posting today.** Documented + surfaced so the
      operator can set it now, but it does not affect ``is_configured``.
* **Plain file-backed config** (night_volume.py file>env>defaults pattern,
  atomic writes, ``REACHY_SLACK_*`` env overrides):
    - ``channel_id``        (``SLACK_CHANNEL_ID``)        — REQUIRED to post.
    - ``public_base_url``   (``SLACK_PUBLIC_BASE_URL``)   — for the ``/diary``
      deep link; empty ⇒ link omitted.
    - ``enabled``           (``SLACK_ENABLED``)           — toggle, default OFF.

``is_configured()`` ⇔ bot token AND channel id present. ``is_enabled()`` reads
the toggle. The dispatcher only calls ``on_event`` when BOTH hold, but
``on_event`` re-checks (cheap) so a direct call is also safe.

HTTP
----
Posting uses the CURRENT Slack files-upload flow:
``files.getUploadURLExternal`` → PUT the bytes to the returned URL →
``files.completeUploadExternal`` (which shares the file into the channel and
can carry the message text). Text-only posts use ``chat.postMessage``. All via
stdlib ``urllib`` with a short timeout; EVERY failure is swallowed + logged so
nothing raises into the poller. No new pip dependency.

GIF assembly uses Pillow if importable (lightest available on the Pi), else
falls back to OpenCV, else degrades: <2 frames ⇒ post the single latest still;
no frames ⇒ text-only.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from io import BytesIO
from typing import Any

from ..core import live_contracts
from ..core.credentials import read_env_file
from ..core.state_paths import persistent_path as _persistent_path
from .base import Integration

log = logging.getLogger("integrations.slack")

# --- config file (channel/url/enable) -----------------------------------

CONFIG_FILE = _persistent_path("REACHY_SLACK_CONFIG_FILE", "slack-config.json")

ENV_CHANNEL_ID = "SLACK_CHANNEL_ID"
ENV_BASE_URL = "SLACK_PUBLIC_BASE_URL"
ENV_ENABLED = "SLACK_ENABLED"

# secret keys (managed by the M16 credentials family — read-only here)
KEY_BOT_TOKEN = "SLACK_BOT_TOKEN"
KEY_APP_TOKEN = "SLACK_APP_TOKEN"

ENV_ANIM_FRAMES = "REACHY_SLACK_ANIM_FRAMES"
DEFAULT_ANIM_FRAMES = 8
ENV_HTTP_TIMEOUT = "REACHY_SLACK_HTTP_TIMEOUT_S"
DEFAULT_HTTP_TIMEOUT_S = 8.0

SLACK_API_BASE = "https://slack.com/api"

# How much of the heard text to include before truncating (chars).
HEARD_TEXT_MAX = 280


# --- file-backed config helpers (night_volume.py pattern) ---------------


def _read_config_file() -> dict:
    try:
        if CONFIG_FILE.exists():
            d = json.loads(CONFIG_FILE.read_text())
            if isinstance(d, dict):
                return d
    except Exception:
        log.debug("slack: config file unreadable (non-fatal)", exc_info=True)
    return {}


def _write_config_file(d: dict) -> None:
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(d, indent=2))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, CONFIG_FILE)
    except Exception:
        log.debug("slack: config write failed (non-fatal)", exc_info=True)


def _pick(file_cfg: dict, file_key: str, env_var: str, default):
    """file override > env > default (night_volume precedence)."""
    if file_key in file_cfg and file_cfg[file_key] is not None:
        return file_cfg[file_key]
    env = os.environ.get(env_var)
    return env if env is not None else default


_DETECTION_FILTER_MODES = ("off", "whitelist", "blacklist")
VALID_UNPREFIXED = ("classify", "ignore")
DEFAULT_UNPREFIXED = "classify"
ENV_UNPREFIXED = "REACHY_SLACK_UNPREFIXED"


def config() -> dict:
    """Effective plain config: file > env > defaults. Read per call."""
    f = _read_config_file()
    enabled_raw = _pick(f, "enabled", ENV_ENABLED, "0")
    enabled = str(enabled_raw).strip().lower() not in ("0", "false", "no", "off", "")
    channel_id = str(_pick(f, "channel_id", ENV_CHANNEL_ID, "") or "").strip()
    base_url = str(_pick(f, "public_base_url", ENV_BASE_URL, "") or "").strip()

    # Detection image posting config
    post_detections = bool(f.get("post_detections", False))
    raw_mode = str(f.get("detection_filter_mode") or "off").strip().lower()
    detection_filter_mode = raw_mode if raw_mode in _DETECTION_FILTER_MODES else "off"
    raw_labels = f.get("detection_filter_labels") or []
    detection_filter_labels = (
        [str(l).strip().lower() for l in raw_labels if str(l).strip()]
        if isinstance(raw_labels, list) else []
    )

    raw_unprefixed = str(
        _pick(f, "slack_unprefixed", ENV_UNPREFIXED, DEFAULT_UNPREFIXED) or ""
    ).strip().lower()
    slack_unprefixed = (
        raw_unprefixed if raw_unprefixed in VALID_UNPREFIXED else DEFAULT_UNPREFIXED
    )

    return {
        "enabled": enabled,
        "channel_id": channel_id,
        "public_base_url": base_url,
        "post_detections": post_detections,
        "detection_filter_mode": detection_filter_mode,
        "detection_filter_labels": detection_filter_labels,
        "slack_unprefixed": slack_unprefixed,
    }


def set_config(*, enabled: bool | None = None, channel_id: str | None = None,
               public_base_url: str | None = None,
               post_detections: bool | None = None,
               detection_filter_mode: str | None = None,
               detection_filter_labels: list[str] | None = None,
               slack_unprefixed: str | None = None) -> dict:
    """WebUI write path for the plain (non-secret) config. Merges into the file
    override and returns the effective config."""
    d = _read_config_file()
    if enabled is not None:
        d["enabled"] = bool(enabled)
    if channel_id is not None:
        d["channel_id"] = str(channel_id).strip()
    if public_base_url is not None:
        d["public_base_url"] = str(public_base_url).strip().rstrip("/")
    if post_detections is not None:
        d["post_detections"] = bool(post_detections)
    if detection_filter_mode is not None:
        mode = str(detection_filter_mode).strip().lower()
        d["detection_filter_mode"] = mode if mode in _DETECTION_FILTER_MODES else "off"
    if detection_filter_labels is not None:
        d["detection_filter_labels"] = [
            str(l).strip().lower() for l in detection_filter_labels if str(l).strip()
        ]
    if slack_unprefixed is not None:
        mode = str(slack_unprefixed).strip().lower()
        d["slack_unprefixed"] = mode if mode in VALID_UNPREFIXED else DEFAULT_UNPREFIXED
    _write_config_file(d)
    return config()


# --- secret access (masked) ---------------------------------------------


def _secret(key: str) -> str:
    """Read a secret from process env then the .env file. NEVER returned to the
    browser — callers only ever expose set/length, not the value."""
    val = os.environ.get(key)
    if val:
        return val
    return read_env_file().get(key, "") or ""


def _mask(value: str) -> dict:
    """A leak-proof status descriptor for a secret: set flag + length + last-4
    only (never the full value). last4 is empty for short/unset values."""
    if not value:
        return {"set": False, "length": 0, "last4": ""}
    last4 = value[-4:] if len(value) >= 4 else ""
    return {"set": True, "length": len(value), "last4": last4}


def _anim_frames() -> int:
    raw = os.environ.get(ENV_ANIM_FRAMES)
    if raw is None:
        return DEFAULT_ANIM_FRAMES
    try:
        n = int(raw)
        return n if n > 0 else DEFAULT_ANIM_FRAMES
    except (TypeError, ValueError):
        return DEFAULT_ANIM_FRAMES


def _http_timeout() -> float:
    raw = os.environ.get(ENV_HTTP_TIMEOUT)
    if raw is None:
        return DEFAULT_HTTP_TIMEOUT_S
    try:
        t = float(raw)
        return t if t > 0 else DEFAULT_HTTP_TIMEOUT_S
    except (TypeError, ValueError):
        return DEFAULT_HTTP_TIMEOUT_S


# --- message assembly ----------------------------------------------------


def _truncate(text: str, limit: int = HEARD_TEXT_MAX) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def build_summary(event: dict, *, base_url: str = "") -> str:
    """The one-line analysis summary + deep link posted to the channel.

    Pulls intent / primitives / intensity / truncated heard text out of the
    transcript event and appends ``{base_url}/diary`` when a base URL is set.
    """
    heard = _truncate(str(event.get("text") or ""))
    intent = event.get("intent") or "—"
    prims = event.get("primitives") or []
    if isinstance(prims, (list, tuple)):
        prims_s = ", ".join(str(p) for p in prims) if prims else "—"
    else:
        prims_s = str(prims)
    intensity = event.get("intensity")
    try:
        intensity_s = f"{float(intensity):.2f}" if intensity is not None else "—"
    except (TypeError, ValueError):
        intensity_s = "—"

    lines = [
        f"*Reachy heard:* {heard or '(no text)'}",
        f"• intent: `{intent}`   • intensity: `{intensity_s}`",
        f"• primitives: {prims_s}",
    ]
    if base_url:
        link = f"{base_url.rstrip('/')}/diary"
        lines.append(f"<{link}|View in diary →>")
    return "\n".join(lines)


# --- GIF / still assembly ------------------------------------------------


def _latest_frames(n: int) -> list[bytes]:
    """The last ``n`` guard-gallery frames as JPEG bytes, OLDEST→newest (so an
    assembled GIF plays forward in capture order). Best-effort: [] on any error.
    """
    try:
        from ..guard.gallery import GuardGallery
        gal = GuardGallery()
        entries = gal.list_entries(limit=n)  # newest-first
        entries = list(reversed(entries))    # oldest-first for forward playback
        out: list[bytes] = []
        for meta in entries:
            eid = meta.get("id")
            if not eid:
                continue
            data = gal.read_image(eid)
            if data:
                out.append(data)
        return out
    except Exception:  # noqa: BLE001
        log.debug("slack: frame collection failed (non-fatal)", exc_info=True)
        return []


def assemble_animation(frames: list[bytes]) -> tuple[bytes | None, str]:
    """Assemble an upload payload from JPEG ``frames`` (oldest-first).

    Returns ``(bytes, kind)`` where ``kind`` is:
      * ``"gif"``   — animated GIF from ≥2 frames
      * ``"still"`` — the single latest JPEG (exactly 1 frame, or GIF-encode
        unavailable/failed but we still have a frame)
      * ``"none"``  — no frames ⇒ ``bytes`` is None (caller posts text-only)

    Degrades by available library: Pillow → OpenCV → still. Never raises.
    """
    if not frames:
        return None, "none"
    if len(frames) < 2:
        return frames[-1], "still"

    gif = _gif_via_pillow(frames)
    if gif is not None:
        return gif, "gif"
    gif = _gif_via_cv2(frames)
    if gif is not None:
        return gif, "gif"
    # No GIF encoder available / encode failed — degrade to the latest still.
    log.debug("slack: no GIF encoder available; posting latest still")
    return frames[-1], "still"


def _gif_via_pillow(frames: list[bytes]) -> bytes | None:
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 — Pillow not importable
        return None
    try:
        imgs = []
        for raw in frames:
            im = Image.open(BytesIO(raw)).convert("RGB")
            imgs.append(im)
        if not imgs:
            return None
        buf = BytesIO()
        imgs[0].save(
            buf, format="GIF", save_all=True, append_images=imgs[1:],
            duration=400, loop=0, optimize=False,
        )
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        log.debug("slack: Pillow GIF encode failed (non-fatal)", exc_info=True)
        return None


def _gif_via_cv2(frames: list[bytes]) -> bytes | None:
    """OpenCV has no native GIF writer; we decode here only to confirm the
    frames are valid images, then hand back None so the caller degrades to a
    still. Kept as an explicit, documented fallback rung rather than a silent
    gap — if a future Pi image ships imageio we'd wire a real encoder here."""
    try:
        import cv2  # noqa: F401
        import numpy as np
        # Validate at least the first frame decodes; if not, signal failure.
        arr = np.frombuffer(frames[0], dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return None
    except Exception:  # noqa: BLE001
        return None
    # No GIF encoder in cv2 → let assemble_animation fall through to a still.
    return None


# --- Slack HTTP client (urllib, all failures swallowed) ------------------


class SlackClient:
    """Thin urllib wrapper over the Slack Web API methods we need.

    Construct with a bot token + timeout. Every method returns a small result
    dict and NEVER raises — network/HTTP/JSON errors collapse to
    ``{"ok": False, "error": ...}`` so callers (and the poller) stay safe.

    The ``_urlopen`` indirection is the single network seam tests patch.
    """

    def __init__(self, bot_token: str, *, timeout: float | None = None) -> None:
        self.bot_token = bot_token or ""
        self.timeout = timeout if timeout is not None else _http_timeout()

    # -- low-level request --------------------------------------------------

    def _urlopen(self, req: urllib.request.Request) -> tuple[int, bytes]:
        """Perform the request; return (status, body). Isolated so tests stub a
        fake transport without touching real Slack."""
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.getcode(), resp.read()

    def _api_post(self, method: str, payload: dict, *,
                  as_form: bool = False) -> dict:
        """POST to ``{SLACK_API_BASE}/{method}`` with the bot token; parse the
        JSON body. Best-effort: any failure ⇒ {"ok": False, "error": ...}."""
        url = f"{SLACK_API_BASE}/{method}"
        headers = {"Authorization": f"Bearer {self.bot_token}"}
        if as_form:
            body = urllib.parse.urlencode(payload).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            status, raw = self._urlopen(req)
        except urllib.error.HTTPError as e:  # 4xx/5xx still carry a JSON body
            try:
                return json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                return {"ok": False, "error": f"http_{getattr(e, 'code', '?')}"}
        except Exception as e:  # noqa: BLE001 — URLError, timeout, DNS, …
            return {"ok": False, "error": f"transport_error: {e!r}"}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "bad_json", "status": status}

    # -- public methods -----------------------------------------------------

    def post_message(self, channel: str, text: str) -> dict:
        """chat.postMessage — text only."""
        return self._api_post("chat.postMessage",
                              {"channel": channel, "text": text})

    def upload_file(self, channel: str, *, data: bytes, filename: str,
                    title: str, initial_comment: str) -> dict:
        """Current Slack upload flow: getUploadURLExternal → PUT bytes →
        completeUploadExternal (shares into ``channel`` with the comment).

        Returns the completeUploadExternal result on success, or the first
        failing step's result. Never raises.
        """
        # 1) reserve an upload URL + file id
        step1 = self._api_post(
            "files.getUploadURLExternal",
            {"filename": filename, "length": str(len(data))},
            as_form=True,
        )
        if not step1.get("ok"):
            return {"ok": False, "error": "getUploadURLExternal_failed",
                    "detail": step1}
        upload_url = step1.get("upload_url")
        file_id = step1.get("file_id")
        if not upload_url or not file_id:
            return {"ok": False, "error": "getUploadURLExternal_incomplete",
                    "detail": step1}

        # 2) PUT the raw bytes to the returned URL (no auth header — it's a
        #    pre-signed URL).
        put_ok = self._put_bytes(upload_url, data)
        if not put_ok:
            return {"ok": False, "error": "upload_put_failed"}

        # 3) complete + share into the channel, carrying the message text.
        files_arg = json.dumps([{"id": file_id, "title": title}])
        step3 = self._api_post(
            "files.completeUploadExternal",
            {"files": files_arg, "channel_id": channel,
             "initial_comment": initial_comment},
            as_form=True,
        )
        if not step3.get("ok"):
            return {"ok": False, "error": "completeUploadExternal_failed",
                    "detail": step3}
        return step3

    def _put_bytes(self, url: str, data: bytes) -> bool:
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/octet-stream")
        try:
            status, _ = self._urlopen(req)
            return 200 <= int(status) < 300
        except Exception:  # noqa: BLE001
            log.debug("slack: upload PUT failed (non-fatal)", exc_info=True)
            return False

    # -- read methods (inbound monitoring) ----------------------------------

    def list_channels(self, *, types: str = "public_channel,private_channel",
                      limit: int = 200, max_pages: int = 20) -> dict:
        """conversations.list — the channels this token can see. Pages until
        done (bounded). Returns ``{"ok": True, "channels": [{id, name,
        is_member, is_private}, ...]}`` or an ``{"ok": False, "error": ...}``
        from the first failing page. Needs ``channels:read`` (+ ``groups:read``
        for private)."""
        channels: list[dict] = []
        cursor = ""
        for _ in range(max_pages):
            payload = {"types": types, "limit": str(limit),
                       "exclude_archived": "true"}
            if cursor:
                payload["cursor"] = cursor
            res = self._api_post("conversations.list", payload, as_form=True)
            if not res.get("ok"):
                return res
            for c in res.get("channels", []):
                channels.append({
                    "id": c.get("id", ""),
                    "name": c.get("name", ""),
                    "is_member": bool(c.get("is_member")),
                    "is_private": bool(c.get("is_private")),
                })
            cursor = ((res.get("response_metadata") or {}).get("next_cursor")
                      or "")
            if not cursor:
                break
        return {"ok": True, "channels": channels}

    def channel_history(self, channel: str, *, oldest: str = "",
                        limit: int = 50) -> dict:
        """conversations.history — messages in ``channel`` newer than
        ``oldest`` (a Slack ts; empty = most recent page).

        Human and bot/agent posts are returned (named via ``username`` /
        ``bot_profile``). System subtypes (joins/leaves) are omitted from
        ``messages`` but still counted in ``latest_ts`` so the monitor cursor
        can advance past a bot-only or subtype-only page. Returns
        ``{"ok": True, "messages": [...], "latest_ts": str}`` oldest→newest,
        or an error dict. Needs ``channels:history`` (+ ``groups:history``
        for private).
        """
        payload = {"channel": channel, "limit": str(limit)}
        if oldest:
            payload["oldest"] = oldest
        res = self._api_post("conversations.history", payload, as_form=True)
        if not res.get("ok"):
            return res
        msgs = []
        latest_ts = ""
        for m in res.get("messages", []):
            ts = str(m.get("ts", "") or "")
            if ts and (not latest_ts or _ts_newer(ts, latest_ts)):
                latest_ts = ts
            if m.get("subtype"):
                continue  # joins/leaves/system — still counted in latest_ts
            profile = m.get("bot_profile") or {}
            if not isinstance(profile, dict):
                profile = {}
            msgs.append({
                "ts": ts,
                "user": m.get("user", "") or "",
                "text": m.get("text", "") or "",
                "bot_id": m.get("bot_id", "") or "",
                "username": m.get("username", "") or "",
                "bot_profile": profile,
            })
        msgs.reverse()  # Slack returns newest→oldest; hand back oldest→newest
        return {"ok": True, "messages": msgs, "latest_ts": latest_ts}

    def users_info(self, user_id: str) -> dict:
        """users.info — return ``{"ok": True, "display_name": str}`` for a
        Slack user ID, or an error dict. Best-effort: any failure returns
        ``{"ok": False}``. Needs the ``users:read`` scope."""
        if not user_id:
            return {"ok": False, "error": "empty_user_id"}
        res = self._api_post("users.info", {"user": user_id}, as_form=True)
        if not res.get("ok"):
            return res
        profile = (res.get("user") or {}).get("profile") or {}
        name = (
            profile.get("display_name")
            or profile.get("real_name")
            or (res.get("user") or {}).get("name")
            or user_id
        )
        return {"ok": True, "display_name": str(name).strip() or user_id}

    def set_status(self, text: str, *, emoji: str = "",
                   expiration: int = 0) -> dict:
        """users.profile.set — set THIS bot user's custom status (text +
        emoji). Empty text AND emoji clears it. Needs the ``users.profile:write``
        scope. Returns the API result dict; never raises."""
        profile = {
            "status_text": (text or "")[:100],
            "status_emoji": emoji or "",
            "status_expiration": int(expiration or 0),
        }
        return self._api_post("users.profile.set",
                              {"profile": json.dumps(profile)}, as_form=True)


def _ts_newer(a: str, b: str) -> bool:
    """True iff Slack ts ``a`` is strictly newer than ``b``."""
    try:
        return float(a) > float(b)
    except (TypeError, ValueError):
        return str(a) > str(b)


def _guard_mode_engaged() -> bool:
    """True iff the guardian currently publishes guard_mode_engaged."""
    try:
        from ..core import live_contracts
        snap = live_contracts.read_guardian_state()
        return bool(isinstance(snap, dict) and snap.get("guard_mode_engaged") is True)
    except Exception:  # noqa: BLE001
        return False


# --- detection image helpers -----------------------------------------------


def _detection_frame_bytes(event: dict) -> bytes | None:
    """JPEG bytes for a detection event. Prefers inline; falls back to gallery."""
    data = event.get("jpeg")
    if isinstance(data, (bytes, bytearray)) and data:
        return bytes(data)
    eid = event.get("id")
    if not eid:
        return None
    try:
        from ..guard.gallery import GuardGallery
        return GuardGallery().read_image(eid)
    except Exception:
        log.debug("slack: gallery read failed for detection frame %s", eid,
                  exc_info=True)
        return None


def _label_allowed(labels: list[str], mode: str,
                   filter_labels: list[str]) -> bool:
    """Return True if the detection's label set passes the active filter.

    * ``"off"``       — always allow.
    * ``"whitelist"`` — allow iff ANY label is in the whitelist.
    * ``"blacklist"`` — allow iff NO label is in the blacklist.
    """
    if mode == "off" or not filter_labels:
        return True
    normalised = {l.strip().lower() for l in labels}
    if mode == "whitelist":
        return bool(normalised & set(filter_labels))
    if mode == "blacklist":
        return not (normalised & set(filter_labels))
    return True


# --- the Integration -----------------------------------------------------


class SlackIntegration(Integration):
    """Slack outbound bridge (categorisation + detection image → channel post)."""

    key = "slack"
    display_name = "Slack"

    # -- lifecycle ----------------------------------------------------------

    def handles(self, event_type: str) -> bool:
        """Categorisation always; detection only when post_detections is on."""
        et = event_type or "categorisation"
        if et == "categorisation":
            return True
        if et == "detection":
            return bool(config().get("post_detections"))
        return False

    def is_configured(self) -> bool:
        """Bot token AND channel id present. App token is NOT required (it's
        for a future inbound path)."""
        cfg = config()
        return bool(_secret(KEY_BOT_TOKEN)) and bool(cfg["channel_id"])

    def is_enabled(self) -> bool:
        return bool(config()["enabled"])

    def set_enabled(self, enabled: bool) -> None:
        set_config(enabled=bool(enabled))

    # -- status / secrets for the WebUI ------------------------------------

    def secret_status(self) -> dict:
        """Masked descriptors for both tokens — set/length/last4 ONLY. The full
        token value is never part of this payload."""
        return {
            KEY_BOT_TOKEN: _mask(_secret(KEY_BOT_TOKEN)),
            KEY_APP_TOKEN: _mask(_secret(KEY_APP_TOKEN)),
        }

    def status(self) -> dict[str, Any]:
        base = super().status()
        cfg = config()
        base.update({
            "channel_id": cfg["channel_id"],
            "public_base_url": cfg["public_base_url"],
            "secrets": self.secret_status(),
            "anim_frames": _anim_frames(),
            "post_detections": cfg["post_detections"],
            "detection_filter_mode": cfg["detection_filter_mode"],
            "detection_filter_labels": cfg["detection_filter_labels"],
            "slack_unprefixed": cfg["slack_unprefixed"],
        })
        return base

    # -- client builder -----------------------------------------------------

    def _client(self) -> SlackClient:
        return SlackClient(_secret(KEY_BOT_TOKEN))

    # -- the post path ------------------------------------------------------

    def send_test_message(self) -> dict:
        """Operator-triggered one-line test post (the 'Send test message'
        button). Real on a click; mocked in tests. Returns the client result."""
        if not self.is_configured():
            return {"ok": False, "error": "not_configured"}
        cfg = config()
        text = ("*Reachy integration test* — Slack is wired up. "
                "Categorised utterances will post here when enabled.")
        if cfg["public_base_url"]:
            text += f"\n<{cfg['public_base_url'].rstrip('/')}/diary|Open diary →>"
        try:
            return self._client().post_message(cfg["channel_id"], text)
        except Exception as e:  # noqa: BLE001 — never raise into a route
            log.warning("slack: test message failed (swallowed)", exc_info=True)
            return {"ok": False, "error": f"exception: {e!r}"}

    def on_event(self, event: dict) -> None:
        """Dispatch to the appropriate handler by event type. Never raises."""
        try:
            if not (self.is_configured() and self.is_enabled()):
                return
            et = event.get("type") or "categorisation"
            if et == "detection":
                self._on_detection_event(event)
            else:
                self._on_categorisation_event(event)
        except Exception:  # noqa: BLE001
            log.warning("slack: on_event raised (swallowed)", exc_info=True)

    def _on_categorisation_event(self, event: dict) -> None:
        """Post one categorised utterance as text only (no gallery GIF)."""
        cfg = config()
        channel = cfg["channel_id"]
        summary = build_summary(event, base_url=cfg["public_base_url"])
        res = self._client().post_message(channel, summary)
        if not res.get("ok"):
            log.warning("slack: post failed (swallowed): %s", res.get("error"))

    def _on_detection_event(self, event: dict) -> None:
        """Post a detection frame JPEG only for guard-mode intruder hits."""
        cfg = config()
        if not cfg.get("post_detections"):
            return
        if not _guard_mode_engaged():
            log.debug("slack: detection skipped — guard mode not engaged")
            return

        labels: list[str] = event.get("labels") or []
        mode = cfg.get("detection_filter_mode", "off")
        filter_labels = cfg.get("detection_filter_labels") or []
        if not _label_allowed(labels, mode, filter_labels):
            log.debug("slack: detection filtered out (mode=%s labels=%s)",
                      mode, labels)
            return

        # Defense in depth: the feed already drops weak frames, but a direct
        # on_event (or an older caller) must not Slack a 0.46 YOLO-only hit.
        try:
            from ..guard.gallery import is_notify_worthy
            require_verified = False
            try:
                from ..guard.vision_llm import VisionLLMClient
                require_verified = VisionLLMClient().is_configured()
            except Exception:
                require_verified = False
            if not is_notify_worthy(event, require_verified=require_verified):
                log.debug("slack: detection below notify floor (labels=%s)",
                          labels)
                return
        except Exception:
            log.debug("slack: notify-worthiness check failed (non-fatal)",
                      exc_info=True)
            return

        jpeg = _detection_frame_bytes(event)
        label_str = ", ".join(labels) if labels else "object"
        spoken = str(event.get("spoken") or event.get("description") or "").strip()
        if not spoken:
            try:
                from ..guard.vision_llm import compose_alert_line
                spoken = compose_alert_line(labels)
            except Exception:
                spoken = ""
        caption = (
            f"*Reachy:* {spoken}" if spoken else f"*Reachy detected:* {label_str}"
        )
        channel = cfg["channel_id"]
        client = self._client()

        if jpeg:
            eid = event.get("id") or "unknown"
            res = client.upload_file(
                channel, data=jpeg,
                filename=f"reachy-detection-{eid}.jpg",
                title=f"Detection: {label_str}",
                initial_comment=caption,
            )
            if not res.get("ok"):
                log.warning("slack: detection upload failed (%s) — text fallback",
                            res.get("error"))
                client.post_message(channel, caption)
        else:
            client.post_message(channel, caption)


# --- self-registration (import side-effect) ------------------------------

from . import registry as _registry  # noqa: E402

INSTANCE = SlackIntegration()
_registry.register(INSTANCE)
