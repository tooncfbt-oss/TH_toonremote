"""AES-256-GCM through Windows CNG (bcrypt.dll), so no extra library is needed. No NVDA imports.

Used for end-to-end encryption between the two computers: files and microphone audio
through the relay are only ever ciphertext. Keys come from the connection key (which only the two
computers know; the relay sees it, but the file and audio servers store or pass only ciphertext).
"""

import ctypes as ct
from ctypes import wintypes
import hashlib
import threading

TAG_SIZE = 16
NONCE_SIZE = 12
KEY_SIZE = 32
FILE_KDF_ROUNDS = 200_000
VOICE_KDF_ROUNDS = 100_000

_STATUS_AUTH_TAG_MISMATCH = 0xC000A002


class AuthenticationError(Exception):
	"""The data was changed, cut short, or encrypted with another key."""


class _AuthInfo(ct.Structure):
	# BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO
	_fields_ = [
		("cbSize", wintypes.ULONG), ("dwInfoVersion", wintypes.ULONG),
		("pbNonce", ct.c_void_p), ("cbNonce", wintypes.ULONG),
		("pbAuthData", ct.c_void_p), ("cbAuthData", wintypes.ULONG),
		("pbTag", ct.c_void_p), ("cbTag", wintypes.ULONG),
		("pbMacContext", ct.c_void_p), ("cbMacContext", wintypes.ULONG),
		("cbAAD", wintypes.ULONG), ("cbData", ct.c_ulonglong), ("dwFlags", wintypes.ULONG),
	]


_lib = None
_alg = None
_lock = threading.Lock()


def _check(status, what):
	if status != 0:
		raise OSError(f"{what} failed (NTSTATUS {status & 0xFFFFFFFF:#010x})")


def _provider():
	global _lib, _alg
	with _lock:
		if _alg is None:
			lib = ct.WinDLL("bcrypt")
			for name, args in (
				("BCryptOpenAlgorithmProvider", (ct.POINTER(ct.c_void_p), wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.ULONG)),
				("BCryptSetProperty", (ct.c_void_p, wintypes.LPCWSTR, ct.c_void_p, wintypes.ULONG, wintypes.ULONG)),
				("BCryptGenerateSymmetricKey", (
					ct.c_void_p, ct.POINTER(ct.c_void_p), ct.c_void_p, wintypes.ULONG,
					ct.c_char_p, wintypes.ULONG, wintypes.ULONG,
				)),
				("BCryptDestroyKey", (ct.c_void_p,)),
				("BCryptEncrypt", (
					ct.c_void_p, ct.c_void_p, wintypes.ULONG, ct.POINTER(_AuthInfo), ct.c_void_p, wintypes.ULONG,
					ct.c_void_p, wintypes.ULONG, ct.POINTER(wintypes.ULONG), wintypes.ULONG,
				)),
				("BCryptDecrypt", (
					ct.c_void_p, ct.c_void_p, wintypes.ULONG, ct.POINTER(_AuthInfo), ct.c_void_p, wintypes.ULONG,
					ct.c_void_p, wintypes.ULONG, ct.POINTER(wintypes.ULONG), wintypes.ULONG,
				)),
			):
				function = getattr(lib, name)
				function.argtypes = args
				function.restype = ct.c_long
			alg = ct.c_void_p()
			_check(lib.BCryptOpenAlgorithmProvider(ct.byref(alg), "AES", None, 0), "BCryptOpenAlgorithmProvider")
			mode = ct.create_unicode_buffer("ChainingModeGCM")
			_check(lib.BCryptSetProperty(alg, "ChainingMode", mode, ct.sizeof(mode), 0), "BCryptSetProperty")
			_lib, _alg = lib, alg
	return _lib, _alg


class AesGcm:
	"""One AES-256-GCM key. encrypt() returns ciphertext + 16-byte tag. Thread-safe."""

	def __init__(self, key):
		if len(key) != KEY_SIZE:
			raise ValueError("AES-256 needs a 32-byte key")
		lib, alg = _provider()
		self._lib = lib
		self._key = ct.c_void_p()
		_check(lib.BCryptGenerateSymmetricKey(alg, ct.byref(self._key), None, 0, key, len(key), 0), "BCryptGenerateSymmetricKey")
		self._lock = threading.Lock()

	def _info(self, nonce, aad, aad_len, tag):
		info = _AuthInfo()
		info.cbSize = ct.sizeof(_AuthInfo)
		info.dwInfoVersion = 1
		info.pbNonce = ct.cast(nonce, ct.c_void_p)
		info.cbNonce = NONCE_SIZE
		if aad is not None:
			info.pbAuthData = ct.cast(aad, ct.c_void_p)
			info.cbAuthData = aad_len
		info.pbTag = ct.cast(tag, ct.c_void_p)
		info.cbTag = TAG_SIZE
		return info

	def encrypt(self, nonce, data, aad=b""):
		if len(nonce) != NONCE_SIZE:
			raise ValueError("GCM nonce must be 12 bytes")
		n, a = ct.create_string_buffer(bytes(nonce), NONCE_SIZE), ct.create_string_buffer(bytes(aad)) if aad else None
		tag = ct.create_string_buffer(TAG_SIZE)
		src = ct.create_string_buffer(bytes(data), len(data) or 1)
		out = ct.create_string_buffer(len(data) or 1)
		written = wintypes.ULONG()
		info = self._info(n, a, len(aad), tag)
		with self._lock:
			_check(self._lib.BCryptEncrypt(
				self._key, src, len(data), ct.byref(info), None, 0, out, len(data), ct.byref(written), 0,
			), "BCryptEncrypt")
		return out.raw[:len(data)] + tag.raw

	def decrypt(self, nonce, data, aad=b""):
		if len(nonce) != NONCE_SIZE or len(data) < TAG_SIZE:
			raise AuthenticationError("bad nonce or data")
		body, tag_bytes = bytes(data[:-TAG_SIZE]), bytes(data[-TAG_SIZE:])
		n, a = ct.create_string_buffer(bytes(nonce), NONCE_SIZE), ct.create_string_buffer(bytes(aad)) if aad else None
		tag = ct.create_string_buffer(tag_bytes, TAG_SIZE)
		src = ct.create_string_buffer(body, len(body) or 1)
		out = ct.create_string_buffer(len(body) or 1)
		written = wintypes.ULONG()
		info = self._info(n, a, len(aad), tag)
		with self._lock:
			status = self._lib.BCryptDecrypt(
				self._key, src, len(body), ct.byref(info), None, 0, out, len(body), ct.byref(written), 0,
			)
		if status & 0xFFFFFFFF == _STATUS_AUTH_TAG_MISMATCH:
			raise AuthenticationError("authentication failed")
		_check(status, "BCryptDecrypt")
		return out.raw[:len(body)]

	def close(self):
		key, self._key = self._key, None
		if key:
			self._lib.BCryptDestroyKey(key)

	def __del__(self):
		try:
			self.close()
		except Exception:
			pass


def derive(connection_key, salt, rounds):
	"""32-byte key from the connection key (PBKDF2-HMAC-SHA256)."""
	return hashlib.pbkdf2_hmac("sha256", connection_key.encode("utf-8"), salt, rounds, KEY_SIZE)
