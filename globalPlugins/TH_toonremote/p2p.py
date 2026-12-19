"""WebRTC DataChannel P2P transport via libdatachannel (ctypes, no NVDA dependencies)."""

import ctypes as ct
import os
import struct
import threading
import time
from typing import Callable

try:
	from .debuglog import dlog
except ImportError:
	from debuglog import dlog

LIB_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "lib"))
# 64-bit NVDA (2025.1+) uses lib/datachannel.dll; 32-bit NVDA (2024.1) uses lib/x86/datachannel.dll
if struct.calcsize("P") == 8:
	DLL_DIR = LIB_DIR
else:
	DLL_DIR = os.path.join(LIB_DIR, "x86")
DATACHANNEL_DLL = os.path.join(DLL_DIR, "datachannel.dll")

RTC_NEW = 0
RTC_CONNECTING = 1
RTC_CONNECTED = 2
RTC_DISCONNECTED = 3
RTC_FAILED = 4
RTC_CLOSED = 5

DEFAULT_ICE_SERVERS = [
	"stun:stun.cloudflare.com:3478",
	"stun:stun.l.google.com:19302",
]


class _RtcConfiguration(ct.Structure):
	_fields_ = [
		("iceServers", ct.POINTER(ct.c_char_p)),
		("iceServersCount", ct.c_int),
		("proxyServer", ct.c_char_p),
		("bindAddress", ct.c_char_p),
		("certificateType", ct.c_int),
		("certificatePemFile", ct.c_char_p),
		("keyPemFile", ct.c_char_p),
		("keyPemPass", ct.c_char_p),
		("iceTransportPolicy", ct.c_int),
		("enableIceTcp", ct.c_bool),
		("enableIceUdpMux", ct.c_bool),
		("disableAutoNegotiation", ct.c_bool),
		("forceMediaTransport", ct.c_bool),
		("portRangeBegin", ct.c_uint16),
		("portRangeEnd", ct.c_uint16),
		("mtu", ct.c_int),
		("maxMessageSize", ct.c_int),
		("disableFingerprintVerification", ct.c_bool),
	]


class _RtcReliability(ct.Structure):
	_fields_ = [
		("unordered", ct.c_bool),
		("unreliable", ct.c_bool),
		("maxPacketLifeTime", ct.c_uint),
		("maxRetransmits", ct.c_uint),
	]


class _RtcDataChannelInit(ct.Structure):
	_fields_ = [
		("reliability", _RtcReliability),
		("protocol", ct.c_char_p),
		("negotiated", ct.c_bool),
		("manualStream", ct.c_bool),
		("stream", ct.c_uint16),
	]


_LOCAL_DESC_CB = ct.CFUNCTYPE(None, ct.c_int, ct.c_char_p, ct.c_char_p, ct.c_void_p)
_LOCAL_CAND_CB = ct.CFUNCTYPE(None, ct.c_int, ct.c_char_p, ct.c_char_p, ct.c_void_p)
_STATE_CB = ct.CFUNCTYPE(None, ct.c_int, ct.c_int, ct.c_void_p)
_DC_CB = ct.CFUNCTYPE(None, ct.c_int, ct.c_int, ct.c_void_p)
_OPEN_CB = ct.CFUNCTYPE(None, ct.c_int, ct.c_void_p)
_CLOSED_CB = ct.CFUNCTYPE(None, ct.c_int, ct.c_void_p)
_MSG_CB = ct.CFUNCTYPE(None, ct.c_int, ct.c_void_p, ct.c_int, ct.c_void_p)

_rtc = None
_rtc_error: OSError | None = None
_rtc_lock = threading.Lock()


def _lib():
	global _rtc, _rtc_error
	with _rtc_lock:
		if _rtc_error is not None:
			raise _rtc_error
		if _rtc is None:
			try:
				if hasattr(os, "add_dll_directory") and os.path.isdir(DLL_DIR):
					os.add_dll_directory(DLL_DIR)
				lib = ct.CDLL(DATACHANNEL_DLL)
			except OSError as exc:
				_rtc_error = exc
				raise
			lib.rtcCreatePeerConnection.argtypes = (ct.POINTER(_RtcConfiguration),)
			lib.rtcCreatePeerConnection.restype = ct.c_int
			lib.rtcDeletePeerConnection.argtypes = (ct.c_int,)
			lib.rtcDeletePeerConnection.restype = ct.c_int
			lib.rtcSetLocalDescriptionCallback.argtypes = (ct.c_int, _LOCAL_DESC_CB)
			lib.rtcSetLocalDescriptionCallback.restype = ct.c_int
			lib.rtcSetLocalCandidateCallback.argtypes = (ct.c_int, _LOCAL_CAND_CB)
			lib.rtcSetLocalCandidateCallback.restype = ct.c_int
			lib.rtcSetStateChangeCallback.argtypes = (ct.c_int, _STATE_CB)
			lib.rtcSetStateChangeCallback.restype = ct.c_int
			lib.rtcSetDataChannelCallback.argtypes = (ct.c_int, _DC_CB)
			lib.rtcSetDataChannelCallback.restype = ct.c_int
			lib.rtcSetRemoteDescription.argtypes = (ct.c_int, ct.c_char_p, ct.c_char_p)
			lib.rtcSetRemoteDescription.restype = ct.c_int
			lib.rtcAddRemoteCandidate.argtypes = (ct.c_int, ct.c_char_p, ct.c_char_p)
			lib.rtcAddRemoteCandidate.restype = ct.c_int
			lib.rtcCreateDataChannel.argtypes = (ct.c_int, ct.c_char_p)
			lib.rtcCreateDataChannel.restype = ct.c_int
			lib.rtcCreateDataChannelEx.argtypes = (ct.c_int, ct.c_char_p, ct.POINTER(_RtcDataChannelInit))
			lib.rtcCreateDataChannelEx.restype = ct.c_int
			lib.rtcDeleteDataChannel.argtypes = (ct.c_int,)
			lib.rtcDeleteDataChannel.restype = ct.c_int
			lib.rtcGetDataChannelLabel.argtypes = (ct.c_int, ct.c_char_p, ct.c_int)
			lib.rtcGetDataChannelLabel.restype = ct.c_int
			lib.rtcIsOpen.argtypes = (ct.c_int,)
			lib.rtcIsOpen.restype = ct.c_bool
			lib.rtcSetOpenCallback.argtypes = (ct.c_int, _OPEN_CB)
			lib.rtcSetOpenCallback.restype = ct.c_int
			lib.rtcSetClosedCallback.argtypes = (ct.c_int, _CLOSED_CB)
			lib.rtcSetClosedCallback.restype = ct.c_int
			lib.rtcSetMessageCallback.argtypes = (ct.c_int, _MSG_CB)
			lib.rtcSetMessageCallback.restype = ct.c_int
			lib.rtcSendMessage.argtypes = (ct.c_int, ct.c_void_p, ct.c_int)
			lib.rtcSendMessage.restype = ct.c_int
			lib.rtcGetBufferedAmount.argtypes = (ct.c_int,)
			lib.rtcGetBufferedAmount.restype = ct.c_int
			_rtc = lib
	return _rtc


class P2PPeer:
	"""Manages a WebRTC PeerConnection with 'file' (reliable), 'control' (reliable), and 'voice' (unreliable) DataChannels."""

	def __init__(
		self,
		*,
		is_offerer: bool,
		send_signal: Callable[[dict], None],
		on_mode_change: Callable[[str], None],
		on_voice_data: Callable[[bytes], None],
		on_file_message: Callable[[bytes | str], None],
		on_control_message: Callable[[str], None] | None = None,
		on_voice_ready_change: Callable[[bool], None] | None = None,
		log=None,
		ice_servers: list[str] | None = None,
	) -> None:
		self.is_offerer = is_offerer
		self._send_signal = send_signal
		self._on_mode_change = on_mode_change
		self._on_voice_data = on_voice_data
		self._on_file_message = on_file_message
		self._on_control_message = on_control_message
		self._on_voice_ready_change = on_voice_ready_change
		self._log = log
		self._ice_servers = DEFAULT_ICE_SERVERS if ice_servers is None else ice_servers

		self._lock = threading.RLock()
		self._closed = False
		self._pc = 0
		self._file_dc = 0
		self._voice_dc = 0
		self._control_dc = 0
		self._file_open = False
		self._voice_open = False
		self._control_open = False
		self._control_peer_ready = False
		self._active = False
		self._dead = False
		self._logged_ctrl_tx = False
		self._logged_ctrl_rx = False
		self._local_cand_types: dict[str, int] = {}
		self._remote_cand_types: dict[str, int] = {}
		self.started_at = time.monotonic()
		self._callbacks: list[object] = []
		self._lib = _lib()

	@property
	def is_dead(self) -> bool:
		with self._lock:
			return self._closed or self._dead

	@property
	def is_file_ready(self) -> bool:
		with self._lock:
			return not self._closed and self._file_open and self._file_dc > 0

	@property
	def is_voice_ready(self) -> bool:
		with self._lock:
			return not self._closed and self._voice_open and self._voice_dc > 0

	@property
	def is_control_ready(self) -> bool:
		with self._lock:
			return not self._closed and self._control_open and self._control_peer_ready and self._control_dc > 0

	def start(self) -> None:
		with self._lock:
			if self._closed or self._pc > 0:
				return
			cfg = _RtcConfiguration()
			if self._ice_servers:
				arr_type = ct.c_char_p * len(self._ice_servers)
				encoded = [s.encode("utf-8") for s in self._ice_servers]
				self._ice_arr = arr_type(*encoded)
				cfg.iceServers = self._ice_arr
				cfg.iceServersCount = len(self._ice_servers)
			cfg.maxMessageSize = 1048576  # 1 MiB

			pc = self._lib.rtcCreatePeerConnection(ct.byref(cfg))
			if pc <= 0:
				raise OSError(f"rtcCreatePeerConnection failed ({pc})")
			self._pc = pc
			dlog("p2p", f"start offerer={self.is_offerer} ice={len(self._ice_servers)}")

			cb_desc = _LOCAL_DESC_CB(self._on_local_description)
			cb_cand = _LOCAL_CAND_CB(self._on_local_candidate)
			cb_state = _STATE_CB(self._on_state_change)
			cb_dc = _DC_CB(self._on_data_channel)
			self._callbacks.extend([cb_desc, cb_cand, cb_state, cb_dc])

			self._lib.rtcSetLocalDescriptionCallback(pc, cb_desc)
			self._lib.rtcSetLocalCandidateCallback(pc, cb_cand)
			self._lib.rtcSetStateChangeCallback(pc, cb_state)
			self._lib.rtcSetDataChannelCallback(pc, cb_dc)

			if self.is_offerer:
				file_dc = self._lib.rtcCreateDataChannel(pc, b"file")
				if file_dc > 0:
					self._attach_dc(file_dc, "file")
				ctrl_dc = self._lib.rtcCreateDataChannel(pc, b"control")
				if ctrl_dc > 0:
					self._attach_dc(ctrl_dc, "control")
				init = _RtcDataChannelInit()
				init.reliability.unordered = True
				init.reliability.unreliable = True
				init.reliability.maxRetransmits = 0
				voice_dc = self._lib.rtcCreateDataChannelEx(pc, b"voice", ct.byref(init))
				if voice_dc > 0:
					self._attach_dc(voice_dc, "voice")

	def _attach_dc(self, dc: int, label: str) -> None:
		if label == "file":
			self._file_dc = dc
		elif label == "voice":
			self._voice_dc = dc
		elif label == "control":
			self._control_dc = dc
		else:
			return

		def on_open(_id, _ptr):
			notify = False
			send_ctrl_ready = False
			voice_opened = False
			with self._lock:
				if self._closed:
					return
				if (
					(label == "file" and self._file_open)
					or (label == "voice" and self._voice_open)
					or (label == "control" and self._control_open)
				):
					return
				if label == "file":
					self._file_open = True
				elif label == "voice":
					self._voice_open = True
					voice_opened = True
				elif label == "control":
					self._control_open = True
					send_ctrl_ready = True
				if self._file_open and not self._active:
					self._active = True
					notify = True
			dlog("p2p", f"dc_open label={label}")
			if send_ctrl_ready:
				buf = ct.create_string_buffer(b'{"type":"p2p_ctrl_ready"}')
				self._lib.rtcSendMessage(dc, buf, -1)
			if notify:
				self._on_mode_change("p2p")
			if voice_opened and self._on_voice_ready_change is not None:
				self._on_voice_ready_change(True)

		def on_closed(_id, _ptr):
			notify = False
			voice_closed = False
			with self._lock:
				if label == "file":
					self._file_open = False
				elif label == "voice":
					if self._voice_open:
						voice_closed = True
					self._voice_open = False
				elif label == "control":
					self._control_open = False
					self._control_peer_ready = False
				if self._active and not self._file_open and not self._voice_open and not self._control_open:
					self._active = False
					notify = True
			if voice_closed and not self._closed and self._on_voice_ready_change is not None:
				self._on_voice_ready_change(False)
			if notify and not self._closed:
				dlog("p2p", f"dc_close label={label}")
				self._on_mode_change("relay")

		def on_msg(_id, msg_ptr, size, _ptr):
			if self._closed or not msg_ptr:
				return
			if size >= 0:
				data = ct.string_at(msg_ptr, size)
				if label == "voice":
					self._on_voice_data(data)
				elif label == "file":
					self._on_file_message(data)
			else:
				text = (ct.cast(msg_ptr, ct.c_char_p).value or b"").decode("utf-8", errors="replace")
				if label == "file":
					self._on_file_message(text)
				elif label == "control":
					if text == '{"type":"p2p_ctrl_ready"}':
						with self._lock:
							self._control_peer_ready = True
						dlog("p2p", "control_ready")
					elif self._on_control_message is not None:
						if not self._logged_ctrl_rx:
							self._logged_ctrl_rx = True
							dlog("p2p", "first_ctrl_rx")
						self._on_control_message(text)

		cb_open = _OPEN_CB(on_open)
		cb_closed = _CLOSED_CB(on_closed)
		cb_msg = _MSG_CB(on_msg)
		self._callbacks.extend([cb_open, cb_closed, cb_msg])
		self._lib.rtcSetOpenCallback(dc, cb_open)
		self._lib.rtcSetClosedCallback(dc, cb_closed)
		self._lib.rtcSetMessageCallback(dc, cb_msg)
		if self._lib.rtcIsOpen(dc):
			on_open(dc, None)

	def _on_local_description(self, _pc: int, sdp: bytes, kind: bytes, _ptr) -> None:
		if self._closed:
			return
		dlog("p2p", f"local_sdp type={kind.decode('utf-8', errors='ignore')}")
		self._send_signal({
			"kind": "sdp",
			"sdp": sdp.decode("utf-8"),
			"sdp_type": kind.decode("utf-8"),
		})

	@staticmethod
	def _cand_type(cand: str) -> str:
		parts = cand.split()
		for i, tok in enumerate(parts):
			if tok == "typ" and i + 1 < len(parts):
				return parts[i + 1]
		return "unknown"

	def _on_local_candidate(self, _pc: int, cand: bytes, mid: bytes, _ptr) -> None:
		if self._closed:
			return
		cand_str = cand.decode("utf-8", errors="ignore")
		ctype = self._cand_type(cand_str)
		with self._lock:
			self._local_cand_types[ctype] = self._local_cand_types.get(ctype, 0) + 1
		self._send_signal({
			"kind": "candidate",
			"candidate": cand_str,
			"mid": mid.decode("utf-8"),
		})

	def _on_state_change(self, _pc: int, state: int, _ptr) -> None:
		dlog("p2p", f"state_change state={state}")
		notify_relay = False
		with self._lock:
			if self._closed:
				return
			if state == RTC_FAILED:
				dlog("p2p", f"failed local_cands={self._local_cand_types} remote_cands={self._remote_cand_types}")
			if state in (RTC_FAILED, RTC_CLOSED):
				self._dead = True
			if state in (RTC_DISCONNECTED, RTC_FAILED, RTC_CLOSED) and self._active:
				self._active = False
				self._file_open = False
				self._voice_open = False
				self._control_open = False
				self._control_peer_ready = False
				notify_relay = True
		if notify_relay:
			self._on_mode_change("relay")

	def _on_data_channel(self, _pc: int, dc: int, _ptr) -> None:
		with self._lock:
			if self._closed:
				return
			buf = ct.create_string_buffer(64)
			n = self._lib.rtcGetDataChannelLabel(dc, buf, 64)
			if n <= 0:
				return
			label = buf.value.decode("utf-8", errors="ignore")
		self._attach_dc(dc, label)

	def handle_signal(self, msg: dict) -> None:
		with self._lock:
			if self._closed or self._pc <= 0:
				return
			pc = self._pc
		kind = msg.get("kind")
		if kind == "sdp":
			sdp = msg.get("sdp")
			sdp_type = msg.get("sdp_type")
			if isinstance(sdp, str) and isinstance(sdp_type, str):
				dlog("p2p", f"remote_sdp type={sdp_type}")
				self._lib.rtcSetRemoteDescription(pc, sdp.encode("utf-8"), sdp_type.encode("utf-8"))
		elif kind == "candidate":
			cand = msg.get("candidate")
			mid = msg.get("mid")
			if isinstance(cand, str) and isinstance(mid, str):
				ctype = self._cand_type(cand)
				with self._lock:
					self._remote_cand_types[ctype] = self._remote_cand_types.get(ctype, 0) + 1
				self._lib.rtcAddRemoteCandidate(pc, cand.encode("utf-8"), mid.encode("utf-8"))

	def send_voice(self, data: bytes) -> bool:
		with self._lock:
			if self._closed or not self._voice_open or self._voice_dc <= 0:
				return False
			dc = self._voice_dc
		buf = ct.create_string_buffer(data, len(data))
		return self._lib.rtcSendMessage(dc, buf, len(data)) >= 0

	def send_file_binary(self, data: bytes) -> bool:
		with self._lock:
			if self._closed or not self._file_open or self._file_dc <= 0:
				return False
			dc = self._file_dc
		buf = ct.create_string_buffer(data, len(data))
		return self._lib.rtcSendMessage(dc, buf, len(data)) >= 0

	def send_file_text(self, text: str) -> bool:
		with self._lock:
			if self._closed or not self._file_open or self._file_dc <= 0:
				return False
			dc = self._file_dc
		raw = text.encode("utf-8")
		buf = ct.create_string_buffer(raw)  # null-terminated for size=-1
		ok = self._lib.rtcSendMessage(dc, buf, -1) >= 0
		if ok and not self._logged_ctrl_tx:
			self._logged_ctrl_tx = True
			dlog("p2p", "first_ctrl_tx")
		return ok

	def send_control(self, text: str) -> bool:
		with self._lock:
			if self._closed or not self._control_open or not self._control_peer_ready or self._control_dc <= 0:
				return False
			dc = self._control_dc
		raw = text.encode("utf-8")
		buf = ct.create_string_buffer(raw)  # null-terminated for size=-1
		ok = self._lib.rtcSendMessage(dc, buf, -1) >= 0
		if ok and not self._logged_ctrl_tx:
			self._logged_ctrl_tx = True
			dlog("p2p", "first_ctrl_tx")
		return ok

	def file_buffered_amount(self) -> int:
		with self._lock:
			if self._closed or not self._file_open or self._file_dc <= 0:
				return 0
			dc = self._file_dc
		return max(0, self._lib.rtcGetBufferedAmount(dc))

	def close(self) -> None:
		with self._lock:
			if self._closed:
				return
			self._closed = True
			self._active = False
			self._file_open = False
			self._voice_open = False
			self._control_open = False
			self._control_peer_ready = False
			file_dc, self._file_dc = self._file_dc, 0
			voice_dc, self._voice_dc = self._voice_dc, 0
			control_dc, self._control_dc = self._control_dc, 0
			pc, self._pc = self._pc, 0
		if file_dc > 0:
			self._lib.rtcDeleteDataChannel(file_dc)
		if voice_dc > 0:
			self._lib.rtcDeleteDataChannel(voice_dc)
		if control_dc > 0:
			self._lib.rtcDeleteDataChannel(control_dc)
		if pc > 0:
			self._lib.rtcDeletePeerConnection(pc)
		self._callbacks.clear()
