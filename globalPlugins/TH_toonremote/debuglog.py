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


def read_tail(lines: int = 200) -> str:
	with _lock:
		try:
			with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
				all_lines = f.readlines()
			return "".join(all_lines[-lines:])
		except OSError:
			return ""
