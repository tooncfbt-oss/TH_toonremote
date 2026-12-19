"""Temporary developer diagnostic log uploader for TH Toon Remote.

Designed as a single isolated module so it can be removed cleanly once the add-on stabilizes.
Only technical diagnostic lines are uploaded; connection keys, full room hashes, and user paths are scrubbed.
"""

import hashlib
import json
import platform
import re
import struct
import threading
import time
import urllib.request

try:
	from . import debuglog
except ImportError:
	import debuglog

AGENT = {"User-Agent": "NVDA-TH_toonremote", "Content-Type": "application/json"}
AUTO_COOLDOWN_SECONDS = 600.0  # at most 1 automatic upload per 10 minutes
MANUAL_DUP_COOLDOWN_SECONDS = 300.0  # suppress identical manual re-uploads for 5 minutes
MAX_LOG_CHARS = 30_000
DEFAULT_RELAY_URL = "wss://th-toonremote-relay.toon-nsw.workers.dev"

_state_lock = threading.Lock()
_last_auto_ts = 0.0
_last_manual_hash = ""
_last_manual_ts = 0.0
_manual_in_flight = False

_ROOM_HASH_RE = re.compile(r"\b((?:toon|oabi)-[0-9a-f]{8})[0-9a-f]{24,}\b", re.IGNORECASE)
_SECRET_KV_RE = re.compile(r"(?i)\b(key|password|token|secret|authorization)\s*[:=]\s*([^\s,;\"'}\]]+)")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+")
_USER_PATH_RE = re.compile(r"(?i)([A-Z]:\\Users\\)[^\\/\s]+")
_NOISE_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+\[(?:devlog|test)\]\s", re.IGNORECASE)


def endpoint_url(relay_url: str | None) -> str:
	base = (relay_url or DEFAULT_RELAY_URL).strip().rstrip("/")
	if base.startswith("wss://"):
		base = "https://" + base[6:]
	elif base.startswith("ws://"):
		base = "http://" + base[5:]
	return f"{base}/devlog"


def filter_log_noise(text: str) -> str:
	"""Drop self-generated [devlog] and [test] lines so uploads never mutate their own fingerprint."""
	if not text:
		return ""
	kept = [line for line in text.splitlines() if not _NOISE_LINE_RE.match(line)]
	return "\n".join(kept).strip()


def scrub_log(text: str) -> str:
	"""Strip sensitive values and uploader/test noise before uploading diagnostic logs."""
	if not text:
		return ""
	filtered = filter_log_noise(text)
	if not filtered:
		return ""
	cleaned = _ROOM_HASH_RE.sub(r"\1...", filtered)
	cleaned = _BEARER_RE.sub("Bearer <redacted>", cleaned)
	cleaned = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=<redacted>", cleaned)
	cleaned = _USER_PATH_RE.sub(r"\1<user>", cleaned)
	if len(cleaned) > MAX_LOG_CHARS:
		cleaned = cleaned[-MAX_LOG_CHARS:]
	return cleaned


def compute_fingerprint(text: str) -> str:
	"""SHA-256 hex digest of scrubbed, noise-filtered diagnostic log content."""
	normalized = scrub_log(text)
	if not normalized:
		return ""
	return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def is_duplicate_manual(text: str, now: float | None = None) -> bool:
	"""Return True if this manual log has no new events since the last successful manual upload."""
	fp = compute_fingerprint(text)
	if not fp:
		return True
	cur = time.monotonic() if now is None else now
	with _state_lock:
		if _last_manual_hash == fp and _last_manual_ts and (cur - _last_manual_ts) < MANUAL_DUP_COOLDOWN_SECONDS:
			return True
	return False


def _record_manual_sent(fp: str, now: float | None = None) -> None:
	global _last_manual_hash, _last_manual_ts
	if not fp:
		return
	cur = time.monotonic() if now is None else now
	with _state_lock:
		_last_manual_hash = fp
		_last_manual_ts = cur


def collect_metadata() -> dict[str, object]:
	addon_ver = "unknown"
	nvda_ver = "unknown"
	try:
		import addonHandler
		addon_ver = str(addonHandler.getCodeAddon().version)
	except Exception:
		pass
	try:
		import buildVersion
		nvda_ver = str(buildVersion.version)
	except Exception:
		pass
	return {
		"addon_ver": addon_ver,
		"nvda_ver": nvda_ver,
		"os_info": f"{platform.system()} {platform.release()} ({platform.version()})",
		"bits": struct.calcsize("P") * 8,
	}


def build_payload(reason: str, log_text: str | None = None) -> dict[str, object]:
	raw = debuglog.read_tail(300) if log_text is None else log_text
	meta = collect_metadata()
	meta["reason"] = str(reason or "manual")[:100]
	meta["log_text"] = scrub_log(raw)
	return meta


def _can_send_auto(now: float) -> bool:
	global _last_auto_ts
	with _state_lock:
		if _last_auto_ts and (now - _last_auto_ts) < AUTO_COOLDOWN_SECONDS:
			return False
		_last_auto_ts = now
		return True


def _post_json(url: str, payload: dict[str, object], timeout: float = 15.0) -> None:
	data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
	req = urllib.request.Request(url, data=data, headers=AGENT, method="POST")
	with urllib.request.urlopen(req, timeout=timeout) as resp:
		resp.read()


def upload_async(
	reason: str,
	*,
	manual: bool = False,
	relay_url: str | None = None,
	log_text: str | None = None,
	on_done=None,
) -> bool:
	"""Queue a background upload of scrubbed diagnostic logs. Never blocks the UI thread."""
	if not manual:
		try:
			from .remote.configuration import getRemoteConfig
			cfg = getRemoteConfig()
			if not cfg["autoSendDevLog"]:
				return False
			if relay_url is None:
				relay_url = cfg["relayUrl"]
		except Exception:
			pass
		if not _can_send_auto(time.monotonic()):
			return False
	elif relay_url is None:
		try:
			from .remote.configuration import getRemoteConfig
			relay_url = getRemoteConfig()["relayUrl"]
		except Exception:
			relay_url = DEFAULT_RELAY_URL

	url = endpoint_url(relay_url)
	payload = build_payload(reason, log_text=log_text)
	fp = compute_fingerprint(str(payload["log_text"]))
	if manual:
		global _manual_in_flight
		with _state_lock:
			if _manual_in_flight:
				return False
			_manual_in_flight = True

	def _worker():
		global _manual_in_flight
		ok = False
		try:
			_post_json(url, payload)
			ok = True
			if manual:
				_record_manual_sent(fp)
			debuglog.dlog("devlog", f"uploaded reason={reason} manual={manual} bytes={len(str(payload['log_text']))}")
		except Exception as exc:
			debuglog.dlog("devlog", f"upload_failed reason={reason} err={type(exc).__name__}: {exc}")
		finally:
			if manual:
				with _state_lock:
					_manual_in_flight = False
		if on_done is not None:
			on_done(ok)

	threading.Thread(target=_worker, name="TH Toon Remote devlog upload", daemon=True).start()
	return True
