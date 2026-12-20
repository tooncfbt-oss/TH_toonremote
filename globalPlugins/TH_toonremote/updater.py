"""Self-update for TH Toon Remote via Cloudflare Workers Static Assets."""

import hashlib
import json
import os
import re
import struct
import tempfile
import threading
import urllib.request
from urllib.parse import urlparse

AGENT = {"User-Agent": "NVDA-TH_toonremote"}
ASSET = "TH_toonremote.nvda-addon"
MANIFEST = "latest.json"
LEGACY_MANIFEST = "latest-nvda2024.json"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def is_legacy_nvda() -> bool:
	"""True on 32-bit NVDA (2024.1 through 2025.3.x): it has its own 32-bit update channel."""
	return struct.calcsize("P") != 8


def manifest_url(relay_url: str, legacy: bool = False) -> str:
	base = (relay_url or "https://th-toonremote-relay.toon-nsw.workers.dev").strip().rstrip("/")
	if base.startswith("wss://"):
		base = "https://" + base[6:]
	elif base.startswith("ws://"):
		base = "http://" + base[5:]
	return f"{base}/updates/{LEGACY_MANIFEST if legacy else MANIFEST}"


def parse_version(v: str) -> list[int]:
	return [int(x) for x in re.sub(r"[^\d.]", "", str(v)).split(".") if x]


def is_newer(latest: str, current: str) -> bool:
	return bool(latest) and parse_version(latest) > parse_version(current)


def verify_sha256(path: str, expected_hex: str) -> bool:
	"""Fail closed: a missing or malformed checksum never counts as verified."""
	expected = (expected_hex or "").strip().lower()
	if not _SHA256_RE.fullmatch(expected):
		return False
	h = hashlib.sha256()
	with open(path, "rb") as f:
		for chunk in iter(lambda: f.read(65536), b""):
			h.update(chunk)
	return h.hexdigest().lower() == expected


def is_safe_download_url(download_url: str, manifest: str) -> bool:
	"""The package must come over HTTPS, or from exactly the same server as the manifest (self-hosted relay)."""
	try:
		dl, mf = urlparse(str(download_url)), urlparse(str(manifest))
	except ValueError:
		return False
	if not dl.hostname:
		return False
	if dl.scheme == "https":
		return True
	return dl.scheme == mf.scheme and dl.netloc.lower() == mf.netloc.lower() and mf.scheme in ("http", "https")


def current_version() -> str:
	try:
		import addonHandler
		return addonHandler.getCodeAddon().version
	except Exception:
		return "0"


def check(manual: bool = False) -> None:
	"""Runs on a worker thread. Every spoken result goes through wx.CallAfter + delayedMessage."""
	from logHandler import log
	import wx
	from .i18n import tr as _
	from .remote.compat import delayedMessage
	from .remote.configuration import getRemoteConfig

	def say(text):
		wx.CallAfter(delayedMessage, text)

	try:
		url = manifest_url(getRemoteConfig()["relayUrl"], is_legacy_nvda())
		request = urllib.request.Request(url, headers=AGENT)
		with urllib.request.urlopen(request, timeout=20) as response:
			data = json.loads(response.read().decode("utf-8"))
		if not isinstance(data, dict):
			raise ValueError("update manifest is not an object")
		latest = str(data.get("version") or "").lstrip("v")
		dl_url = data.get("url")
		sha256 = str(data.get("sha256") or "")
		notes = str(data.get("notes") or "")
		if latest and is_newer(latest, current_version()):
			if not (isinstance(dl_url, str) and is_safe_download_url(dl_url, url) and _SHA256_RE.fullmatch(sha256.strip().lower())):
				log.error("TH Toon Remote update manifest rejected (unsafe URL or missing SHA-256)")
				if manual:
					say(_("The update information is not valid, so the update was not installed."))
				return
			wx.CallAfter(_ask, latest, dl_url, sha256, notes)
		elif manual:
			say(_("You are using the latest version of TH Toon Remote."))
	except Exception:
		log.warning("TH Toon Remote update check failed", exc_info=True)
		if manual:
			say(_("Failed to check for updates. Please check your internet connection."))


def check_in_background(manual: bool = False) -> None:
	threading.Thread(target=check, args=(manual,), name="TH Toon Remote update check", daemon=True).start()


def _ask(latest: str, url: str, sha256: str, body: str = "") -> None:
	from .i18n import tr as _
	from .whatsnew import ask_update

	if ask_update("TH Toon Remote", latest, current_version(), body, _):
		threading.Thread(
			target=_download_and_install, args=(url, sha256), name="TH Toon Remote update", daemon=True
		).start()


def _launch_installer(path: str, say) -> None:
	from logHandler import log
	from .i18n import tr as _
	try:
		os.startfile(path)
	except OSError:
		log.warning("TH Toon Remote failed to launch update installer", exc_info=True)
		say(_("Could not launch the update installer."))


def _download_and_install(url: str, expected_sha256: str = "") -> None:
	from logHandler import log
	import wx
	from .i18n import tr as _
	from .remote.compat import delayedMessage

	def say(text):
		wx.CallAfter(delayedMessage, text)

	say(_("Downloading TH Toon Remote update, please wait..."))
	path = os.path.join(tempfile.gettempdir(), ASSET)
	try:
		request = urllib.request.Request(url, headers=AGENT)
		with urllib.request.urlopen(request, timeout=60) as response, open(path, "wb") as out:
			while chunk := response.read(65536):
				out.write(chunk)
		if not verify_sha256(path, expected_sha256):
			try:
				os.remove(path)
			except OSError:
				pass
			log.error("TH Toon Remote update SHA-256 verification failed")
			say(_("Update verification failed. The downloaded file may be corrupted."))
			return
		say(_("Download complete. Starting installation."))
		wx.CallAfter(_launch_installer, path, say)
	except Exception:
		log.warning("TH Toon Remote update download failed", exc_info=True)
		say(_("Failed to download the update."))
