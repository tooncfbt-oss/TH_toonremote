"""RAS1 microphone relay, Opus and WinMM audio. This module does not depend on NVDA."""

from array import array
from collections import deque
import math
import sys
from contextlib import ExitStack
import ctypes as ct
import json
import os
import re
import select
import socket
import struct
import threading
import time

FRAME_MS = 20
SAMPLE_RATE = 48000  # full band: Opus keeps the whole voice (16 kHz PCM cut everything above 8 kHz)
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 960
FRAME_BYTES = FRAME_SAMPLES * 2
OPUS_BITRATE = 32000  # bits per second of voice (the user picked 32 kbps; the old 16 kHz PCM was 256000)

try:
	from .crypto import TAG_SIZE, VOICE_KDF_ROUNDS, AesGcm, AuthenticationError, derive
	from .debuglog import dlog
	from .remote.ws_client import OPCODE_BINARY, WebSocketClient, WebSocketError
except ImportError:  # loaded as a plain module by the tests
	from crypto import TAG_SIZE, VOICE_KDF_ROUNDS, AesGcm, AuthenticationError, derive
	from debuglog import dlog
	from remote.ws_client import OPCODE_BINARY, WebSocketClient, WebSocketError

DEFAULT_RELAY_URL = "wss://th-toonremote-relay.toon-nsw.workers.dev"
VOICE_BATCH_FRAMES = 2  # 40 ms per WebSocket message (halves Cloudflare DO message quota usage)
VOICE_PING_INTERVAL = 25.0
VOICE_PONG_TIMEOUT = 65.0
_SEQ_STRUCT = struct.Struct("!Q")
_FRAME_LEN_STRUCT = struct.Struct("!H")

REGISTER, REGISTER_ACK, HEARTBEAT, AUDIO = 1, 2, 3, 4
HEADER = struct.Struct("!4sBB16s")
AUDIO_FIELDS = struct.Struct("!QQB")
# format 3 = an Opus packet sealed with AES-256-GCM: 4-byte nonce prefix + ciphertext + 16-byte tag (the relay
# only forwards it; it cannot listen). Opus packets vary in size (about 120 bytes at 48 kbit/s).
OPUS_FORMAT = 3
MIN_PAYLOAD = 4 + 1 + TAG_SIZE
MAX_PAYLOAD = 1199  # the relay allows 1200 bytes after the 38-byte header, and the format byte is one of them
MAX_OPUS_PACKET = MAX_PAYLOAD - 4 - TAG_SIZE

ULAW_MAGIC = b"ULW1"
ULAW_HINT = b"ULW?"
ULAW_SAMPLES = FRAME_SAMPLES // 3  # 320 samples at 16 kHz = 20 ms
ULAW_FRAME_BYTES = len(ULAW_MAGIC) + ULAW_SAMPLES  # 324 bytes
_ULAW_ENC: bytes | None = None
_ULAW_DEC: tuple[int, ...] | None = None
_ulaw_lock = threading.Lock()


def _ensure_ulaw_tables() -> tuple[bytes, tuple[int, ...]]:
	global _ULAW_ENC, _ULAW_DEC
	with _ulaw_lock:
		if _ULAW_ENC is not None and _ULAW_DEC is not None:
			return _ULAW_ENC, _ULAW_DEC
		enc = bytearray(65536)
		for idx in range(65536):
			sample = idx if idx < 32768 else idx - 65536
			sign = 0x80 if sample < 0 else 0
			mag = -sample if sample < 0 else sample
			if mag > 32635:
				mag = 32635
			mag += 0x84
			exp = 7
			mask = 0x4000
			while exp > 0 and not (mag & mask):
				exp -= 1
				mask >>= 1
			mantissa = (mag >> (exp + 3)) & 0x0F
			enc[idx] = (~(sign | (exp << 4) | mantissa)) & 0xFF
		dec = []
		for u in range(256):
			v = (~u) & 0xFF
			sign = v & 0x80
			exp = (v >> 4) & 0x07
			mantissa = v & 0x0F
			mag = ((mantissa << 3) + 0x84) << exp
			mag -= 0x84
			dec.append(-mag if sign else mag)
		_ULAW_ENC = bytes(enc)
		_ULAW_DEC = tuple(dec)
		return _ULAW_ENC, _ULAW_DEC

OPUS_DLL = os.path.join(
	os.path.dirname(os.path.abspath(__file__)), "..", "..", "lib", "" if struct.calcsize("P") == 8 else "x86", "opus.dll"
)
_opus = None
_opus_lock = threading.Lock()


def _lib():
	"""libopus 1.5.2 (64-bit, built by tools\\build_opus.py), loaded once."""
	global _opus
	with _opus_lock:
		if _opus is None:
			lib = ct.CDLL(os.path.normpath(OPUS_DLL))
			lib.opus_encoder_create.restype = ct.c_void_p
			lib.opus_encoder_create.argtypes = (ct.c_int32, ct.c_int, ct.c_int, ct.POINTER(ct.c_int))
			lib.opus_decoder_create.restype = ct.c_void_p
			lib.opus_decoder_create.argtypes = (ct.c_int32, ct.c_int, ct.POINTER(ct.c_int))
			lib.opus_encode.restype = ct.c_int32
			lib.opus_encode.argtypes = (ct.c_void_p, ct.c_char_p, ct.c_int, ct.c_char_p, ct.c_int32)
			lib.opus_decode.restype = ct.c_int
			lib.opus_decode.argtypes = (ct.c_void_p, ct.c_char_p, ct.c_int32, ct.c_char_p, ct.c_int, ct.c_int)
			lib.opus_encoder_destroy.argtypes = (ct.c_void_p,)
			lib.opus_decoder_destroy.argtypes = (ct.c_void_p,)
			lib.opus_encoder_ctl.restype = ct.c_int
			_opus = lib
	return _opus


class OpusEncoder:
	"""48 kHz mono voice encoder: VoIP mode, full band, in-band error correction for lost UDP packets."""

	def __init__(self, bitrate=OPUS_BITRATE):
		self.lib = _lib()
		error = ct.c_int()
		self.handle = self.lib.opus_encoder_create(SAMPLE_RATE, 1, 2048, ct.byref(error))  # OPUS_APPLICATION_VOIP
		if error.value or not self.handle:
			raise OSError(f"opus_encoder_create failed ({error.value})")
		for request, value in (
			(4002, bitrate),  # OPUS_SET_BITRATE
			(4004, 1105),  # OPUS_SET_MAX_BANDWIDTH: full band (20 kHz)
			(4010, 8),  # OPUS_SET_COMPLEXITY
			(4012, 1),  # OPUS_SET_INBAND_FEC
			(4014, 5),  # OPUS_SET_PACKET_LOSS_PERC
			(4024, 3001),  # OPUS_SET_SIGNAL: voice
		):
			self.lib.opus_encoder_ctl(ct.c_void_p(self.handle), ct.c_int(request), ct.c_int(value))
		self.out = ct.create_string_buffer(MAX_OPUS_PACKET)

	def encode(self, pcm):
		if not self.handle:
			raise OSError("OpusEncoder is closed")
		if len(pcm) != FRAME_BYTES:
			raise ValueError("one 20 ms frame of 48 kHz 16-bit mono PCM is needed")
		n = self.lib.opus_encode(self.handle, pcm, FRAME_SAMPLES, self.out, MAX_OPUS_PACKET)
		if n < 0:
			raise OSError(f"opus_encode failed ({n})")
		return self.out.raw[:n]

	def close(self):
		handle, self.handle = self.handle, None
		if handle:
			self.lib.opus_encoder_destroy(handle)


class OpusDecoder:
	def __init__(self):
		self.lib = _lib()
		error = ct.c_int()
		self.handle = self.lib.opus_decoder_create(SAMPLE_RATE, 1, ct.byref(error))
		if error.value or not self.handle:
			raise OSError(f"opus_decoder_create failed ({error.value})")
		self.out = ct.create_string_buffer(FRAME_BYTES)

	def _run(self, data, fec=0):
		n = self.lib.opus_decode(self.handle, data, len(data) if data else 0, self.out, FRAME_SAMPLES, fec)
		return self.out.raw[:n * 2] if n > 0 else None

	def decode(self, packet):
		return self._run(packet)

	def recover(self, next_packet):
		"""The frame before next_packet, rebuilt from its error-correction data (or concealed)."""
		return self._run(next_packet, fec=1) or self._run(None)

	def close(self):
		handle, self.handle = self.handle, None
		if handle:
			self.lib.opus_decoder_destroy(handle)


class UlawEncoder:
	"""Pure-Python 16 kHz G.711 u-law fallback when opus.dll is blocked by Windows App Control."""

	def __init__(self):
		self._enc, _ = _ensure_ulaw_tables()

	def encode(self, pcm: bytes) -> bytes:
		if len(pcm) != FRAME_BYTES:
			raise ValueError("one 20 ms frame of 48 kHz 16-bit mono PCM is needed")
		samples = array("h", pcm)
		if sys.byteorder != "little":
			samples.byteswap()
		enc = self._enc
		out = bytearray(ULAW_FRAME_BYTES)
		out[0:4] = ULAW_MAGIC
		j = 4
		for i in range(0, FRAME_SAMPLES, 3):
			avg = (samples[i] + samples[i + 1] + samples[i + 2]) // 3
			out[j] = enc[avg & 0xFFFF]
			j += 1
		return bytes(out)

	def close(self) -> None:
		pass


class UlawDecoder:
	"""Pure-Python 16 kHz G.711 u-law decoder with 1:3 linear interpolation to 48 kHz."""

	def __init__(self):
		_, self._dec = _ensure_ulaw_tables()
		self._prev = 0

	def decode(self, packet: bytes) -> bytes | None:
		if not packet or len(packet) != ULAW_FRAME_BYTES or not packet.startswith(ULAW_MAGIC):
			return None
		dec = self._dec
		prev = self._prev
		out = array("h")
		for b in packet[4:]:
			cur = dec[b]
			out.append((2 * prev + cur) // 3)
			out.append((prev + 2 * cur) // 3)
			out.append(cur)
			prev = cur
		self._prev = prev
		if sys.byteorder != "little":
			out.byteswap()
		return out.tobytes()

	def recover(self, next_packet) -> bytes:
		return b"\x00" * FRAME_BYTES

	def close(self) -> None:
		pass


class UniversalVoiceDecoder:
	"""Decodes both Opus and Pure-Python ULW1 frames seamlessly."""

	def __init__(self, opus_decoder=None):
		self.opus = opus_decoder
		self.ulaw = UlawDecoder()
		self.saw_undecodable_opus = False

	def decode(self, packet: bytes) -> bytes | None:
		if packet is not None and len(packet) == ULAW_FRAME_BYTES and packet.startswith(ULAW_MAGIC):
			return self.ulaw.decode(packet)
		if self.opus is not None:
			return self.opus.decode(packet)
		self.saw_undecodable_opus = True
		return None

	def recover(self, next_packet: bytes) -> bytes | None:
		if next_packet is not None and len(next_packet) == ULAW_FRAME_BYTES and next_packet.startswith(ULAW_MAGIC):
			return self.ulaw.recover(next_packet)
		if self.opus is not None:
			return self.opus.recover(next_packet)
		return None

	def close(self) -> None:
		if self.opus is not None:
			self.opus.close()
		self.ulaw.close()


class SwitchableVoiceEncoder:
	"""Wraps OpusEncoder and switches in-place to UlawEncoder on ULW? negotiation."""

	def __init__(self, opus_encoder=None):
		self.opus = opus_encoder
		self.ulaw = None if opus_encoder is not None else UlawEncoder()

	@property
	def is_ulaw(self) -> bool:
		return self.ulaw is not None

	def encode(self, pcm: bytes) -> bytes:
		if self.ulaw is not None:
			return self.ulaw.encode(pcm)
		return self.opus.encode(pcm)

	def switch_to_ulaw(self) -> bool:
		if self.ulaw is not None:
			return False
		opus, self.opus = self.opus, None
		if opus is not None:
			opus.close()
		self.ulaw = UlawEncoder()
		return True

	def close(self) -> None:
		opus, self.opus = self.opus, None
		if opus is not None:
			opus.close()
		ulaw, self.ulaw = self.ulaw, None
		if ulaw is not None:
			ulaw.close()


class Playout:
	"""Decodes the jitter buffer in sequence order. A lost packet (up to 3 in a row) is rebuilt from the next
	packet's error-correction data or concealed, instead of leaving a click."""

	# Catch-up: when more than this many frames wait (after a network hiccup, or the pre-roll at the start of
	# speech), the oldest are decoded and thrown away, so the delay never builds up past about 80 ms here.
	MAX_WAITING = 6  # 4 skipped normal network jitter and sounded choppy (user test 2026-11-27)

	def __init__(self, jitter, decoder):
		self.jitter, self.decoder = jitter, decoder
		self.pending = deque()
		self.last = None
		self.skipped = 0

	def next(self):
		if self.pending:
			return self.pending.popleft()
		while len(self.jitter.frames) > self.MAX_WAITING:
			# decoded (not just dropped) so the decoder's state stays continuous and the jump has no click
			old = self.jitter.pop()
			if old is None:
				break
			self.decoder.decode(old)
			self.last = self.jitter.last_played
			self.skipped += 1
		packet = self.jitter.pop()
		if packet is None:
			return None
		sequence = self.jitter.last_played
		missing = sequence - self.last - 1 if self.last is not None else 0
		if 0 < missing <= 3:
			for _ in range(missing):
				if (frame := self.decoder.recover(packet)) is not None:
					self.pending.append(frame)
		self.last = sequence
		if (frame := self.decoder.decode(packet)) is not None:
			self.pending.append(frame)
		return self.pending.popleft() if self.pending else None


class VoiceCipher:
	"""End-to-end encryption of one audio stream. Key = PBKDF2(connection key, stream name); each direction has
	its own key. Nonce = 4 random bytes (per sender) + the 8-byte packet sequence, which never repeats."""

	def __init__(self, key, stream):
		label = b"toon-remote-voice:" + stream.encode("ascii")
		self.box = AesGcm(derive(key, label, VOICE_KDF_ROUNDS))
		self.aad = label
		self.prefix = os.urandom(4)

	def seal(self, sequence, pcm):
		return self.prefix + self.box.encrypt(self.prefix + sequence.to_bytes(8, "big"), pcm, self.aad)

	def open(self, sequence, payload):
		"""PCM, or None when the packet was not sealed with our key."""
		try:
			return self.box.decrypt(payload[:4] + sequence.to_bytes(8, "big"), payload[4:], self.aad)
		except AuthenticationError:
			return None


def control_packet(kind, session_id):
	if len(session_id) != 16 or kind not in (REGISTER, REGISTER_ACK, HEARTBEAT):
		raise ValueError("Invalid RAS1 control fields")
	return HEADER.pack(b"RAS1", 1, kind, session_id)


def audio_packet(session_id, sequence, timestamp_ms, payload):
	if len(session_id) != 16 or not MIN_PAYLOAD <= len(payload) <= MAX_PAYLOAD:
		raise ValueError("Invalid RAS1 audio fields")
	return HEADER.pack(b"RAS1", 1, AUDIO, session_id) + AUDIO_FIELDS.pack(
		sequence, timestamp_ms, OPUS_FORMAT,
	) + payload


def parse_packet(packet, session_id):
	"""Return (kind, sequence, timestamp, sealed payload) for a valid packet, or None."""
	if len(packet) < HEADER.size:
		return None
	magic, version, kind, received_id = HEADER.unpack_from(packet)
	if magic != b"RAS1" or version != 1 or received_id != session_id:
		return None
	if kind in (REGISTER, REGISTER_ACK, HEARTBEAT) and len(packet) == HEADER.size:
		return kind, None, None, None
	if kind != AUDIO or not MIN_PAYLOAD <= len(packet) - HEADER.size - AUDIO_FIELDS.size <= MAX_PAYLOAD:
		return None
	sequence, timestamp, format_id = AUDIO_FIELDS.unpack_from(packet, HEADER.size)
	if format_id != OPUS_FORMAT:
		return None
	return kind, sequence, timestamp, packet[HEADER.size + AUDIO_FIELDS.size:]


class SilenceGate:
	"""Send the microphone only while someone speaks, to save the audio server's bandwidth.

	A frame is speech when its loudness (RMS) is clearly above the background noise, which the gate learns
	from quiet frames, so it suits quiet and noisy rooms. When speech starts, the last PREROLL quiet frames go
	out first so the first syllable is not cut; after speech the gate stays open for HANGOVER frames so word
	endings and short pauses are kept. feed(pcm) returns the frames to send now (often none)."""

	MIN_THRESHOLD = 80  # out of 32767: catches quiet microphones while still gating silence
	NOISE_FACTOR = 1.6
	PREROLL = 2  # 40 ms (each pre-roll frame is also 20 ms of delay for the listener)
	HANGOVER = 20  # 400 ms

	def __init__(self):
		self.noise = 0.0
		self.history = deque(maxlen=100)  # 2 s of frame levels
		self.open_for = 0
		self.recent = deque(maxlen=self.PREROLL)

	@staticmethod
	def level(pcm):
		samples = array("h", pcm)
		if sys.byteorder != "little":
			samples.byteswap()
		return math.sqrt(sum(s * s for s in samples) / len(samples)) if samples else 0.0

	def feed(self, pcm):
		rms = self.level(pcm)
		# Background = the quietest frame of the last 2 seconds. Speech always has short dips between syllables,
		# so this stays at the room's real level while someone talks; a steady hum (fan, air conditioner) has no
		# dips, so it becomes the background itself and is not sent.
		self.history.append(rms)
		self.noise = min(self.history)
		threshold = max(self.MIN_THRESHOLD, min(self.noise * self.NOISE_FACTOR, self.noise + 600))
		if rms >= threshold:
			out = list(self.recent) if self.open_for == 0 else []
			self.recent.clear()
			self.open_for = self.HANGOVER
			out.append(pcm)
			return out
		if self.open_for > 0:
			self.open_for -= 1
			return [pcm]
		self.recent.append(pcm)
		return []

	@property
	def speaking(self):
		return self.open_for > 0


class JitterBuffer:
	"""Reorder queued frames, drop stale packets, and bound playout latency."""

	def __init__(self, start_frames=2, max_frames=15):
		if not 1 <= start_frames <= max_frames:
			raise ValueError("Invalid jitter buffer size")
		self.start_frames = start_frames
		self.max_frames = max_frames
		self.frames = {}
		self.last_played = -1
		self.started = False

	def add(self, sequence, pcm):
		if sequence <= self.last_played or sequence in self.frames:
			return False
		self.frames[sequence] = pcm
		if len(self.frames) > self.max_frames:
			self.last_played = min(self.frames)
			del self.frames[self.last_played]
		return sequence > self.last_played

	def clear(self):
		if self.frames:
			self.last_played = max(self.frames)
		self.frames.clear()
		self.started = False

	def pop(self):
		if not self.frames:
			self.started = False
			return None
		if not self.started and len(self.frames) < self.start_frames:
			return None
		self.started = True
		self.last_played = min(self.frames)
		return self.frames.pop(self.last_played)


class _WaveFormat(ct.Structure):
	_pack_ = 1
	_fields_ = [
		("format_tag", ct.c_uint16), ("channels", ct.c_uint16),
		("samples_per_sec", ct.c_uint32), ("avg_bytes_per_sec", ct.c_uint32),
		("block_align", ct.c_uint16), ("bits_per_sample", ct.c_uint16), ("extra", ct.c_uint16),
	]


class _WaveHeader(ct.Structure):
	_fields_ = [
		("data", ct.c_void_p), ("length", ct.c_uint32), ("recorded", ct.c_uint32),
		("user", ct.c_size_t), ("flags", ct.c_uint32), ("loops", ct.c_uint32),
		("next", ct.c_void_p), ("reserved", ct.c_size_t),
	]


class _WaveDevice:
	"""One device, owned exclusively by its audio worker thread."""

	def __init__(self, capture, log):
		self.log = log
		self.capture = capture
		self.handle = ct.c_void_p()
		self.buffers = []
		self.pending = deque()
		self.recording = False
		self.library = ct.WinDLL("winmm")
		self.prefix = "waveIn" if capture else "waveOut"
		open_device = getattr(self.library, self.prefix + "Open")
		open_device.argtypes = (
			ct.POINTER(ct.c_void_p), ct.c_uint, ct.POINTER(_WaveFormat),
			ct.c_size_t, ct.c_size_t, ct.c_uint32,
		)
		open_device.restype = ct.c_uint
		fmt = _WaveFormat(1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, 0)
		error = open_device(ct.byref(self.handle), 0xFFFFFFFF, ct.byref(fmt), 0, 0, 0)
		if error:
			raise OSError(error, f"{self.prefix}Open")
		try:
			# playback keeps up to 8 frames (160 ms) queued so a slow poll does not leave gaps
			for _ in range(5 if capture else 8):
				data = ct.create_string_buffer(FRAME_BYTES)
				header = _WaveHeader(ct.addressof(data), FRAME_BYTES)
				self._call("PrepareHeader", header)
				self.buffers.append((header, data))
		except Exception:
			self.close()
			raise

	def _call(self, name, header=None):
		function = getattr(self.library, self.prefix + name)
		function.restype = ct.c_uint
		if header is None:
			function.argtypes = (ct.c_void_p,)
			error = function(self.handle)
		else:
			function.argtypes = (ct.c_void_p, ct.POINTER(_WaveHeader), ct.c_uint)
			error = function(self.handle, ct.byref(header), ct.sizeof(header))
		if error:
			raise OSError(error, f"{self.prefix}{name}")

	def set_recording(self, enabled):
		if self.recording == enabled:
			return
		if enabled:
			for header, data in self.buffers:
				self._call("AddBuffer", header)
				self.pending.append((header, data))
			self._call("Start")
		else:
			self._call("Reset")
			self.pending.clear()
		self.recording = enabled

	def capture_frames(self):
		while self.pending and self.pending[0][0].flags & 1:  # WHDR_DONE
			header, data = self.pending.popleft()
			frame = data.raw if header.recorded == FRAME_BYTES else None
			self._call("AddBuffer", header)
			self.pending.append((header, data))
			if frame is not None:
				yield frame

	# at most this many 20 ms frames sit in the sound card's queue (the rest wait in the jitter buffer, where
	# the catch-up can still skip them)
	MAX_QUEUED = 3  # 2 (40 ms) ran dry and stuttered

	def play(self, playout):
		queued = sum(1 for header, _ in self.buffers if header.flags & 16)  # WHDR_INQUEUE
		for header, _ in self.buffers:
			if queued >= self.MAX_QUEUED:
				break
			if header.flags & 16:
				continue
			if (frame := playout.next()) is None:
				break
			queued += 1
			ct.memmove(header.data, frame, FRAME_BYTES)
			self._call("Write", header)

	def close(self):
		def cleanup(name, header=None):
			try:
				self._call(name, header)
			except OSError as error:
				self.log.warning("TH Toon Remote WinMM cleanup failed: %s", error)

		cleanup("Reset")
		for header, _ in self.buffers:
			cleanup("UnprepareHeader", header)
		cleanup("Close")

	def __enter__(self):
		return self

	def __exit__(self, *exc):
		self.close()


def pack_voice_batch(frames: list[bytes]) -> bytes:
	"""Pack 1 or 2 Opus frames into a length-prefixed payload."""
	out = bytearray()
	for frame in frames:
		out.extend(_FRAME_LEN_STRUCT.pack(len(frame)))
		out.extend(frame)
	return bytes(out)


def unpack_voice_batch(payload: bytes) -> list[bytes]:
	"""Unpack length-prefixed Opus frames from a decrypted voice payload."""
	frames: list[bytes] = []
	offset = 0
	total = len(payload)
	while offset + _FRAME_LEN_STRUCT.size <= total:
		(length,) = _FRAME_LEN_STRUCT.unpack_from(payload, offset)
		offset += _FRAME_LEN_STRUCT.size
		if length == 0 or offset + length > total:
			break
		frames.append(payload[offset:offset + length])
		offset += length
	return frames


class Voice:
	def __init__(self, key, controller, log, no_microphone, *, muted=False, room=None, relay_url=None, p2p_send=None):
		self.key = key  # the real key: only for the end-to-end encryption, never sent anywhere
		self.room = room if room is not None else key
		self.relay_url = (relay_url or DEFAULT_RELAY_URL).rstrip("/")
		self.p2p_send = p2p_send
		self.log = log
		self.no_microphone = no_microphone
		self.reported_missing = False
		self.stop_event = threading.Event()
		self.muted = threading.Event()
		self.playback_muted = threading.Event()
		self._last_logged_mute = None
		self.set_muted(muted)
		self.ws_lock = threading.Lock()
		self.active_sockets = set()
		self.sequence = time.time_ns() // 1000
		self._jitter_lock = threading.Lock()
		self._rx_cipher = None
		self._rx_jitter = None
		self._logged_p2p_rx = False
		self._logged_decrypt_fail = False
		self.tx_count = 0
		self.rx_count = 0
		self.last_rx_ts: float = 0.0
		out = "controller_to_controlled" if controller else "controlled_to_controller"
		incoming = "controlled_to_controller" if controller else "controller_to_controlled"
		self.threads = [
			threading.Thread(target=self._run, args=(True, "voice_" + out), name="TH Toon voice send", daemon=True),
			threading.Thread(target=self._run, args=(False, "voice_" + incoming), name="TH Toon voice receive", daemon=True),
		]

	def start(self):
		for thread in self.threads:
			thread.start()

	def stop(self):
		self.stop_event.set()
		with self.ws_lock:
			for ws in list(self.active_sockets):
				ws.close(nonblocking=True)

	def is_audio_flowing(self, window: float = 2.0) -> bool:
		"""True while local mic is unmuted or peer voice packets arrived within `window` seconds."""
		if not self.muted.is_set():
			return True
		return self.last_rx_ts > 0.0 and (time.monotonic() - self.last_rx_ts) < window

	def set_muted(self, muted):
		state = bool(muted)
		if state:
			self.muted.set()
		else:
			self.muted.clear()
		if self._last_logged_mute != state:
			self._last_logged_mute = state
			dlog("voice", f"mute_changed muted={state}")

	def set_playback_muted(self, muted):
		if muted:
			self.playback_muted.set()
		else:
			self.playback_muted.clear()

	def _run(self, capture, stream):
		cipher = VoiceCipher(self.key, stream)
		if capture:
			try:
				opus_enc = OpusEncoder()
			except OSError as err:
				self.log.warning("TH Toon Remote opus.dll unavailable, using Pure-Python voice fallback: %s", err)
				dlog("voice", f"opus_unavailable fallback=ulaw stream={stream} err={type(err).__name__}: {err}")
				opus_enc = None
			codec = SwitchableVoiceEncoder(opus_enc)
		else:
			try:
				opus_dec = OpusDecoder()
			except OSError as err:
				self.log.warning("TH Toon Remote opus.dll unavailable, using Pure-Python voice fallback: %s", err)
				dlog("voice", f"opus_unavailable fallback=ulaw stream={stream} err={type(err).__name__}: {err}")
				opus_dec = None
			codec = UniversalVoiceDecoder(opus_dec)
		try:
			device = _WaveDevice(capture, self.log)
		except OSError:
			codec.close()
			if not capture:
				self.log.warning("TH Toon Remote could not open speaker", exc_info=True)
				return
			self.log.warning("TH Toon Remote could not open the microphone", exc_info=True)
			if not self.reported_missing:
				self.reported_missing = True
				self.no_microphone()
			return

		jitter = JitterBuffer()
		if not capture:
			self._rx_cipher = cipher
			self._rx_jitter = jitter
		playout = None if capture else Playout(jitter, codec)

		winmm = ct.WinDLL("winmm")
		timer = winmm.timeBeginPeriod(1) == 0
		try:
			self._connect_loop(capture, stream, cipher, codec, device, jitter, playout)
		finally:
			device.close()
			codec.close()
			if timer:
				winmm.timeEndPeriod(1)

	def _connect_loop(self, capture, stream, cipher, codec, device, jitter, playout):
		delay = 0.5
		role = "send" if capture else "recv"
		url = f"{self.relay_url}/ws/voice?room={self.room}&stream={stream}&role={role}"
		seq_counter = [time.time_ns() // 1000]
		while not self.stop_event.is_set():
			started = time.monotonic()
			try:
				ws = WebSocketClient.connect(url, timeout=5)
				with self.ws_lock:
					if self.stop_event.is_set():
						ws.close()
						return
					self.active_sockets.add(ws)
				self.log.info("TH Toon Remote voice %s connected", stream)
				dlog("voice", f"ws_connect stream={stream} capture={capture}")
				try:
					self._stream_ws(ws, stream, device, cipher, codec, jitter, playout, seq_counter)
				finally:
					ws.close()
					with self.ws_lock:
						self.active_sockets.discard(ws)
			except (OSError, ValueError, TypeError, KeyError, WebSocketError) as error:
				if not self.stop_event.is_set():
					self.log.warning("TH Toon Remote voice %s disconnected (%s)", stream, type(error).__name__)
					dlog("voice", f"ws_disconnect stream={stream} err={type(error).__name__}: {error}")
			if time.monotonic() - started > 10:
				delay = 0.5
			if self.stop_event.wait(delay):
				break
			delay = min(15, delay * 2)

	def feed_p2p_packet(self, data: bytes) -> None:
		"""Called from P2P DataChannel thread when a voice packet arrives directly."""
		cipher = self._rx_cipher
		jitter = self._rx_jitter
		if cipher is None or jitter is None or self.playback_muted.is_set():
			return
		if len(data) > _SEQ_STRUCT.size:
			(seq,) = _SEQ_STRUCT.unpack_from(data, 0)
			plain = cipher.open(seq, data[_SEQ_STRUCT.size:])
			if plain is not None:
				self.rx_count += 1
				self.last_rx_ts = time.monotonic()
				if not self._logged_p2p_rx:
					self._logged_p2p_rx = True
					self.log.info("TH Toon Remote voice receiving via P2P")
					dlog("voice", f"first_rx path=P2P bytes={len(data)}")
				with self._jitter_lock:
					for idx, opus_frame in enumerate(unpack_voice_batch(plain)):
						if opus_frame == ULAW_HINT:
							continue
						jitter.add(seq * VOICE_BATCH_FRAMES + idx, opus_frame)
			elif not self._logged_decrypt_fail:
				self._logged_decrypt_fail = True
				self.log.warning("TH Toon Remote voice P2P decrypt failed (key mismatch?)")

	def _stream_ws(self, ws, stream, device, cipher, codec, jitter, playout, seq_counter):
		gate = SilenceGate()
		pending_opus: list[bytes] = []
		was_muted = False
		last_rx = time.monotonic()
		next_ping = last_rx + VOICE_PING_INTERVAL
		logged_tx = False
		logged_rx = False
		last_hint = 0.0

		def next_seq():
			seq_counter[0] += 1
			return seq_counter[0]

		def send_ulaw_hint():
			nonlocal last_hint
			seq = next_seq()
			sealed = cipher.seal(seq, pack_voice_batch([ULAW_HINT]))
			packet = _SEQ_STRUCT.pack(seq) + sealed
			try:
				ws.send_binary(packet)
				last_hint = time.monotonic()
			except OSError:
				pass

		if not device.capture and getattr(codec, "opus", None) is None:
			send_ulaw_hint()

		def flush_batch():
			nonlocal logged_tx
			if not pending_opus:
				return
			seq = next_seq()
			sealed = cipher.seal(seq, pack_voice_batch(pending_opus))
			pending_opus.clear()
			packet = _SEQ_STRUCT.pack(seq) + sealed
			if self.p2p_send is not None and self.p2p_send(packet):
				self.tx_count += 1
				if not logged_tx:
					logged_tx = True
					self.log.info("TH Toon Remote voice %s sending via P2P", stream)
					dlog("voice", f"first_tx path=P2P stream={stream} bytes={len(packet)}")
				return
			ws.send_binary(packet)
			self.tx_count += 1
			if not logged_tx:
				logged_tx = True
				self.log.info("TH Toon Remote voice %s sending via WSS", stream)
				dlog("voice", f"first_tx path=WSS stream={stream} bytes={len(packet)}")

		while not self.stop_event.is_set():
			now = time.monotonic()
			if getattr(ws, "last_rx", 0.0) > last_rx:
				last_rx = ws.last_rx
			if now - last_rx > VOICE_PONG_TIMEOUT:
				raise WebSocketError("Voice pong timeout")
			if now >= next_ping:
				ws.send_ping()
				next_ping = now + VOICE_PING_INTERVAL
			if device.capture:
				device.set_recording(not self.muted.is_set())
				for captured in device.capture_frames():
					if self.muted.is_set() or self.stop_event.is_set():
						pending_opus.clear()
						break
					for pcm in gate.feed(captured):
						pending_opus.append(codec.encode(pcm))
						if len(pending_opus) >= VOICE_BATCH_FRAMES:
							flush_batch()
					if not gate.speaking and pending_opus:
						flush_batch()
				# Drain pong/close/hint frames without blocking
				rx_frame = ws.recv(timeout=0.0)
				if rx_frame is not None:
					opcode, data = rx_frame
					if opcode == OPCODE_BINARY and len(data) > _SEQ_STRUCT.size:
						(seq,) = _SEQ_STRUCT.unpack_from(data, 0)
						plain = cipher.open(seq, data[_SEQ_STRUCT.size:])
						if plain is not None and ULAW_HINT in unpack_voice_batch(plain):
							if codec.switch_to_ulaw():
								pending_opus.clear()
								dlog("voice", f"switched_tx_codec codec=ulaw stream={stream}")
				time.sleep(0.01)
			else:
				muted = self.playback_muted.is_set()
				if muted and not was_muted:
					device._call("Reset")
					with self._jitter_lock:
						jitter.clear()
				was_muted = muted
				if not muted:
					with self._jitter_lock:
						device.play(playout)
				if getattr(codec, "saw_undecodable_opus", False):
					codec.saw_undecodable_opus = False
					if now - last_hint >= 2.0:
						send_ulaw_hint()
				frame = ws.recv(timeout=0.01)
				if frame is not None:
					opcode, data = frame
					if opcode == OPCODE_BINARY and len(data) > _SEQ_STRUCT.size and not self.playback_muted.is_set():
						(seq,) = _SEQ_STRUCT.unpack_from(data, 0)
						plain = cipher.open(seq, data[_SEQ_STRUCT.size:])
						if plain is not None:
							self.rx_count += 1
							self.last_rx_ts = time.monotonic()
							if not logged_rx:
								logged_rx = True
								self.log.info("TH Toon Remote voice %s receiving via WSS", stream)
								dlog("voice", f"first_rx path=WSS stream={stream} bytes={len(data)}")
							with self._jitter_lock:
								for idx, opus_frame in enumerate(unpack_voice_batch(plain)):
									if opus_frame == ULAW_HINT:
										continue
									jitter.add(seq * VOICE_BATCH_FRAMES + idx, opus_frame)
						elif not self._logged_decrypt_fail:
							self._logged_decrypt_fail = True
							self.log.warning("TH Toon Remote voice %s WSS decrypt failed (key mismatch?)", stream)
