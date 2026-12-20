"""HTTPS file transfer for TH Toon Remote. Call blocking methods on worker threads."""

from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import struct
import tempfile
from threading import Event
from time import monotonic, sleep
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

try:
	from .crypto import FILE_KDF_ROUNDS, TAG_SIZE, AesGcm, AuthenticationError, derive
	from .remote.ws_client import OPCODE_BINARY, OPCODE_TEXT, WebSocketClient, WebSocketError
except ImportError:  # loaded as a plain module by the tests
	from crypto import FILE_KDF_ROUNDS, TAG_SIZE, AesGcm, AuthenticationError, derive
	from remote.ws_client import OPCODE_BINARY, OPCODE_TEXT, WebSocketClient, WebSocketError

DEFAULT_RELAY_URL = "wss://th-toonremote-relay.toon-nsw.workers.dev"
MAX_RELAY_SIZE = 734003200  # 700 MB over Cloudflare Server Relay
MAX_P2P_SIZE = 5 * 1024 * 1024 * 1024  # 5 GB over direct P2P
MAX_SIZE = MAX_P2P_SIZE
CHUNK_SIZE = 524288  # 512 KiB per WebSocket/DataChannel binary frame
WINDOW_CHUNKS = 2  # max 1 MiB in-flight so Durable Object stays well under 128 MB RAM
P2P_WINDOW_CHUNKS = 8  # 4 MiB in-flight for high-speed P2P
AUDIO_CHUNK_SIZE = 32768  # 32 KiB frames while voice / system audio shares the connection
AUDIO_WINDOW_BYTES = 131072  # 128 KiB in flight while audio is running
AUDIO_CHUNK_PAUSE = 0.004  # seconds between small chunks so audio packets get the link first
_OFFSET_STRUCT = struct.Struct("!Q")
_HEX_ID = re.compile(r"[0-9a-fA-F]{32}")
_HEX16 = re.compile(r"[0-9a-f]{16}")
_HEX32 = re.compile(r"[0-9a-f]{32}")

# End-to-end encryption: the server only ever stores ciphertext and never learns the file name.
# The file is cut into records of RECORD_PLAIN bytes; each becomes RECORD_PLAIN + 16 (GCM tag) = exactly 1 MiB,
# so 4 records fill one 4 MiB upload chunk. Record i uses nonce = 8 random bytes + i (4 bytes, big-endian), and
# its associated data marks whether it is the last record, so a file cut short or with records swapped or
# dropped fails to decrypt. The key is PBKDF2(connection key, random 16-byte salt); salt and nonce prefix go to
# the other computer in the offer (through the TLS relay), never to the file server.
RECORD_PLAIN = 1048576 - TAG_SIZE
SERVER_NAME = "file.bin"


def records(size):
	return max(1, -(-size // RECORD_PLAIN))


def stored_size(size):
	"""Bytes on the server for a file of `size` bytes."""
	return size + records(size) * TAG_SIZE


def _nonce(prefix, index):
	return prefix + index.to_bytes(4, "big")


def _aad(last):
	return b"toon-remote-file\x01" if last else b"toon-remote-file\x00"


class _Encryptor:
	"""Reads plaintext from `file` and gives back the ciphertext stream, any number of bytes at a time."""

	def __init__(self, file, size, box, prefix):
		self.file, self.size, self.box, self.prefix = file, size, box, prefix
		self.count = records(size)
		self.index = 0
		self.buffer = bytearray()

	def read(self, n):
		while len(self.buffer) < n and self.index < self.count:
			last = self.index == self.count - 1
			want = self.size - self.index * RECORD_PLAIN if last else RECORD_PLAIN
			plain = self.file.read(want)
			if len(plain) != want:
				raise TransferError("file_changed")
			self.buffer += self.box.encrypt(_nonce(self.prefix, self.index), plain, _aad(last))
			self.index += 1
		out = bytes(self.buffer[:n])
		del self.buffer[:n]
		return out

	def finish(self):
		if self.buffer or self.index != self.count or self.file.read(1):
			raise TransferError("file_changed")


class _Decryptor:
	"""Takes the ciphertext stream and writes the checked plaintext to `file`."""

	def __init__(self, file, size, box, prefix):
		self.file, self.size, self.box, self.prefix = file, size, box, prefix
		self.count = records(size)
		self.index = 0
		self.buffer = bytearray()

	def write(self, data):
		self.buffer += data
		while self.index < self.count:
			last = self.index == self.count - 1
			length = (self.size - self.index * RECORD_PLAIN if last else RECORD_PLAIN) + TAG_SIZE
			if len(self.buffer) < length:
				break
			try:
				plain = self.box.decrypt(_nonce(self.prefix, self.index), bytes(self.buffer[:length]), _aad(last))
			except AuthenticationError:
				raise TransferError("decrypt_failed") from None
			del self.buffer[:length]
			self.file.write(plain)
			self.index += 1
		if self.index == self.count and self.buffer:
			raise TransferError("decrypt_failed")

	def finish(self):
		if self.index != self.count or self.buffer:
			raise TransferError("decrypt_failed")
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.I)
_NETWORK_ERRORS = (URLError, OSError, http.client.HTTPException)


class TransferError(Exception):
	def __init__(self, code, have=None, status=None):
		super().__init__(code)
		self.code = code
		self.have = have
		self.status = status


class Cancelled(TransferError):
	def __init__(self):
		super().__init__("cancelled")


@dataclass(frozen=True)
class Ticket:
	id: str
	up: str
	down: str
	chunk: int
	maximum: int


@dataclass(frozen=True)
class Offer:
	id: str
	down: str
	name: str
	size: int  # plaintext bytes
	salt: str  # hex, 16 bytes
	nonce: str  # hex, 8-byte nonce prefix
	# No checksum: every 1 MiB record is authenticated by AES-GCM, and the last one is marked, so a damaged,
	# reordered or cut-short file never decrypts.

	@classmethod
	def new(cls, ticket, name, size):
		"""The offer for a file about to be uploaded with this ticket, with fresh encryption values."""
		return cls(ticket.id, ticket.down, name, size, os.urandom(16).hex(), os.urandom(8).hex())

	def __post_init__(self):
		if (
			not isinstance(self.id, str) or not _HEX_ID.fullmatch(self.id)
			or not _valid_token(self.down)
			or not isinstance(self.name, str) or not self.name or len(self.name) > 1024
			or type(self.size) is not int or not 0 <= self.size <= MAX_SIZE
			or not isinstance(self.salt, str) or not _HEX32.fullmatch(self.salt)
			or not isinstance(self.nonce, str) or not _HEX16.fullmatch(self.nonce)
		):
			raise TransferError("invalid_offer")


def _valid_token(token):
	return isinstance(token, str) and 0 < len(token) <= 4096


def sanitize_name(name):
	name = re.split(r"[/\\]", name)[-1]
	name = "".join(
		c for c in name if c not in '<>:"|?*' and unicodedata.category(c) not in {"Cc", "Cf", "Cs"}
	).strip(" .")
	# Leave room for a suffix and keep within the Windows UTF-16 component limit.
	name = name[:200].encode("utf-16-le")[:400].decode("utf-16-le", "ignore").rstrip(" .")
	if _RESERVED.fullmatch(name.partition(".")[0].rstrip()):
		name = "_" + name
	return name or "file"


def downloads_folder():
	"""Resolve the actual Windows Downloads folder, including redirection."""
	import ctypes as ct
	from ctypes import wintypes
	from uuid import UUID

	folder_id = (ct.c_byte * 16).from_buffer_copy(
		UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le,
	)
	result = ct.c_void_p()
	get_folder = ct.windll.shell32.SHGetKnownFolderPath
	get_folder.argtypes = (ct.c_void_p, wintypes.DWORD, wintypes.HANDLE, ct.POINTER(ct.c_void_p))
	get_folder.restype = ct.c_long
	free = ct.windll.ole32.CoTaskMemFree
	free.argtypes = (ct.c_void_p,)
	free.restype = None
	try:
		hr = get_folder(ct.byref(folder_id), 0, None, ct.byref(result))
		if hr < 0:
			raise OSError(f"SHGetKnownFolderPath failed ({hr:#x})")
		return Path(ct.wstring_at(result))
	finally:
		if result:
			free(result)


def _publish(part, directory, name):
	stem, suffix = os.path.splitext(name)
	index = 1
	while True:
		target = directory / (name if index == 1 else f"{stem} ({index}){suffix}")
		try:
			if os.name == "nt":
				part.rename(target)
			else:
				# POSIX rename replaces an existing path. Reserve the name atomically.
				os.link(part, target)
				part.unlink()
			return target
		except FileExistsError:
			index += 1


class _NoRedirect(HTTPRedirectHandler):
	def redirect_request(self, req, fp, code, msg, headers, newurl):
		return None


class WSTransferClient:
	"""Streams AES-256-GCM encrypted 512 KiB chunks over a dedicated /ws/file WebSocket with sliding-window ACK."""

	def __init__(self, relay_url: str, room: str, job_id: str, *, timeout: float = 30.0):
		self.relay_url = (relay_url or DEFAULT_RELAY_URL).rstrip("/")
		self.room = room
		self.job_id = job_id
		self.timeout = timeout

	@staticmethod
	def _check_cancel(cancel):
		if cancel.is_set():
			raise Cancelled()

	def upload(self, file, offer, secret, *, cancel=None, progress=lambda count: None, stall=300.0):
		cancel = cancel if cancel is not None else Event()
		plain_size = offer.size
		box = AesGcm(derive(secret, bytes.fromhex(offer.salt), FILE_KDF_ROUNDS))
		encryptor = _Encryptor(file, plain_size, box, bytes.fromhex(offer.nonce))
		size = stored_size(plain_size)
		report = progress
		progress = lambda count: report(count * plain_size // size if size else plain_size)  # noqa: E731
		self._check_cancel(cancel)

		url = f"{self.relay_url}/ws/file?room={self.room}&job={self.job_id}&role=sender"
		ws = WebSocketClient.connect(url, timeout=self.timeout)
		try:
			progress(0)
			# Wait for receiver ready
			deadline = monotonic() + self.timeout
			ready = False
			while not ready:
				self._check_cancel(cancel)
				if monotonic() > deadline:
					raise TransferError("stalled")
				frame = ws.recv(timeout=0.25)
				if frame is None:
					continue
				opcode, payload = frame
				if opcode == OPCODE_TEXT:
					msg = json.loads(payload.decode("utf-8"))
					if msg.get("type") == "ready":
						ready = True
					elif msg.get("type") in ("cancel", "peer_closed"):
						raise Cancelled()

			sent_offset = 0
			acked_offset = 0
			max_in_flight = WINDOW_CHUNKS * CHUNK_SIZE
			last_ack = monotonic()

			while sent_offset < size:
				self._check_cancel(cancel)
				while sent_offset - acked_offset >= max_in_flight:
					self._check_cancel(cancel)
					if monotonic() - last_ack > stall:
						raise TransferError("stalled")
					frame = ws.recv(timeout=0.25)
					if frame is None:
						continue
					opcode, payload = frame
					if opcode == OPCODE_TEXT:
						msg = json.loads(payload.decode("utf-8"))
						if msg.get("type") == "ack":
							acked_offset = max(acked_offset, int(msg.get("offset", 0)))
							last_ack = monotonic()
							progress(acked_offset)
						elif msg.get("type") in ("cancel", "peer_closed"):
							raise Cancelled()

				want = min(CHUNK_SIZE, size - sent_offset)
				block = encryptor.read(want)
				if len(block) != want:
					raise TransferError("file_changed")
				ws.send_binary(_OFFSET_STRUCT.pack(sent_offset) + block)
				sent_offset += len(block)
				last_ack = monotonic()

				# Drain any available ACKs without blocking
				while True:
					frame = ws.recv(timeout=0.0)
					if frame is None:
						break
					opcode, payload = frame
					if opcode == OPCODE_TEXT:
						msg = json.loads(payload.decode("utf-8"))
						if msg.get("type") == "ack":
							acked_offset = max(acked_offset, int(msg.get("offset", 0)))
							progress(acked_offset)
						elif msg.get("type") in ("cancel", "peer_closed"):
							raise Cancelled()

			encryptor.finish()
			ws.send_text('{"type":"done"}')

			# Wait for receiver complete
			deadline = monotonic() + self.timeout
			while True:
				self._check_cancel(cancel)
				if monotonic() > deadline:
					raise TransferError("stalled")
				frame = ws.recv(timeout=0.25)
				if frame is None:
					continue
				opcode, payload = frame
				if opcode == OPCODE_TEXT:
					msg = json.loads(payload.decode("utf-8"))
					if msg.get("type") == "ack":
						acked_offset = max(acked_offset, int(msg.get("offset", 0)))
						progress(acked_offset)
					elif msg.get("type") == "complete":
						progress(size)
						break
					elif msg.get("type") in ("cancel", "peer_closed"):
						raise Cancelled()
		finally:
			ws.close()

	def download(self, offer, directory, secret, *, cancel=None, progress=lambda count: None, stall=300):
		cancel = cancel if cancel is not None else Event()
		directory = Path(directory)
		self._check_cancel(cancel)
		if shutil.disk_usage(directory).free < offer.size + 16 * 1024 * 1024:
			raise TransferError("disk_full")
		name = sanitize_name(offer.name)
		box = AesGcm(derive(secret, bytes.fromhex(offer.salt), FILE_KDF_ROUNDS))
		size = stored_size(offer.size)
		url = f"{self.relay_url}/ws/file?room={self.room}&job={self.job_id}&role=receiver"
		ws = WebSocketClient.connect(url, timeout=self.timeout)
		part = None
		try:
			fd, part_name = tempfile.mkstemp(prefix=".th-toonremote-", suffix=".part", dir=directory)
			part = Path(part_name)
			with os.fdopen(fd, "wb") as file:
				decryptor = _Decryptor(file, offer.size, box, bytes.fromhex(offer.nonce))
				progress(0)
				ws.send_text('{"type":"ready"}')
				offset = 0
				last_data = monotonic()
				done_received = False

				while not (done_received and offset >= size):
					self._check_cancel(cancel)
					frame = ws.recv(timeout=0.25)
					if frame is None:
						if monotonic() - last_data > stall:
							raise TransferError("stalled")
						continue
					opcode, payload = frame
					if opcode == OPCODE_BINARY:
						if len(payload) < _OFFSET_STRUCT.size:
							raise TransferError("invalid_response")
						(chunk_offset,) = _OFFSET_STRUCT.unpack_from(payload, 0)
						if chunk_offset != offset:
							raise TransferError("invalid_offset")
						data = payload[_OFFSET_STRUCT.size:]
						decryptor.write(data)
						offset += len(data)
						last_data = monotonic()
						progress(offset * offer.size // size if size else offer.size)
						ws.send_text(json.dumps({"type": "ack", "offset": offset}))
					elif opcode == OPCODE_TEXT:
						msg = json.loads(payload.decode("utf-8"))
						if msg.get("type") == "done":
							done_received = True
						elif msg.get("type") in ("cancel", "peer_closed"):
							raise Cancelled()

				decryptor.finish()
			self._check_cancel(cancel)
			ws.send_text('{"type":"complete"}')
			return _publish(part, directory, name)
		finally:
			ws.close()
			if part is not None:
				part.unlink(missing_ok=True)


class P2PTransferClient:
	"""Streams AES-256-GCM encrypted 512 KiB chunks over a P2P DataChannel with sliding-window ACK."""

	def __init__(self, p2p_peer, rx_queue, *, timeout: float = 30.0, audio_active=None):
		self.p2p = p2p_peer
		self.rx_queue = rx_queue
		self.timeout = timeout
		# audio_active(): True while the microphone or system audio is running on the same P2P connection. The file
		# is then sent in small, paced chunks so the 20 ms voice frames are never held up behind a large file burst.
		self.audio_active = audio_active if audio_active is not None else (lambda: False)

	@staticmethod
	def _check_cancel(cancel):
		if cancel.is_set():
			raise Cancelled()

	def _recv(self, timeout: float):
		from queue import Empty
		try:
			return self.rx_queue.get(timeout=timeout)
		except Empty:
			return None

	def upload(self, file, offer, secret, *, cancel=None, progress=lambda count: None, stall=300.0):
		cancel = cancel if cancel is not None else Event()
		plain_size = offer.size
		box = AesGcm(derive(secret, bytes.fromhex(offer.salt), FILE_KDF_ROUNDS))
		encryptor = _Encryptor(file, plain_size, box, bytes.fromhex(offer.nonce))
		size = stored_size(plain_size)
		report = progress
		progress = lambda count: report(count * plain_size // size if size else plain_size)  # noqa: E731
		self._check_cancel(cancel)

		progress(0)
		deadline = monotonic() + self.timeout
		ready = False
		while not ready:
			self._check_cancel(cancel)
			if monotonic() > deadline:
				raise TransferError("stalled")
			item = self._recv(0.25)
			if isinstance(item, str):
				msg = json.loads(item)
				if msg.get("type") == "ready":
					ready = True
				elif msg.get("type") in ("cancel", "peer_closed"):
					raise Cancelled()

		sent_offset = 0
		acked_offset = 0
		last_ack = monotonic()

		while sent_offset < size:
			self._check_cancel(cancel)
			if not self.p2p.is_file_ready:
				raise TransferError("p2p_disconnected")
			# Re-evaluated every chunk, so starting or stopping the microphone mid-transfer takes effect at once.
			polite = bool(self.audio_active())
			chunk = AUDIO_CHUNK_SIZE if polite else CHUNK_SIZE
			max_in_flight = AUDIO_WINDOW_BYTES if polite else P2P_WINDOW_CHUNKS * CHUNK_SIZE
			while sent_offset - acked_offset >= max_in_flight or self.p2p.file_buffered_amount() > max_in_flight:
				self._check_cancel(cancel)
				if not self.p2p.is_file_ready:
					raise TransferError("p2p_disconnected")
				if monotonic() - last_ack > stall:
					raise TransferError("stalled")
				item = self._recv(0.1)
				if isinstance(item, str):
					msg = json.loads(item)
					if msg.get("type") == "ack":
						acked_offset = max(acked_offset, int(msg.get("offset", 0)))
						last_ack = monotonic()
						progress(acked_offset)
					elif msg.get("type") in ("cancel", "peer_closed"):
						raise Cancelled()

			want = min(chunk, size - sent_offset)
			block = encryptor.read(want)
			if len(block) != want:
				raise TransferError("file_changed")
			if not self.p2p.send_file_binary(_OFFSET_STRUCT.pack(sent_offset) + block):
				raise TransferError("p2p_disconnected")
			sent_offset += len(block)
			last_ack = monotonic()
			if polite:
				sleep(AUDIO_CHUNK_PAUSE)

			while True:
				item = self._recv(0.0)
				if item is None:
					break
				if isinstance(item, str):
					msg = json.loads(item)
					if msg.get("type") == "ack":
						acked_offset = max(acked_offset, int(msg.get("offset", 0)))
						progress(acked_offset)
					elif msg.get("type") in ("cancel", "peer_closed"):
						raise Cancelled()

		encryptor.finish()
		self.p2p.send_file_text('{"type":"done"}')

		deadline = monotonic() + self.timeout
		while True:
			self._check_cancel(cancel)
			if monotonic() > deadline:
				raise TransferError("stalled")
			item = self._recv(0.25)
			if isinstance(item, str):
				msg = json.loads(item)
				if msg.get("type") == "ack":
					acked_offset = max(acked_offset, int(msg.get("offset", 0)))
					progress(acked_offset)
				elif msg.get("type") == "complete":
					progress(size)
					break
				elif msg.get("type") in ("cancel", "peer_closed"):
					raise Cancelled()

	def download(self, offer, directory, secret, *, cancel=None, progress=lambda count: None, stall=300):
		cancel = cancel if cancel is not None else Event()
		directory = Path(directory)
		self._check_cancel(cancel)
		if shutil.disk_usage(directory).free < offer.size + 16 * 1024 * 1024:
			raise TransferError("disk_full")
		name = sanitize_name(offer.name)
		box = AesGcm(derive(secret, bytes.fromhex(offer.salt), FILE_KDF_ROUNDS))
		size = stored_size(offer.size)
		fd, part_name = tempfile.mkstemp(prefix=".th-toonremote-", suffix=".part", dir=directory)
		part = Path(part_name)
		try:
			with os.fdopen(fd, "wb") as file:
				decryptor = _Decryptor(file, offer.size, box, bytes.fromhex(offer.nonce))
				progress(0)
				if not self.p2p.send_file_text('{"type":"ready"}'):
					raise TransferError("p2p_disconnected")
				offset = 0
				last_data = monotonic()
				done_received = False

				while not (done_received and offset >= size):
					self._check_cancel(cancel)
					item = self._recv(0.25)
					if item is None:
						if monotonic() - last_data > stall:
							raise TransferError("stalled")
						continue
					if isinstance(item, bytes):
						if len(item) < _OFFSET_STRUCT.size:
							raise TransferError("invalid_response")
						(chunk_offset,) = _OFFSET_STRUCT.unpack_from(item, 0)
						if chunk_offset != offset:
							raise TransferError("invalid_offset")
						data = item[_OFFSET_STRUCT.size:]
						decryptor.write(data)
						offset += len(data)
						last_data = monotonic()
						progress(offset * offer.size // size if size else offer.size)
						self.p2p.send_file_text(json.dumps({"type": "ack", "offset": offset}))
					elif isinstance(item, str):
						msg = json.loads(item)
						if msg.get("type") == "done":
							done_received = True
						elif msg.get("type") in ("cancel", "peer_closed"):
							raise Cancelled()

				decryptor.finish()
			self._check_cancel(cancel)
			self.p2p.send_file_text('{"type":"complete"}')
			return _publish(part, directory, name)
		finally:
			part.unlink(missing_ok=True)
