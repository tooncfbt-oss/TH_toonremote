"""Stereo system audio capture (Hybrid Win11 Process Loopback / Win10 Device Loopback), Opus/u-law codecs, E2EE, and WinMM stereo playout."""

from array import array
import ctypes as ct
from ctypes import wintypes as wt
import math
import os
import struct
import sys
import threading
import time

try:
	from .crypto import TAG_SIZE, AesGcm, derive
	from .debuglog import dlog
	from .voice import (
		JitterBuffer,
		ULAW_MAGIC,
		_WaveFormat,
		_WaveHeader,
		_ensure_ulaw_tables,
		_lib as _opus_lib,
	)
except ImportError:  # loaded as plain modules in unit tests
	from crypto import TAG_SIZE, AesGcm, derive
	from debuglog import dlog
	from voice import (
		JitterBuffer,
		ULAW_MAGIC,
		_WaveFormat,
		_WaveHeader,
		_ensure_ulaw_tables,
		_lib as _opus_lib,
	)

SAMPLE_RATE = 48000
CHANNELS = 2
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 960 stereo frames
FRAME_BYTES = FRAME_SAMPLES * CHANNELS * 2  # 3840 bytes (16-bit stereo)
MEDIA_BITRATE = 96000
MAX_MEDIA_OPUS_PACKET = 1275

MEDIA_MAGIC = b"MED1"
MEDIA_SALT = b"toon-remote-media-v1"
MEDIA_KDF_ROUNDS = 100_000

CODEC_OPUS = 1
CODEC_ULAW = 2

_HEADER_STRUCT = struct.Struct("!4s4sQB")  # magic + 4-byte nonce_prefix + seq + codec_id


class MediaCipher:
	"""End-to-end AES-256-GCM cipher for MED1 system audio packets."""

	def __init__(self, key: str):
		self._box = AesGcm(derive(key, MEDIA_SALT, MEDIA_KDF_ROUNDS))
		self._prefix = os.urandom(4)

	def seal(self, seq: int, codec_id: int, payload: bytes) -> bytes:
		header = _HEADER_STRUCT.pack(MEDIA_MAGIC, self._prefix, seq, codec_id)
		nonce = self._prefix + struct.pack("!Q", seq)
		return header + self._box.encrypt(nonce, payload, aad=header)

	def open(self, packet: bytes) -> tuple[int, int, bytes] | None:
		if len(packet) <= _HEADER_STRUCT.size + TAG_SIZE:
			return None
		magic, prefix, seq, codec_id = _HEADER_STRUCT.unpack_from(packet, 0)
		if magic != MEDIA_MAGIC:
			return None
		header = packet[:_HEADER_STRUCT.size]
		nonce = prefix + struct.pack("!Q", seq)
		try:
			plain = self._box.decrypt(nonce, packet[_HEADER_STRUCT.size:], aad=header)
		except Exception:
			return None
		return seq, codec_id, plain


class StereoOpusEncoder:
	"""48 kHz stereo Opus encoder (OPUS_APPLICATION_AUDIO, 96 kbps, FEC)."""

	def __init__(self, bitrate: int = MEDIA_BITRATE):
		self.lib = _opus_lib()
		error = ct.c_int()
		self.handle = self.lib.opus_encoder_create(SAMPLE_RATE, CHANNELS, 2049, ct.byref(error))
		if error.value or not self.handle:
			raise OSError(f"opus_encoder_create(stereo) failed ({error.value})")
		for request, value in (
			(4002, bitrate),  # OPUS_SET_BITRATE
			(4004, 1105),     # OPUS_SET_MAX_BANDWIDTH: full band
			(4010, 6),        # OPUS_SET_COMPLEXITY
			(4012, 1),        # OPUS_SET_INBAND_FEC
			(4014, 5),        # OPUS_SET_PACKET_LOSS_PERC
		):
			self.lib.opus_encoder_ctl(ct.c_void_p(self.handle), ct.c_int(request), ct.c_int(value))
		self.out = ct.create_string_buffer(MAX_MEDIA_OPUS_PACKET)

	def encode(self, pcm: bytes) -> bytes:
		if not self.handle:
			raise OSError("StereoOpusEncoder is closed")
		if len(pcm) != FRAME_BYTES:
			raise ValueError(f"Expected {FRAME_BYTES} bytes of 48 kHz 16-bit stereo PCM")
		n = self.lib.opus_encode(self.handle, pcm, FRAME_SAMPLES, self.out, MAX_MEDIA_OPUS_PACKET)
		if n < 0:
			raise OSError(f"opus_encode(stereo) failed ({n})")
		return self.out.raw[:n]

	def close(self) -> None:
		handle, self.handle = self.handle, None
		if handle:
			self.lib.opus_encoder_destroy(ct.c_void_p(handle))


class StereoOpusDecoder:
	"""48 kHz stereo Opus decoder with PLC support."""

	def __init__(self):
		self.lib = _opus_lib()
		error = ct.c_int()
		self.handle = self.lib.opus_decoder_create(SAMPLE_RATE, CHANNELS, ct.byref(error))
		if error.value or not self.handle:
			raise OSError(f"opus_decoder_create(stereo) failed ({error.value})")
		self.out = ct.create_string_buffer(FRAME_BYTES)

	def decode(self, packet: bytes) -> bytes:
		if not self.handle:
			raise OSError("StereoOpusDecoder is closed")
		n = self.lib.opus_decode(self.handle, packet, len(packet), self.out, FRAME_SAMPLES, 0)
		if n < 0:
			raise OSError(f"opus_decode(stereo) failed ({n})")
		return self.out.raw[:n * CHANNELS * 2]

	def conceal(self) -> bytes:
		if not self.handle:
			return b"\x00" * FRAME_BYTES
		n = self.lib.opus_decode(self.handle, None, 0, self.out, FRAME_SAMPLES, 0)
		if n < 0:
			return b"\x00" * FRAME_BYTES
		return self.out.raw[:n * CHANNELS * 2]

	def close(self) -> None:
		handle, self.handle = self.handle, None
		if handle:
			self.lib.opus_decoder_destroy(ct.c_void_p(handle))


class StereoUlawEncoder:
	"""Pure-Python 16 kHz stereo G.711 u-law fallback when opus.dll is unavailable."""

	def __init__(self):
		self._enc, _ = _ensure_ulaw_tables()

	def encode(self, pcm: bytes) -> bytes:
		if len(pcm) != FRAME_BYTES:
			raise ValueError(f"Expected {FRAME_BYTES} bytes of 48 kHz 16-bit stereo PCM")
		samples = array("h")
		samples.frombytes(pcm)
		if sys.byteorder != "little":
			samples.byteswap()
		enc = self._enc
		out = bytearray(ULAW_MAGIC)
		# Downsample 48 kHz -> 16 kHz (step 3 stereo frames = 6 int16 values)
		for i in range(0, len(samples), 6):
			out.append(enc[samples[i] & 0xFFFF])
			out.append(enc[samples[i + 1] & 0xFFFF])
		return bytes(out)

	def close(self) -> None:
		pass


class StereoUlawDecoder:
	"""Pure-Python 16 kHz stereo u-law decoder upsampling 3x to 48 kHz stereo PCM."""

	def __init__(self):
		_, self._dec = _ensure_ulaw_tables()

	def decode(self, packet: bytes) -> bytes:
		if not packet.startswith(ULAW_MAGIC):
			return b"\x00" * FRAME_BYTES
		body = packet[len(ULAW_MAGIC):]
		dec = self._dec
		out = array("h")
		for i in range(0, len(body) - 1, 2):
			l = dec[body[i]]
			r = dec[body[i + 1]]
			out.extend((l, r, l, r, l, r))
		if sys.byteorder != "little":
			out.byteswap()
		raw = out.tobytes()
		if len(raw) < FRAME_BYTES:
			return raw + b"\x00" * (FRAME_BYTES - len(raw))
		return raw[:FRAME_BYTES]

	def close(self) -> None:
		pass


class SwitchableStereoEncoder:
	"""Uses StereoOpusEncoder when opus.dll is available and allowed, else StereoUlawEncoder."""

	def __init__(self, log=None, *, force_ulaw: bool = False):
		self._opus = None
		self._ulaw = StereoUlawEncoder()
		if not force_ulaw:
			try:
				self._opus = StereoOpusEncoder()
			except Exception as exc:
				if log is not None:
					log.warning("TH Toon Remote stereo opus.dll unavailable, using u-law fallback: %s", exc)

	@property
	def codec_id(self) -> int:
		return CODEC_OPUS if self._opus is not None else CODEC_ULAW

	def encode(self, pcm: bytes) -> tuple[int, bytes]:
		if self._opus is not None:
			return CODEC_OPUS, self._opus.encode(pcm)
		return CODEC_ULAW, self._ulaw.encode(pcm)

	def close(self) -> None:
		if self._opus is not None:
			self._opus.close()
			self._opus = None


def is_opus_available() -> bool:
	try:
		_opus_lib()
		return True
	except Exception:
		return False


class UniversalStereoDecoder:
	"""Decodes CODEC_OPUS or CODEC_ULAW stereo frames without feeding Opus bytes to u-law."""

	def __init__(self, log=None):
		self._opus = None
		self._ulaw = StereoUlawDecoder()
		try:
			self._opus = StereoOpusDecoder()
		except Exception as exc:
			if log is not None:
				log.warning("TH Toon Remote stereo opus.dll decoder unavailable: %s", exc)

	def decode(self, codec_id: int, payload: bytes) -> bytes:
		if codec_id == CODEC_OPUS:
			if self._opus is None:
				return b"\x00" * FRAME_BYTES
			return self._opus.decode(payload)
		if codec_id == CODEC_ULAW:
			return self._ulaw.decode(payload)
		return b"\x00" * FRAME_BYTES

	def conceal(self, last_codec_id: int) -> bytes:
		if last_codec_id == CODEC_OPUS and self._opus is not None:
			return self._opus.conceal()
		return b"\x00" * FRAME_BYTES

	def close(self) -> None:
		if self._opus is not None:
			self._opus.close()
			self._opus = None


class PcmTo48kStereo:
	"""Converts WASAPI PCM (float32, 16-bit, or 24-bit; 1..8 ch; any rate) to 48 kHz 16-bit stereo frames."""

	def __init__(self, src_rate: int, src_channels: int, bits_per_sample: int, is_float: bool):
		self.src_rate = max(8000, int(src_rate))
		self.src_channels = max(1, int(src_channels))
		self.bits_per_sample = int(bits_per_sample)
		self.is_float = bool(is_float)
		self._buf = bytearray()
		self._phase = 0.0
		self._prev_l = 0
		self._prev_r = 0

	@staticmethod
	def _clamp16(v: float) -> int:
		iv = int(v)
		if iv > 32767:
			return 32767
		if iv < -32768:
			return -32768
		return iv

	def _decode_to_stereo_int16(self, raw: bytes) -> array:
		ch = self.src_channels
		if self.is_float:
			floats = array("f")
			floats.frombytes(raw)
			if sys.byteorder != "little":
				floats.byteswap()
			n_frames = len(floats) // ch
			out = array("h")
			if ch == 1:
				for i in range(n_frames):
					s = self._clamp16(floats[i] * 32767.0)
					out.append(s)
					out.append(s)
			elif ch == 2:
				for i in range(0, n_frames * 2, 2):
					out.append(self._clamp16(floats[i] * 32767.0))
					out.append(self._clamp16(floats[i + 1] * 32767.0))
			else:
				for f in range(n_frames):
					base = f * ch
					c = floats[base + 2] * 0.7071 if ch >= 3 else 0.0
					out.append(self._clamp16((floats[base] + c) * 32767.0))
					out.append(self._clamp16((floats[base + 1] + c) * 32767.0))
			return out

		if self.bits_per_sample == 24:
			step = ch * 3
			n_frames = len(raw) // step
			out = array("h")
			for f in range(n_frames):
				base = f * step
				vals = []
				for c_idx in range(min(ch, 3)):
					off = base + c_idx * 3
					val = int.from_bytes(raw[off:off + 3], "little", signed=True) >> 8
					vals.append(val)
				if ch == 1:
					out.append(vals[0])
					out.append(vals[0])
				elif ch == 2:
					out.append(vals[0])
					out.append(vals[1])
				else:
					c = vals[2] * 0.7071
					out.append(self._clamp16(vals[0] + c))
					out.append(self._clamp16(vals[1] + c))
			return out

		if self.bits_per_sample == 32:
			ints32 = array("i")
			ints32.frombytes(raw)
			if sys.byteorder != "little":
				ints32.byteswap()
			n_frames = len(ints32) // ch
			out = array("h")
			if ch == 1:
				for i in range(n_frames):
					s = ints32[i] >> 16
					out.append(s)
					out.append(s)
			elif ch == 2:
				for i in range(0, n_frames * 2, 2):
					out.append(ints32[i] >> 16)
					out.append(ints32[i + 1] >> 16)
			else:
				for f in range(n_frames):
					base = f * ch
					c = (ints32[base + 2] >> 16) * 0.7071 if ch >= 3 else 0.0
					out.append(self._clamp16((ints32[base] >> 16) + c))
					out.append(self._clamp16((ints32[base + 1] >> 16) + c))
			return out

		# 16-bit signed PCM
		ints = array("h")
		ints.frombytes(raw)
		if sys.byteorder != "little":
			ints.byteswap()
		n_frames = len(ints) // ch
		if ch == 2:
			return ints
		out = array("h")
		if ch == 1:
			for i in range(n_frames):
				s = ints[i]
				out.append(s)
				out.append(s)
		else:
			for f in range(n_frames):
				base = f * ch
				c = ints[base + 2] * 0.7071 if ch >= 3 else 0.0
				out.append(self._clamp16(ints[base] + c))
				out.append(self._clamp16(ints[base + 1] + c))
		return out

	def convert(self, raw: bytes) -> list[bytes]:
		if not raw:
			return []
		if self.src_rate == SAMPLE_RATE and self.src_channels == 2 and not self.is_float and self.bits_per_sample == 16:
			self._buf.extend(raw)
		else:
			stereo = self._decode_to_stereo_int16(raw)
			n_frames = len(stereo) // 2
			if n_frames == 0:
				return []
			if self.src_rate == SAMPLE_RATE:
				if sys.byteorder != "little":
					stereo.byteswap()
				self._buf.extend(stereo.tobytes())
			else:
				ratio = self.src_rate / float(SAMPLE_RATE)
				pos = self._phase
				resampled = array("h")
				while pos < n_frames:
					idx = int(pos)
					frac = pos - idx
					if idx == 0:
						l0, r0 = self._prev_l, self._prev_r
						l1, r1 = stereo[0], stereo[1]
					else:
						l0, r0 = stereo[(idx - 1) * 2], stereo[(idx - 1) * 2 + 1]
						l1, r1 = stereo[idx * 2], stereo[idx * 2 + 1]
					resampled.append(self._clamp16(l0 + (l1 - l0) * frac))
					resampled.append(self._clamp16(r0 + (r1 - r0) * frac))
					pos += ratio
				self._phase = pos - n_frames
				self._prev_l = stereo[(n_frames - 1) * 2]
				self._prev_r = stereo[(n_frames - 1) * 2 + 1]
				if sys.byteorder != "little":
					resampled.byteswap()
				self._buf.extend(resampled.tobytes())

		frames: list[bytes] = []
		while len(self._buf) >= FRAME_BYTES:
			frames.append(bytes(self._buf[:FRAME_BYTES]))
			del self._buf[:FRAME_BYTES]
		return frames


class _StereoWaveOut:
	"""Dedicated 48 kHz 16-bit stereo WinMM waveOut device owned by the receiver worker thread."""

	def __init__(self, log=None):
		self.log = log
		self.handle = ct.c_void_p()
		self.buffers: list[tuple[_WaveHeader, ct.Array]] = []
		self.winmm = ct.WinDLL("winmm")
		open_fn = self.winmm.waveOutOpen
		open_fn.argtypes = (
			ct.POINTER(ct.c_void_p), ct.c_uint, ct.POINTER(_WaveFormat),
			ct.c_size_t, ct.c_size_t, ct.c_uint32,
		)
		open_fn.restype = ct.c_uint
		fmt = _WaveFormat(1, CHANNELS, SAMPLE_RATE, SAMPLE_RATE * CHANNELS * 2, CHANNELS * 2, 16, 0)
		err = open_fn(ct.byref(self.handle), 0xFFFFFFFF, ct.byref(fmt), 0, 0, 0)
		if err:
			raise OSError(err, "waveOutOpen(stereo)")
		try:
			for _ in range(8):
				data = ct.create_string_buffer(FRAME_BYTES)
				header = _WaveHeader(ct.addressof(data), FRAME_BYTES)
				self._call("PrepareHeader", header)
				self.buffers.append((header, data))
		except Exception:
			self.close()
			raise

	def _call(self, name: str, header: _WaveHeader | None = None) -> None:
		fn = getattr(self.winmm, "waveOut" + name)
		fn.restype = ct.c_uint
		if header is None:
			fn.argtypes = (ct.c_void_p,)
			err = fn(self.handle)
		else:
			fn.argtypes = (ct.c_void_p, ct.POINTER(_WaveHeader), ct.c_uint)
			err = fn(self.handle, ct.byref(header), ct.sizeof(header))
		if err:
			raise OSError(err, f"waveOut{name}")

	def queued(self) -> int:
		return sum(1 for header, _ in self.buffers if header.flags & 0x10)  # WHDR_INQUEUE

	def play(self, pcm: bytes) -> bool:
		for header, data in self.buffers:
			if not (header.flags & 0x10):
				n = min(len(pcm), FRAME_BYTES)
				ct.memmove(data, pcm, n)
				if n < FRAME_BYTES:
					ct.memset(ct.addressof(data) + n, 0, FRAME_BYTES - n)
				self._call("Write", header)
				return True
		return False

	def close(self) -> None:
		handle, self.handle = self.handle, None
		if not handle:
			return
		try:
			fn_reset = self.winmm.waveOutReset
			fn_reset.argtypes = (ct.c_void_p,)
			fn_reset.restype = ct.c_uint
			fn_reset(handle)
		except Exception:
			pass
		fn_unprep = self.winmm.waveOutUnprepareHeader
		fn_unprep.argtypes = (ct.c_void_p, ct.POINTER(_WaveHeader), ct.c_uint)
		fn_unprep.restype = ct.c_uint
		for header, _ in self.buffers:
			try:
				fn_unprep(handle, ct.byref(header), ct.sizeof(header))
			except Exception:
				pass
		self.buffers.clear()
		try:
			fn_close = self.winmm.waveOutClose
			fn_close.argtypes = (ct.c_void_p,)
			fn_close.restype = ct.c_uint
			fn_close(handle)
		except Exception:
			pass


# ---------------------------------------------------------------------------
# COM / WASAPI Loopback Capture (Win11 Process Loopback + Win10 Device Loopback)
# ---------------------------------------------------------------------------

class _GUID(ct.Structure):
	_fields_ = [
		("Data1", wt.DWORD),
		("Data2", wt.WORD),
		("Data3", wt.WORD),
		("Data4", ct.c_ubyte * 8),
	]

	@classmethod
	def from_str(cls, s: str) -> "_GUID":
		s = s.strip("{}").replace("-", "")
		d1 = int(s[0:8], 16)
		d2 = int(s[8:12], 16)
		d3 = int(s[12:16], 16)
		d4 = (ct.c_ubyte * 8)(*[int(s[16 + i * 2:18 + i * 2], 16) for i in range(8)])
		return cls(d1, d2, d3, d4)

	def equals(self, other: "_GUID") -> bool:
		return bytes(self) == bytes(other)


class _WAVEFORMATEX(ct.Structure):
	_pack_ = 1
	_fields_ = [
		("wFormatTag", wt.WORD),
		("nChannels", wt.WORD),
		("nSamplesPerSec", wt.DWORD),
		("nAvgBytesPerSec", wt.DWORD),
		("nBlockAlign", wt.WORD),
		("wBitsPerSample", wt.WORD),
		("cbSize", wt.WORD),
	]


class _WAVEFORMATEXTENSIBLE(ct.Structure):
	_pack_ = 1
	_fields_ = [
		("Format", _WAVEFORMATEX),
		("wValidBitsPerSample", wt.WORD),
		("dwChannelMask", wt.DWORD),
		("SubFormat", _GUID),
	]


class _AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(ct.Structure):
	_fields_ = [
		("TargetProcessId", wt.DWORD),
		("ProcessLoopbackMode", wt.DWORD),
	]


class _AUDIOCLIENT_ACTIVATION_PARAMS(ct.Structure):
	_fields_ = [
		("ActivationType", wt.DWORD),
		("ProcessLoopbackParams", _AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS),
	]


class _PROPVARIANT(ct.Structure):
	# Windows propidl.h: vt(2) + 3*WORD(6) + BLOB { ULONG cbSize; BYTE* pBlobData; }
	# 32-bit: 16 bytes total (cbSize @8, pBlobData @12); 64-bit: 24 bytes total (cbSize @8, pBlobData @16)
	_fields_ = [
		("vt", wt.WORD),
		("wReserved1", wt.WORD),
		("wReserved2", wt.WORD),
		("wReserved3", wt.WORD),
		("cbSize", wt.ULONG),
		("pBlobData", ct.c_void_p),
	]


_IID_IUnknown = _GUID.from_str("00000000-0000-0000-C000-000000000046")
_IID_IAgileObject = _GUID.from_str("94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90")
_IID_IActivateAudioInterfaceCompletionHandler = _GUID.from_str("41D949AB-9862-444A-80F6-C261334DA5EB")
_CLSID_MMDeviceEnumerator = _GUID.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDeviceEnumerator = _GUID.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAudioClient = _GUID.from_str("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
_IID_IAudioCaptureClient = _GUID.from_str("C8ADBD64-E71E-48A0-A4DE-185C395CD317")
_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = _GUID.from_str("00000003-0000-0010-8000-00AA00389B71")

_VT_BLOB = 65
_AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
_PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE = 1
_AUDCLNT_SHAREMODE_SHARED = 0
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
_AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
_CLSCTX_ALL = 23


def _com_vtable_fn(obj_ptr: ct.c_void_p, index: int, restype, *argtypes):
	vtable = ct.cast(obj_ptr, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
	proto = ct.WINFUNCTYPE(restype, ct.c_void_p, *argtypes)
	return proto(vtable[index])


def _com_release(ptr: ct.c_void_p | None) -> None:
	if ptr and ptr.value:
		try:
			fn = _com_vtable_fn(ptr, 2, wt.ULONG)
			fn(ptr)
		except Exception:
			pass


_HANDLER_LOCK = threading.Lock()
_ACTIVE_HANDLERS: set["_CompletionHandlerCOM"] = set()


class _CompletionHandlerCOM:
	"""Minimal COM object implementing IActivateAudioInterfaceCompletionHandler + IAgileObject."""

	def __init__(self, on_complete):
		self._refcount = 1
		self._on_complete = on_complete
		with _HANDLER_LOCK:
			_ACTIVE_HANDLERS.add(self)

		qi_proto = ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, ct.POINTER(_GUID), ct.POINTER(ct.c_void_p))
		addref_proto = ct.WINFUNCTYPE(wt.ULONG, ct.c_void_p)
		release_proto = ct.WINFUNCTYPE(wt.ULONG, ct.c_void_p)
		completed_proto = ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, ct.c_void_p)

		def _qi(this, riid, ppv):
			if not ppv:
				return -2147467261  # E_POINTER
			guid = riid.contents
			if (
				guid.equals(_IID_IUnknown)
				or guid.equals(_IID_IAgileObject)
				or guid.equals(_IID_IActivateAudioInterfaceCompletionHandler)
			):
				ppv[0] = this
				with _HANDLER_LOCK:
					self._refcount += 1
				return 0  # S_OK
			ppv[0] = None
			return -2147467262  # E_NOINTERFACE

		def _addref(_this):
			with _HANDLER_LOCK:
				self._refcount += 1
				return self._refcount

		def _release(_this):
			with _HANDLER_LOCK:
				self._refcount -= 1
				rc = self._refcount
				if rc <= 0:
					_ACTIVE_HANDLERS.discard(self)
				return max(0, rc)

		def _completed(_this, operation_ptr):
			try:
				self._on_complete(operation_ptr)
			except Exception:
				pass
			return 0

		self._cbs = [
			qi_proto(_qi),
			addref_proto(_addref),
			release_proto(_release),
			completed_proto(_completed),
		]
		vtable_type = ct.c_void_p * 4
		self._vtable = vtable_type(*[ct.cast(cb, ct.c_void_p).value for cb in self._cbs])
		self._obj = ct.c_void_p(ct.addressof(self._vtable))
		self.ptr = ct.c_void_p(ct.addressof(self._obj))

	def release_initial_ref(self) -> None:
		with _HANDLER_LOCK:
			self._refcount -= 1
			if self._refcount <= 0:
				_ACTIVE_HANDLERS.discard(self)


class WasapiLoopbackCapture:
	"""Worker-thread-only WASAPI capture supporting Win11 Process Loopback (exclude NVDA) and Win10 Device Loopback."""

	def __init__(self, *, allow_process_loopback: bool = True, log=None):
		self.allow_process_loopback = allow_process_loopback
		self.log = log
		self.mode = "device"
		self.converter: PcmTo48kStereo | None = None
		self._com_init = False
		self._ole32 = ct.WinDLL("ole32")
		self._ole32.CoInitializeEx.argtypes = (ct.c_void_p, wt.DWORD)
		self._ole32.CoInitializeEx.restype = ct.c_long
		self._ole32.CoUninitialize.argtypes = ()
		self._ole32.CoUninitialize.restype = None
		self._ole32.CoTaskMemFree.argtypes = (ct.c_void_p,)
		self._ole32.CoTaskMemFree.restype = None
		self._enumerator = ct.c_void_p()
		self._device = ct.c_void_p()
		self._audio_client = ct.c_void_p()
		self._capture_client = ct.c_void_p()
		self._fn_next_packet = None
		self._fn_get_buffer = None
		self._fn_release_buffer = None
		self._started = False

	def start(self) -> str:
		hr = self._ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED on worker thread
		if hr in (0, 1):  # S_OK or S_FALSE
			self._com_init = True
		elif hr != -2147417850:  # RPC_E_CHANGED_MODE
			raise OSError(f"CoInitializeEx failed (0x{hr & 0xFFFFFFFF:08X})")

		if self.allow_process_loopback and sys.getwindowsversion().build >= 20348:
			try:
				self._open_process_loopback()
				return self.mode
			except Exception as exc:
				if self.log is not None:
					self.log.warning("Win11 Process Loopback unavailable, falling back to device loopback: %s", exc)
				self._release_interfaces()

		self._open_device_loopback()
		return self.mode

	def _open_process_loopback(self) -> None:
		mmdevapi = ct.WinDLL("mmdevapi")
		activate_async = mmdevapi.ActivateAudioInterfaceAsync
		activate_async.argtypes = (
			wt.LPCWSTR,
			ct.POINTER(_GUID),
			ct.POINTER(_PROPVARIANT),
			ct.c_void_p,
			ct.POINTER(ct.c_void_p),
		)
		activate_async.restype = ct.c_long

		params = _AUDIOCLIENT_ACTIVATION_PARAMS()
		params.ActivationType = _AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
		params.ProcessLoopbackParams.TargetProcessId = os.getpid()
		params.ProcessLoopbackParams.ProcessLoopbackMode = _PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE

		prop = _PROPVARIANT()
		prop.vt = _VT_BLOB
		prop.cbSize = ct.sizeof(params)
		prop.pBlobData = ct.addressof(params)

		done_event = threading.Event()
		state_lock = threading.Lock()
		timed_out = False
		result_holder: dict[str, object] = {}

		def on_complete(op_ptr):
			try:
				op = ct.c_void_p(op_ptr)
				hr_activate = ct.c_long()
				unk = ct.c_void_p()
				# IActivateAudioInterfaceAsyncOperation::GetActivateResult (vtable index 3)
				get_res = _com_vtable_fn(op, 3, ct.c_long, ct.POINTER(ct.c_long), ct.POINTER(ct.c_void_p))
				hr_call = get_res(op, ct.byref(hr_activate), ct.byref(unk))
				with state_lock:
					if timed_out:
						_com_release(unk)
						return
					result_holder["hr_call"] = hr_call
					result_holder["hr_activate"] = hr_activate.value
					result_holder["unk"] = unk
			except Exception as exc:
				with state_lock:
					if not timed_out:
						result_holder["exc"] = exc
			finally:
				done_event.set()

		handler = _CompletionHandlerCOM(on_complete)
		async_op = ct.c_void_p()
		try:
			hr = activate_async(
				"VAD\\Process_Loopback",
				ct.byref(_IID_IAudioClient),
				ct.byref(prop),
				handler.ptr,
				ct.byref(async_op),
			)
			if hr < 0:
				raise OSError(f"ActivateAudioInterfaceAsync failed (0x{hr & 0xFFFFFFFF:08X})")

			if not done_event.wait(3.0):
				with state_lock:
					timed_out = True
				raise TimeoutError("ActivateAudioInterfaceAsync timed out")
			if "exc" in result_holder:
				raise result_holder["exc"]  # type: ignore[misc]
			hr_call = int(result_holder.get("hr_call", -1))  # type: ignore[arg-type]
			hr_act = int(result_holder.get("hr_activate", -1))  # type: ignore[arg-type]
			unk = result_holder.get("unk")
			if hr_call < 0 or hr_act < 0 or not isinstance(unk, ct.c_void_p) or not unk.value:
				raise OSError(f"GetActivateResult failed (call=0x{hr_call & 0xFFFFFFFF:08X}, act=0x{hr_act & 0xFFFFFFFF:08X})")
			try:
				qi = _com_vtable_fn(unk, 0, ct.c_long, ct.POINTER(_GUID), ct.POINTER(ct.c_void_p))
				hr_qi = qi(unk, ct.byref(_IID_IAudioClient), ct.byref(self._audio_client))
				if hr_qi < 0 or not self._audio_client.value:
					raise OSError(f"QueryInterface(IAudioClient) failed (0x{hr_qi & 0xFFFFFFFF:08X})")
			finally:
				_com_release(unk)
		finally:
			_com_release(async_op)
			handler.release_initial_ref()

		# Process loopback does NOT support GetMixFormat(); pass explicit 48 kHz 16-bit stereo format
		wfx = _WAVEFORMATEX(1, CHANNELS, SAMPLE_RATE, SAMPLE_RATE * CHANNELS * 2, CHANNELS * 2, 16, 0)
		flags = _AUDCLNT_STREAMFLAGS_LOOPBACK | _AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | _AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
		init_fn = _com_vtable_fn(
			self._audio_client, 3, ct.c_long,
			ct.c_int, wt.DWORD, ct.c_int64, ct.c_int64, ct.POINTER(_WAVEFORMATEX), ct.c_void_p,
		)
		hr_init = init_fn(self._audio_client, _AUDCLNT_SHAREMODE_SHARED, flags, 1_000_000, 0, ct.byref(wfx), None)
		if hr_init < 0:
			raise OSError(f"IAudioClient::Initialize(process_loopback) failed (0x{hr_init & 0xFFFFFFFF:08X})")

		self.converter = PcmTo48kStereo(SAMPLE_RATE, CHANNELS, 16, False)
		self._setup_capture_and_start()
		self.mode = "process_exclude"

	def _open_device_loopback(self) -> None:
		co_create = self._ole32.CoCreateInstance
		co_create.argtypes = (
			ct.POINTER(_GUID), ct.c_void_p, wt.DWORD, ct.POINTER(_GUID), ct.POINTER(ct.c_void_p),
		)
		co_create.restype = ct.c_long
		hr = co_create(
			ct.byref(_CLSID_MMDeviceEnumerator), None, _CLSCTX_ALL,
			ct.byref(_IID_IMMDeviceEnumerator), ct.byref(self._enumerator),
		)
		if hr < 0 or not self._enumerator.value:
			raise OSError(f"CoCreateInstance(MMDeviceEnumerator) failed (0x{hr & 0xFFFFFFFF:08X})")

		# IMMDeviceEnumerator::GetDefaultAudioEndpoint (vtable 4)
		get_default = _com_vtable_fn(self._enumerator, 4, ct.c_long, ct.c_int, ct.c_int, ct.POINTER(ct.c_void_p))
		hr = get_default(self._enumerator, 0, 0, ct.byref(self._device))  # eRender, eConsole
		if hr < 0 or not self._device.value:
			raise OSError(f"GetDefaultAudioEndpoint failed (0x{hr & 0xFFFFFFFF:08X})")

		# IMMDevice::Activate (vtable 3)
		activate = _com_vtable_fn(
			self._device, 3, ct.c_long,
			ct.POINTER(_GUID), wt.DWORD, ct.c_void_p, ct.POINTER(ct.c_void_p),
		)
		hr = activate(self._device, ct.byref(_IID_IAudioClient), _CLSCTX_ALL, None, ct.byref(self._audio_client))
		if hr < 0 or not self._audio_client.value:
			raise OSError(f"IMMDevice::Activate(IAudioClient) failed (0x{hr & 0xFFFFFFFF:08X})")

		# IAudioClient::GetMixFormat (vtable 8)
		pwfx = ct.c_void_p()
		get_mix = _com_vtable_fn(self._audio_client, 8, ct.c_long, ct.POINTER(ct.c_void_p))
		hr = get_mix(self._audio_client, ct.byref(pwfx))
		if hr < 0 or not pwfx.value:
			raise OSError(f"GetMixFormat failed (0x{hr & 0xFFFFFFFF:08X})")
		try:
			wfx = ct.cast(pwfx, ct.POINTER(_WAVEFORMATEX)).contents
			is_float = wfx.wFormatTag == 3
			if wfx.wFormatTag == 0xFFFE and wfx.cbSize >= 22:
				ext = ct.cast(pwfx, ct.POINTER(_WAVEFORMATEXTENSIBLE)).contents
				is_float = ext.SubFormat.equals(_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)
			self.converter = PcmTo48kStereo(wfx.nSamplesPerSec, wfx.nChannels, wfx.wBitsPerSample, is_float)

			init_fn = _com_vtable_fn(
				self._audio_client, 3, ct.c_long,
				ct.c_int, wt.DWORD, ct.c_int64, ct.c_int64, ct.c_void_p, ct.c_void_p,
			)
			hr = init_fn(self._audio_client, _AUDCLNT_SHAREMODE_SHARED, _AUDCLNT_STREAMFLAGS_LOOPBACK, 1_000_000, 0, pwfx, None)
			if hr < 0:
				raise OSError(f"IAudioClient::Initialize(device_loopback) failed (0x{hr & 0xFFFFFFFF:08X})")
		finally:
			self._ole32.CoTaskMemFree(pwfx)

		self._setup_capture_and_start()
		self.mode = "device"

	def _setup_capture_and_start(self) -> None:
		# IAudioClient::GetService (vtable 14)
		get_service = _com_vtable_fn(
			self._audio_client, 14, ct.c_long, ct.POINTER(_GUID), ct.POINTER(ct.c_void_p),
		)
		hr = get_service(self._audio_client, ct.byref(_IID_IAudioCaptureClient), ct.byref(self._capture_client))
		if hr < 0 or not self._capture_client.value:
			raise OSError(f"GetService(IAudioCaptureClient) failed (0x{hr & 0xFFFFFFFF:08X})")

		self._fn_get_buffer = _com_vtable_fn(
			self._capture_client, 3, ct.c_long,
			ct.POINTER(ct.c_void_p), ct.POINTER(wt.UINT), ct.POINTER(wt.DWORD),
			ct.POINTER(ct.c_uint64), ct.POINTER(ct.c_uint64),
		)
		self._fn_release_buffer = _com_vtable_fn(self._capture_client, 4, ct.c_long, wt.UINT)
		self._fn_next_packet = _com_vtable_fn(self._capture_client, 5, ct.c_long, ct.POINTER(wt.UINT))

		# IAudioClient::Start (vtable 10)
		start_fn = _com_vtable_fn(self._audio_client, 10, ct.c_long)
		hr = start_fn(self._audio_client)
		if hr < 0:
			raise OSError(f"IAudioClient::Start failed (0x{hr & 0xFFFFFFFF:08X})")
		self._started = True

	def read_pcm_48k_stereo(self) -> list[bytes]:
		if not self._started or self.converter is None:
			return []
		frames_out: list[bytes] = []
		pkt_size = wt.UINT(0)
		hr = self._fn_next_packet(self._capture_client, ct.byref(pkt_size))
		if hr < 0:
			raise OSError(f"GetNextPacketSize failed (0x{hr & 0xFFFFFFFF:08X})")
		block_align = self.converter.src_channels * (self.converter.bits_per_sample // 8)
		while pkt_size.value > 0:
			data_ptr = ct.c_void_p()
			num_frames = wt.UINT(0)
			flags = wt.DWORD(0)
			hr = self._fn_get_buffer(
				self._capture_client, ct.byref(data_ptr), ct.byref(num_frames), ct.byref(flags), None, None,
			)
			if hr < 0:
				raise OSError(f"GetBuffer failed (0x{hr & 0xFFFFFFFF:08X})")
			try:
				nbytes = num_frames.value * block_align
				if nbytes > 0:
					if flags.value & 0x2:  # AUDCLNT_BUFFERFLAGS_SILENT
						raw = b"\x00" * nbytes
					elif data_ptr.value:
						raw = ct.string_at(data_ptr.value, nbytes)
					else:
						raw = b""
					if raw:
						frames_out.extend(self.converter.convert(raw))
			finally:
				self._fn_release_buffer(self._capture_client, num_frames.value)
			hr = self._fn_next_packet(self._capture_client, ct.byref(pkt_size))
			if hr < 0:
				raise OSError(f"GetNextPacketSize failed (0x{hr & 0xFFFFFFFF:08X})")
		return frames_out

	def _release_interfaces(self) -> None:
		if self._started and self._audio_client.value:
			try:
				stop_fn = _com_vtable_fn(self._audio_client, 11, ct.c_long)
				stop_fn(self._audio_client)
			except Exception:
				pass
			self._started = False
		_com_release(self._capture_client)
		self._capture_client = ct.c_void_p()
		_com_release(self._audio_client)
		self._audio_client = ct.c_void_p()
		_com_release(self._device)
		self._device = ct.c_void_p()
		_com_release(self._enumerator)
		self._enumerator = ct.c_void_p()
		self._fn_next_packet = None
		self._fn_get_buffer = None
		self._fn_release_buffer = None

	def close(self) -> None:
		self._release_interfaces()
		if self._com_init:
			try:
				self._ole32.CoUninitialize()
			except Exception:
				pass
			self._com_init = False


# ---------------------------------------------------------------------------
# Worker-thread Sender & Receiver
# ---------------------------------------------------------------------------

class MediaAudioSender:
	"""Captures system audio on a worker thread, encodes stereo Opus/u-law, seals with E2EE, and sends over P2P."""

	def __init__(self, key: str, p2p_send, log=None, *, allow_opus: bool = True, on_started=None, on_stopped=None, on_error=None):
		self.key = key
		self.p2p_send = p2p_send
		self.log = log
		self.allow_opus = allow_opus
		self.on_started = on_started
		self.on_stopped = on_stopped
		self.on_error = on_error
		self._stop = threading.Event()
		self._thread: threading.Thread | None = None
		self.seq = time.time_ns() // 1000
		self.tx_count = 0

	def start(self) -> None:
		if self._thread is not None:
			return
		self._stop.clear()
		self._thread = threading.Thread(target=self._run, name="THToonRemoteMediaSender", daemon=True)
		self._thread.start()

	def stop(self) -> None:
		self._stop.set()
		self._thread = None

	def _run(self) -> None:
		winmm = ct.WinDLL("winmm")
		winmm.timeBeginPeriod.argtypes = (wt.UINT,)
		winmm.timeBeginPeriod.restype = wt.UINT
		winmm.timeEndPeriod.argtypes = (wt.UINT,)
		winmm.timeEndPeriod.restype = wt.UINT
		timer_set = winmm.timeBeginPeriod(1) == 0
		capture: WasapiLoopbackCapture | None = None
		encoder: SwitchableStereoEncoder | None = None
		try:
			cipher = MediaCipher(self.key)
			capture = WasapiLoopbackCapture(allow_process_loopback=True, log=self.log)
			mode = capture.start()
			encoder = SwitchableStereoEncoder(log=self.log, force_ulaw=not self.allow_opus)
			dlog("media", f"sender_started mode={mode} codec={encoder.codec_id}")
			if self.on_started is not None:
				self.on_started(mode)

			while not self._stop.is_set():
				frames = capture.read_pcm_48k_stereo()
				if not frames:
					self._stop.wait(0.008)
					continue
				for pcm in frames:
					if self._stop.is_set():
						break
					codec_id, encoded = encoder.encode(pcm)
					self.seq += 1
					pkt = cipher.seal(self.seq, codec_id, encoded)
					if self.p2p_send(pkt):
						self.tx_count += 1
		except Exception as exc:
			dlog("media", f"sender_error {type(exc).__name__}: {exc}")
			if self.log is not None:
				self.log.warning("TH Toon Remote media sender error", exc_info=True)
			if not self._stop.is_set():
				if self.on_error is not None:
					self.on_error(str(exc))
				elif self.on_stopped is not None:
					self.on_stopped(str(exc))
		finally:
			if encoder is not None:
				encoder.close()
			if capture is not None:
				capture.close()
			if timer_set:
				try:
					winmm.timeEndPeriod(1)
				except Exception:
					pass
			dlog("media", f"sender_stopped tx={self.tx_count}")


class MediaAudioReceiver:
	"""Buffers incoming MED1 packets from P2P thread and plays stereo PCM on a worker thread."""

	def __init__(self, key: str, log=None, *, on_error=None):
		self.key = key
		self.log = log
		self.on_error = on_error
		self._stop = threading.Event()
		self._thread: threading.Thread | None = None
		self._jitter = JitterBuffer(start_frames=2, max_frames=8)
		self._jitter_lock = threading.Lock()
		self._cipher: MediaCipher | None = None
		self.rx_count = 0

	def start(self) -> None:
		if self._thread is not None:
			return
		self._stop.clear()
		self._thread = threading.Thread(target=self._run, name="THToonRemoteMediaReceiver", daemon=True)
		self._thread.start()

	def stop(self) -> None:
		self._stop.set()
		self._thread = None

	def feed_packet(self, data: bytes) -> None:
		cipher = self._cipher
		if cipher is None or self._stop.is_set():
			return
		opened = cipher.open(data)
		if opened is None:
			return
		seq, codec_id, payload = opened
		with self._jitter_lock:
			self._jitter.add(seq, (codec_id, payload))
		self.rx_count += 1

	def _run(self) -> None:
		winmm = ct.WinDLL("winmm")
		winmm.timeBeginPeriod.argtypes = (wt.UINT,)
		winmm.timeBeginPeriod.restype = wt.UINT
		winmm.timeEndPeriod.argtypes = (wt.UINT,)
		winmm.timeEndPeriod.restype = wt.UINT
		timer_set = winmm.timeBeginPeriod(1) == 0
		wave_out: _StereoWaveOut | None = None
		decoder: UniversalStereoDecoder | None = None
		last_codec_id: int | None = None
		conceal_streak = 0
		try:
			self._cipher = MediaCipher(self.key)
			decoder = UniversalStereoDecoder(log=self.log)
			wave_out = _StereoWaveOut(log=self.log)
			dlog("media", "receiver_started")
			while not self._stop.is_set():
				played = False
				while wave_out.queued() < 6 and not self._stop.is_set():
					with self._jitter_lock:
						item = self._jitter.pop()
					if item is None:
						if last_codec_id is not None and wave_out.queued() <= 1 and conceal_streak < 2:
							pcm = decoder.conceal(last_codec_id)
							wave_out.play(pcm)
							conceal_streak += 1
							played = True
						break
					conceal_streak = 0
					codec_id, payload = item
					last_codec_id = codec_id
					pcm = decoder.decode(codec_id, payload)
					wave_out.play(pcm)
					played = True
				if not played:
					self._stop.wait(0.005)
		except Exception as exc:
			dlog("media", f"receiver_error {type(exc).__name__}: {exc}")
			if self.log is not None:
				self.log.warning("TH Toon Remote media receiver error", exc_info=True)
			if not self._stop.is_set() and self.on_error is not None:
				self.on_error(str(exc))
		finally:
			self._cipher = None
			if decoder is not None:
				decoder.close()
			if wave_out is not None:
				wave_out.close()
			if timer_set:
				try:
					winmm.timeEndPeriod(1)
				except Exception:
					pass
			dlog("media", f"receiver_stopped rx={self.rx_count}")
