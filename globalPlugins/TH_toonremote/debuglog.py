"""Thread-safe file debug logger for TH Toon Remote (NVDA-independent)."""

from datetime import datetime
import os
import tempfile
import threading

LOG_PATH = os.path.join(tempfile.gettempdir(), "TH_toonremote_debug.log")
_MAX_BYTES = 2 * 1024 * 1024
_lock = threading.Lock()
_checked_size = False


def dlog(component: str, message: str) -> None:
	global _checked_size
	ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
	line = f"{ts} [{component}] {message}\n"
	with _lock:
		try:
			if not _checked_size:
				_checked_size = True
				if os.path.isfile(LOG_PATH) and os.path.getsize(LOG_PATH) > _MAX_BYTES:
					with open(LOG_PATH, "w", encoding="utf-8") as f:
						f.write(f"{ts} [debuglog] Log rotated (>2MB)\n")
			with open(LOG_PATH, "a", encoding="utf-8") as f:
				f.write(line)
		except OSError:
			pass


def read_tail_with_size(lines: int = 200) -> tuple[str, int]:
	"""Atomically return (tail_text, file_byte_size) so concurrent writes are never lost on clear()."""
	with _lock:
		try:
			size = os.path.getsize(LOG_PATH)
			with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
				all_lines = f.readlines()
			return "".join(all_lines[-lines:]), size
		except OSError:
			return "", 0


def read_tail(lines: int = 200) -> str:
	text, _size = read_tail_with_size(lines)
	return text


def clear(uploaded_bytes: int | None = None) -> bool:
	"""Remove uploaded portion of the debug log file.

	When `uploaded_bytes` is provided, any bytes appended while the upload was in flight are preserved
	instead of being deleted. True if removed, truncated, or already absent.
	"""
	with _lock:
		try:
			if uploaded_bytes is None:
				os.remove(LOG_PATH)
				return True
			cur_size = os.path.getsize(LOG_PATH)
			if cur_size <= uploaded_bytes:
				os.remove(LOG_PATH)
				return True
			with open(LOG_PATH, "rb") as f:
				f.seek(uploaded_bytes)
				remainder = f.read()
			with open(LOG_PATH, "wb") as f:
				f.write(remainder)
			return True
		except FileNotFoundError:
			return True
		except OSError:
			return False
