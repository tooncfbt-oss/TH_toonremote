import base64
import hashlib
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest

ADDON_PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "globalPlugins", "TH_toonremote")
if ADDON_PKG not in sys.path:
	sys.path.insert(0, ADDON_PKG)

import debuglog
from remote.connectionInfo import Privacy
from remote.ws_client import OPCODE_BINARY, OPCODE_CLOSE, OPCODE_PING, OPCODE_TEXT, WebSocketClient, WebSocketClosed
from transfer import MAX_P2P_SIZE, MAX_RELAY_SIZE, Offer, P2P_WINDOW_CHUNKS, WSTransferClient
import updater
from voice import JitterBuffer, VoiceCipher, pack_voice_batch, unpack_voice_batch


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_read_frame(sock: socket.socket) -> tuple[int, bytes]:
	def exact(n: int) -> bytes:
		buf = bytearray()
		while len(buf) < n:
			chunk = sock.recv(n - len(buf))
			if not chunk:
				raise EOFError()
			buf += chunk
		return bytes(buf)

	b1, b2 = exact(2)
	opcode = b1 & 0x0F
	masked = bool(b2 & 0x80)
	length = b2 & 0x7F
	if length == 126:
		(length,) = struct.unpack("!H", exact(2))
	elif length == 127:
		(length,) = struct.unpack("!Q", exact(8))
	mask = exact(4) if masked else b""
	payload = bytearray(exact(length))
	if masked:
		for i in range(length):
			payload[i] ^= mask[i % 4]
	return opcode, bytes(payload)


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
	header = bytearray([0x80 | opcode])
	n = len(payload)
	if n < 126:
		header.append(n)
	elif n <= 0xFFFF:
		header.append(126)
		header.extend(struct.pack("!H", n))
	else:
		header.append(127)
		header.extend(struct.pack("!Q", n))
	sock.sendall(bytes(header) + payload)


def _handshake(conn: socket.socket) -> str:
	buf = bytearray()
	while b"\r\n\r\n" not in buf:
		buf += conn.recv(4096)
	req = buf.decode("latin-1")
	lines = req.split("\r\n")
	path = lines[0].split(" ")[1]
	ws_key = ""
	for line in lines[1:]:
		if line.lower().startswith("sec-websocket-key:"):
			ws_key = line.split(":", 1)[1].strip()
	accept = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
	conn.sendall(
		f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
	)
	return path


class WebSocketClientTests(unittest.TestCase):
	def test_text_binary_ping_pong_and_close(self):
		srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		srv.bind(("127.0.0.1", 0))
		srv.listen(1)
		port = srv.getsockname()[1]

		def server_thread():
			conn, _ = srv.accept()
			with conn:
				_handshake(conn)
				# Expect text
				op, data = _ws_read_frame(conn)
				assert op == OPCODE_TEXT and data == b"hello"
				# Send ping then binary
				_ws_send_frame(conn, OPCODE_PING, b"hi")
				op_pong, pong_data = _ws_read_frame(conn)
				assert op_pong == 0xA and pong_data == b"hi"
				_ws_send_frame(conn, OPCODE_BINARY, b"\x01\x02\x03")
				# Expect large binary (512 KiB)
				op2, big = _ws_read_frame(conn)
				assert op2 == OPCODE_BINARY and len(big) == 524288
				_ws_send_frame(conn, OPCODE_CLOSE, b"")

		t = threading.Thread(target=server_thread, daemon=True)
		t.start()
		try:
			ws = WebSocketClient.connect(f"ws://127.0.0.1:{port}/ws/control?room=test")
			ws.send_text("hello")
			res = ws.recv(timeout=2.0)
			if res is None:
				res = ws.recv(timeout=2.0)
			self.assertEqual(res, (OPCODE_BINARY, b"\x01\x02\x03"))
			ws.send_binary(b"x" * 524288)
			with self.assertRaises(WebSocketClosed):
				ws.recv(timeout=2.0)
			ws.close()
		finally:
			srv.close()
			t.join(timeout=2.0)


class VoiceBatchTests(unittest.TestCase):
	def test_pack_unpack_and_cipher_roundtrip(self):
		cipher = VoiceCipher("my-secret-key", "voice_controller_to_controlled")
		frames = [b"\x01\x02\x03\x04", b"\x05\x06\x07\x08\x09"]
		packed = pack_voice_batch(frames)
		sealed = cipher.seal(42, packed)
		opened = cipher.open(42, sealed)
		self.assertIsNotNone(opened)
		self.assertEqual(unpack_voice_batch(opened), frames)

		jb = JitterBuffer()
		for i, f in enumerate(frames):
			jb.add(42 * 2 + i, f)
		self.assertEqual(jb.pop(), frames[0])
		self.assertEqual(jb.pop(), frames[1])


class WSTransferTests(unittest.TestCase):
	def test_e2ee_upload_and_download_roundtrip(self):
		srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		srv.bind(("127.0.0.1", 0))
		srv.listen(2)
		port = srv.getsockname()[1]

		peers: list[socket.socket] = []
		lock = threading.Lock()
		stop = threading.Event()

		def relay_pair(src: socket.socket, idx: int):
			while not stop.is_set():
				try:
					op, data = _ws_read_frame(src)
				except Exception:
					break
				if op == OPCODE_CLOSE:
					break
				with lock:
					other = peers[1 - idx] if len(peers) == 2 else None
				if other is not None:
					try:
						_ws_send_frame(other, op, data)
					except OSError:
						break

		def accept_loop():
			for i in range(2):
				conn, _ = srv.accept()
				_handshake(conn)
				with lock:
					peers.append(conn)
				threading.Thread(target=relay_pair, args=(conn, i), daemon=True).start()

		threading.Thread(target=accept_loop, daemon=True).start()

		try:
			with tempfile.TemporaryDirectory() as tmpdir:
				tmp = Path(tmpdir)
				src_file = tmp / "sample.bin"
				payload = os.urandom(1_200_000)  # ~1.2 MB (> 2 chunks)
				src_file.write_bytes(payload)
				out_dir = tmp / "downloads"
				out_dir.mkdir()

				job_id = "a" * 32
				secret = "test-key-123"
				offer = Offer(job_id, "ws", "sample.bin", len(payload), os.urandom(16).hex(), os.urandom(8).hex())
				relay_url = f"ws://127.0.0.1:{port}"

				dl_result = {}

				def run_download():
					import time
					time.sleep(0.05)
					dl_result["path"] = WSTransferClient(relay_url, "toon-" + "0" * 64, job_id).download(
						offer, out_dir, secret,
					)

				dt = threading.Thread(target=run_download, daemon=True)
				dt.start()

				with src_file.open("rb") as f:
					WSTransferClient(relay_url, "toon-" + "0" * 64, job_id).upload(f, offer, secret)

				dt.join(timeout=10.0)
				saved = dl_result["path"]
				self.assertEqual(saved.read_bytes(), payload)
		finally:
			stop.set()
			srv.close()
			for p in peers:
				try:
					p.close()
				except OSError:
					pass


class UpdaterTests(unittest.TestCase):
	def test_manifest_url_and_version_and_sha256(self):
		self.assertEqual(
			updater.manifest_url("wss://th-toonremote-relay.toon-nsw.workers.dev/", legacy=True),
			"https://th-toonremote-relay.toon-nsw.workers.dev/updates/latest-nvda2024.json",
		)
		self.assertEqual(
			updater.manifest_url("wss://th-toonremote-relay.toon-nsw.workers.dev/"),
			"https://th-toonremote-relay.toon-nsw.workers.dev/updates/latest.json",
		)
		self.assertTrue(updater.is_newer("1.0.1", "1.0.0"))
		self.assertFalse(updater.is_newer("1.0.0", "1.0.0"))
		self.assertFalse(updater.is_newer("0.9.9", "1.0.0"))
		with tempfile.NamedTemporaryFile(delete=False) as tf:
			tf.write(b"hello-addon")
			p = tf.name
		try:
			expected = hashlib.sha256(b"hello-addon").hexdigest()
			self.assertTrue(updater.verify_sha256(p, expected))
			self.assertFalse(updater.verify_sha256(p, "0" * 64))
			self.assertFalse(updater.verify_sha256(p, ""))
			self.assertFalse(updater.verify_sha256(p, "not-a-sha256"))
		finally:
			os.unlink(p)

		mf = "https://th-toonremote-relay.toon-nsw.workers.dev/updates/latest.json"
		self.assertTrue(updater.is_safe_download_url("https://example.com/a.nvda-addon", mf))
		self.assertFalse(updater.is_safe_download_url("http://evil.example/a.nvda-addon", mf))
		self.assertFalse(updater.is_safe_download_url("file:///C:/a.nvda-addon", mf))
		self.assertTrue(updater.is_safe_download_url("http://127.0.0.1:8787/a.nvda-addon", "http://127.0.0.1:8787/updates/latest.json"))


class DebugLogAndPrivacyTests(unittest.TestCase):
	def test_debuglog_and_no_legacy_privacy(self):
		self.assertFalse(hasattr(Privacy, "LEGACY"))
		self.assertEqual(
			[p.value for p in Privacy],
			["normal", "mic", "files", "control"],
		)
		import tempfile
		orig_path = debuglog.LOG_PATH
		with tempfile.TemporaryDirectory() as tmpdir:
			debuglog.LOG_PATH = os.path.join(tmpdir, "test_debug.log")
			try:
				debuglog.dlog("test", "hello-debug-log")
				tail = debuglog.read_tail(10)
				self.assertIn("hello-debug-log", tail)
			finally:
				debuglog.LOG_PATH = orig_path


class TransportPongTimeoutTests(unittest.TestCase):
	def test_read_loop_raises_on_pong_timeout(self):
		from unittest.mock import MagicMock, patch
		stubs = {
			"wx": MagicMock(),
			"logHandler": MagicMock(),
			"extensionPoints": MagicMock(),
			"remote.configuration": MagicMock(),
			"remote.serializer": MagicMock(),
		}
		with patch.dict(sys.modules, stubs):
			from remote.transport import WebSocketRelayTransport
			from remote.ws_client import WebSocketError

			class FakeWS:
				def __init__(self):
					self.last_rx = 0.0

				def recv(self, timeout=0.25):
					import time
					time.sleep(0.02)
					return None

			transport = WebSocketRelayTransport(
				serializer=None,
				relayUrl="wss://relay.example",
				channel="toon-" + "0" * 64,
				connectionType="master",
			)
			transport.PING_INTERVAL = 0.05
			transport.PONG_TIMEOUT = 0.08
			with self.assertRaises(WebSocketError):
				transport._readLoop(FakeWS())

	def test_5gb_p2p_limits_and_offer(self):
		self.assertEqual(MAX_RELAY_SIZE, 734003200)
		self.assertEqual(MAX_P2P_SIZE, 5 * 1024 * 1024 * 1024)
		self.assertEqual(P2P_WINDOW_CHUNKS, 8)
		offer = Offer("a" * 32, "p2p", "big.iso", MAX_P2P_SIZE, "0" * 32, "0" * 16)
		self.assertEqual(offer.size, MAX_P2P_SIZE)

	def test_p2p_control_routing_and_origin_injection(self):
		import types
		from unittest.mock import patch
		fake_wx = types.SimpleNamespace(CallAfter=lambda fn, *a, **kw: fn(*a, **kw))
		fake_log = types.SimpleNamespace(debug=lambda *a, **kw: None, info=lambda *a, **kw: None, warning=lambda *a, **kw: None, error=lambda *a, **kw: None)
		fake_ep = types.SimpleNamespace(Action=type("Action", (), {"__init__": lambda self: setattr(self, "_cbs", []), "register": lambda self, cb: self._cbs.append(cb), "notify": lambda self, **kw: [cb(**kw) for cb in self._cbs]}), HandlerRegistrar=object)
		fake_cfg = types.SimpleNamespace(getRemoteConfig=lambda: {})
		fake_ser = types.SimpleNamespace(Serializer=object)
		with patch.dict(sys.modules, {"wx": fake_wx, "logHandler": types.SimpleNamespace(log=fake_log), "extensionPoints": fake_ep, "remote.configuration": fake_cfg, "remote.serializer": fake_ser}):
			import importlib
			import remote.transport as tr
			from remote.protocol import RemoteMessageType as Msg
			importlib.reload(tr)

			class JsonSer:
				def serialize(self, type=None, **kwargs):
					import json
					return json.dumps({"type": str(type), **kwargs}).encode("utf-8")
				def deserialize(self, raw):
					import json
					return json.loads(raw.decode("utf-8"))

			transport = tr.WebSocketRelayTransport(serializer=JsonSer(), relayUrl="wss://example.com", channel="toon-" + "0" * 64, connectionType="master")
			transport.connected = True
			transport.ws = object()

			p2p_sent = []
			transport.p2pControlSender = lambda text: (p2p_sent.append(text) or True)

			# KEY goes to P2P, not WSS queue
			transport.send(Msg.KEY, vk_code=65, pressed=True)
			self.assertEqual(len(p2p_sent), 1)
			self.assertTrue(transport.queue.empty())

			# TOON_P2P_SIGNAL never goes to P2P
			transport.send(Msg.TOON_P2P_SIGNAL, kind="ready")
			self.assertEqual(len(p2p_sent), 1)
			self.assertFalse(transport.queue.empty())
			transport.queue.get_nowait()

			# Fallback to WSS queue when p2pControlSender returns False
			transport.p2pControlSender = lambda text: False
			transport.send(Msg.KEY, vk_code=66, pressed=True)
			self.assertFalse(transport.queue.empty())

			# feed_p2p_control injects default_origin
			received = []
			transport.registerInbound(Msg.KEY, lambda **kw: received.append(kw))
			transport.feed_p2p_control('{"type":"key","vk_code":67,"pressed":true}', origin=55)
			self.assertEqual(received, [{"vk_code": 67, "pressed": True, "origin": 55}])

	def test_ulaw_fallback_roundtrip_and_universal_decoder(self):
		import array, math
		from voice import FRAME_BYTES, FRAME_SAMPLES, ULAW_FRAME_BYTES, ULAW_MAGIC, SilenceGate, UlawDecoder, UlawEncoder, UniversalVoiceDecoder
		samples = array.array("h", [int(10000 * math.sin(2 * math.pi * 440 * i / 48000)) for i in range(FRAME_SAMPLES)])
		pcm = samples.tobytes()
		enc = UlawEncoder()
		dec = UlawDecoder()
		packet = enc.encode(pcm)
		self.assertEqual(len(packet), ULAW_FRAME_BYTES)
		self.assertTrue(packet.startswith(ULAW_MAGIC))
		out_pcm = dec.decode(packet)
		self.assertEqual(len(out_pcm), FRAME_BYTES)
		self.assertGreater(SilenceGate.level(out_pcm), 2000)

		u_dec = UniversalVoiceDecoder(None)
		self.assertEqual(len(u_dec.decode(packet)), FRAME_BYTES)
		self.assertFalse(u_dec.saw_undecodable_opus)
		self.assertIsNone(u_dec.decode(b"\x01\x02\x03"))
		self.assertTrue(u_dec.saw_undecodable_opus)

	def test_p2p_lib_caches_oserror(self):
		from unittest.mock import patch
		import p2p
		orig_rtc, orig_err = p2p._rtc, p2p._rtc_error
		try:
			p2p._rtc = None
			p2p._rtc_error = None
			with patch("ctypes.CDLL", side_effect=OSError(4551, "Blocked")) as mock_cdll:
				with self.assertRaises(OSError):
					p2p._lib()
				with self.assertRaises(OSError):
					p2p._lib()
				self.assertEqual(mock_cdll.call_count, 1)
		finally:
			p2p._rtc = orig_rtc
			p2p._rtc_error = orig_err

	def test_i18n_thai_default_and_english_switch_and_placeholders(self):
		import ast, pathlib, re
		from unittest.mock import patch
		import i18n

		# Default is Thai
		with patch.object(i18n, "getRemoteConfig", return_value={"uiLanguage": "th"}):
			self.assertEqual(i18n.get_language(), "th")
			self.assertEqual(i18n.tr("Connect"), "เชื่อมต่อ")

		# Switch to English
		with patch.object(i18n, "getRemoteConfig", return_value={"uiLanguage": "en"}):
			self.assertEqual(i18n.get_language(), "en")
			self.assertEqual(i18n.tr("Connect"), "Connect")

		# Every placeholder in Thai translation must match English key
		ph = re.compile(r"\{[a-zA-Z0-9_.:]+\}")
		for en_text, th_text in i18n.THAI_TRANSLATIONS.items():
			self.assertEqual(sorted(ph.findall(en_text)), sorted(ph.findall(th_text)), f"Placeholder mismatch for {en_text!r}")

		# Every _("...") in UI modules must exist in THAI_TRANSLATIONS
		pkg = pathlib.Path(ADDON_PKG)
		for p in pkg.rglob("*.py"):
			tree = ast.parse(p.read_text("utf-8"))
			for node in ast.walk(tree):
				if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_" and node.args:
					arg = node.args[0]
					if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
						self.assertIn(arg.value, i18n.THAI_TRANSLATIONS, f"Missing Thai translation in {p.name}: {arg.value!r}")

	def test_switchable_voice_encoder_survives_reconnect(self):
		from voice import FRAME_BYTES, ULAW_FRAME_BYTES, ULAW_MAGIC, SwitchableVoiceEncoder
		closed_calls = []

		class FakeOpus:
			def encode(self, pcm):
				return b"\xaa\xbb"
			def close(self):
				closed_calls.append(True)

		enc = SwitchableVoiceEncoder(FakeOpus())
		self.assertFalse(enc.is_ulaw)
		self.assertEqual(enc.encode(b"\x00" * FRAME_BYTES), b"\xaa\xbb")
		self.assertTrue(enc.switch_to_ulaw())
		self.assertFalse(enc.switch_to_ulaw())
		self.assertEqual(len(closed_calls), 1)
		self.assertTrue(enc.is_ulaw)
		# Subsequent encode (e.g. after WebSocket reconnect) uses UlawEncoder cleanly
		pkt = enc.encode(b"\x00" * FRAME_BYTES)
		self.assertEqual(len(pkt), ULAW_FRAME_BYTES)
		self.assertTrue(pkt.startswith(ULAW_MAGIC))
		enc.close()

	def test_feed_p2p_control_drops_non_control_types(self):
		import types
		from unittest.mock import patch
		fake_wx = types.SimpleNamespace(CallAfter=lambda fn, *a, **kw: fn(*a, **kw))
		fake_log = types.SimpleNamespace(debug=lambda *a, **kw: None, info=lambda *a, **kw: None, warning=lambda *a, **kw: None, error=lambda *a, **kw: None)
		fake_ep = types.SimpleNamespace(Action=type("Action", (), {"__init__": lambda self: setattr(self, "_cbs", []), "register": lambda self, cb: self._cbs.append(cb), "notify": lambda self, **kw: [cb(**kw) for cb in self._cbs]}), HandlerRegistrar=object)
		fake_cfg = types.SimpleNamespace(getRemoteConfig=lambda: {})
		fake_ser = types.SimpleNamespace(Serializer=object)
		with patch.dict(sys.modules, {"wx": fake_wx, "logHandler": types.SimpleNamespace(log=fake_log), "extensionPoints": fake_ep, "remote.configuration": fake_cfg, "remote.serializer": fake_ser}):
			import importlib, json
			import remote.transport as tr
			from remote.protocol import RemoteMessageType as Msg
			importlib.reload(tr)

			class JsonSer:
				def serialize(self, type=None, **kwargs):
					return json.dumps({"type": str(type), **kwargs}).encode("utf-8")
				def deserialize(self, raw):
					return json.loads(raw.decode("utf-8"))

			transport = tr.WebSocketRelayTransport(serializer=JsonSer(), relayUrl="wss://example.com", channel="toon-" + "0" * 64, connectionType="master")
			transport.connected = True
			transport.ws = object()

			blocked = []
			allowed = []
			for m in (Msg.MOTD, Msg.CLIENT_LEFT, Msg.CHANNEL_JOINED):
				transport.registerInbound(m, lambda **kw: blocked.append(kw))
			transport.registerInbound(Msg.KEY, lambda **kw: allowed.append(kw))

			transport.feed_p2p_control('{"type":"motd","motd":"hacked"}', origin=55)
			transport.feed_p2p_control('{"type":"client_left","user_id":1}', origin=55)
			transport.feed_p2p_control('{"type":"channel_joined","channel":"x"}', origin=55)
			self.assertEqual(blocked, [])

			transport.feed_p2p_control('{"type":"key","vk_code":65,"pressed":true}', origin=55)
			self.assertEqual(allowed, [{"vk_code": 65, "pressed": True, "origin": 55}])

	def test_sounds_chimes_and_shortcut_and_offer_down(self):
		import pathlib, wave
		sounds_dir = pathlib.Path(ADDON_PKG).parent.parent / "sounds"
		for name in ("connected.wav", "disconnected.wav", "controlling.wav", "controlled.wav", "clipboardPush.wav", "clipboardReceive.wav"):
			wav_path = sounds_dir / name
			self.assertTrue(wav_path.is_file(), f"Missing {name}")
			with wave.open(str(wav_path), "rb") as wf:
				self.assertEqual(wf.getnchannels(), 1)
				self.assertEqual(wf.getsampwidth(), 2)
				self.assertGreater(wf.getnframes(), 1000)

		init_src = (pathlib.Path(ADDON_PKG) / "__init__.py").read_text("utf-8")
		self.assertIn('gesture="kb:windows+f11"', init_src)
		self.assertNotIn('gesture="kb:alt+NVDA+tab"', init_src)
		self.assertNotIn(".Enable(", init_src)
		self.assertNotIn("wx.OK | wx.ICON_INFORMATION", init_src)

		import importlib.util, types
		from unittest.mock import patch
		fake_ui = types.SimpleNamespace(message=lambda *a, **kw: None)
		fake_gui = types.SimpleNamespace(mainFrame=None, messageBox=lambda *a, **kw: None)
		fake_wx = types.SimpleNamespace(Dialog=object, CallAfter=lambda fn, *a, **kw: fn(*a, **kw), CallLater=lambda *a, **kw: None)
		fake_log = types.SimpleNamespace(warning=lambda *a, **kw: None)
		pkg_name = "_toon_test_pkg"
		fake_pkg = types.ModuleType(pkg_name)
		fake_pkg.__path__ = [ADDON_PKG]
		fake_i18n = types.ModuleType(f"{pkg_name}.i18n")
		fake_i18n.tr = lambda s: s
		fake_remote = types.ModuleType(f"{pkg_name}.remote")
		fake_remote.__path__ = [os.path.join(ADDON_PKG, "remote")]
		fake_proto = types.ModuleType(f"{pkg_name}.remote.protocol")
		fake_proto.RemoteMessageType = types.SimpleNamespace()
		fake_compat = types.ModuleType(f"{pkg_name}.remote.compat")
		fake_compat.delayedMessage = lambda *a, **kw: None
		import transfer as transfer_mod
		with patch.dict(sys.modules, {
			"ui": fake_ui, "gui": fake_gui, "wx": fake_wx,
			"logHandler": types.SimpleNamespace(log=fake_log),
			pkg_name: fake_pkg,
			f"{pkg_name}.i18n": fake_i18n,
			f"{pkg_name}.remote": fake_remote,
			f"{pkg_name}.remote.compat": fake_compat,
			f"{pkg_name}.remote.protocol": fake_proto,
			f"{pkg_name}.transfer": transfer_mod,
		}):
			spec = importlib.util.spec_from_file_location(f"{pkg_name}.files", os.path.join(ADDON_PKG, "files.py"))
			files_mod = importlib.util.module_from_spec(spec)
			spec.loader.exec_module(files_mod)
			from transfer import TransferError
			fake_p2p = types.SimpleNamespace(is_file_ready=True)
			f = files_mod.Files(
				transport=None, switch_to_local=lambda: None, has_peer=lambda: True,
				relay_url="wss://relay.example", room="r1",
				get_p2p=lambda: fake_p2p, get_p2p_queue=lambda: object(),
			)
			offer_relay = Offer("a" * 32, "ws-relay", "x.bin", 10, "0" * 32, "0" * 16)
			_, c_relay = f._select_download_client(offer_relay)
			self.assertIsInstance(c_relay, files_mod.WSTransferClient)

			offer_p2p = Offer("a" * 32, "p2p", "x.bin", 10, "0" * 32, "0" * 16)
			_, c_p2p = f._select_download_client(offer_p2p)
			self.assertIsInstance(c_p2p, files_mod.P2PTransferClient)

			offer_legacy = Offer("a" * 32, "ws", "x.bin", 10, "0" * 32, "0" * 16)
			_, c_legacy = f._select_download_client(offer_legacy)
			self.assertIsInstance(c_legacy, files_mod.P2PTransferClient)

			fake_p2p.is_file_ready = False
			with self.assertRaises(TransferError) as ctx:
				f._select_download_client(offer_p2p)
			self.assertEqual(ctx.exception.code, "p2p_disconnected")

	def test_ws_client_hardening_and_transport_error_classification(self):
		import socket, ssl, threading
		from unittest.mock import patch
		import remote.ws_client as wsc

		# IPv6 host bracket helper
		self.assertEqual(wsc._format_host("::1"), "[::1]")
		self.assertEqual(wsc._format_host("example.com"), "example.com")

		# Verify default User-Agent header and non-101 CF-Ray/cf-mitigated diagnostics
		seen_headers = {}
		srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		srv.bind(("127.0.0.1", 0))
		port = srv.getsockname()[1]
		srv.listen(1)

		def _serve_403():
			conn, _ = srv.accept()
			try:
				data = conn.recv(4096).decode("latin-1")
				seen_headers["raw"] = data
				conn.sendall(
					b"HTTP/1.1 403 Forbidden\r\n"
					b"CF-Ray: abc123-BKK\r\n"
					b"cf-mitigated: challenge\r\n"
					b"Content-Length: 0\r\n\r\n"
				)
			finally:
				conn.close()
				srv.close()

		t = threading.Thread(target=_serve_403, daemon=True)
		t.start()
		with patch.object(wsc, "_resolve_proxy", return_value=None):
			with self.assertRaises(wsc.WebSocketError) as ctx:
				wsc.WebSocketClient.connect(f"ws://127.0.0.1:{port}/ws/control?room=test", timeout=3.0)
		t.join(timeout=2.0)
		self.assertIn("User-Agent: NVDA-TH_toonremote", seen_headers["raw"])
		self.assertEqual(ctx.exception.status_code, 403)
		self.assertEqual(ctx.exception.cf_ray, "abc123-BKK")
		self.assertEqual(ctx.exception.cf_mitigated, "challenge")

		# Nonblocking close succeeds even while _send_lock is held
		c_sock, s_sock = socket.socketpair()
		try:
			client = wsc.WebSocketClient(c_sock)
			client._send_lock.acquire()
			try:
				client.close(nonblocking=True)
				self.assertTrue(client._closed)
			finally:
				client._send_lock.release()
		finally:
			s_sock.close()

		# Transport error classification & _readLoop ValueError resilience
		import types
		fake_wx = types.SimpleNamespace(CallAfter=lambda fn, *a, **kw: fn(*a, **kw))
		fake_log = types.SimpleNamespace(debug=lambda *a, **kw: None, info=lambda *a, **kw: None, warning=lambda *a, **kw: None, error=lambda *a, **kw: None)
		fake_ep = types.SimpleNamespace(Action=type("Action", (), {"__init__": lambda self: setattr(self, "_cbs", []), "register": lambda self, cb: self._cbs.append(cb), "notify": lambda self, **kw: [cb(**kw) for cb in self._cbs]}), HandlerRegistrar=object)
		fake_cfg = types.SimpleNamespace(getRemoteConfig=lambda: {})
		fake_ser = types.SimpleNamespace(Serializer=object)
		with patch.dict(sys.modules, {"wx": fake_wx, "logHandler": types.SimpleNamespace(log=fake_log), "extensionPoints": fake_ep, "remote.configuration": fake_cfg, "remote.serializer": fake_ser}):
			import importlib
			import remote.transport as tr
			importlib.reload(tr)
			self.assertEqual(tr.WebSocketRelayTransport._classify_connect_error(ssl.SSLCertVerificationError("bad")), "tls")
			self.assertEqual(tr.WebSocketRelayTransport._classify_connect_error(wsc.WebSocketError("403", status_code=403)), "http_403")
			self.assertEqual(tr.WebSocketRelayTransport._classify_connect_error(wsc.WebSocketError("429", status_code=429)), "http_429")
			self.assertEqual(tr.WebSocketRelayTransport._classify_connect_error(OSError("reset")), "network")

			# Blank relayUrl falls back to DEFAULT_RELAY_URL
			t_blank = tr.WebSocketRelayTransport(serializer=None, relayUrl="", channel="toon-" + "0" * 64, connectionType="master")
			self.assertTrue(t_blank.relayUrl.startswith("wss://"))

			# _readLoop raising ValueError (concurrent socket close) does not crash run()
			class _DummySer:
				def serialize(self, type=None, **kwargs):
					return b'{"type":"ok"}'
			t_val = tr.WebSocketRelayTransport(serializer=_DummySer(), relayUrl="wss://relay.example", channel="toon-" + "0" * 64, connectionType="master")
			class _FakeWs:
				last_rx = 0.0
				def recv(self, timeout=0.25):
					raise ValueError("file descriptor cannot be a negative integer (-1)")
				def send_text(self, text):
					pass
				def close(self, nonblocking=False):
					pass
			with patch.object(tr.WebSocketClient, "connect", return_value=_FakeWs()):
				t_val.run()  # must catch ValueError cleanly

	def test_leader_session_single_close_and_voice_is_audio_flowing(self):
		import ast, pathlib, time
		session_src = (pathlib.Path(ADDON_PKG) / "remote" / "session.py").read_text("utf-8")
		tree = ast.parse(session_src)
		for node in tree.body:
			if isinstance(node, ast.ClassDef) and node.name == "LeaderSession":
				close_defs = [n for n in node.body if isinstance(n, ast.FunctionDef) and n.name == "close"]
				self.assertEqual(len(close_defs), 1, "LeaderSession.close must be defined exactly once")
				calls = [
					c.func.attr for c in ast.walk(close_defs[0])
					if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
				]
				self.assertIn("clearPeers", calls)
				self.assertIn("_stopFollowerLeftTimer", calls)

		from voice import Voice
		v = Voice("secret", True, None, lambda: None, muted=True)
		self.assertFalse(v.is_audio_flowing())
		v.set_muted(False)
		self.assertTrue(v.is_audio_flowing())
		v.set_muted(True)
		v.last_rx_ts = time.monotonic()
		self.assertTrue(v.is_audio_flowing())
		v.last_rx_ts = time.monotonic() - 10.0
		self.assertFalse(v.is_audio_flowing())

	def test_control_center_priority_mute_scope_and_return_local(self):
		import importlib.util, pathlib, types
		from unittest.mock import patch

		# 1. compat.delayedMessage: main-thread marshalling, 350ms delay, Spri.NOW, and status protection window
		spri_now = object()
		calls = []
		timers = []
		is_main = [True]
		fake_ui = types.SimpleNamespace(
			message=lambda text, **kw: calls.append(("msg", text, kw)),
		)
		fake_wx = types.SimpleNamespace(
			IsMainThread=lambda: is_main[0],
			CallAfter=lambda fn, *a, **kw: calls.append(("callAfter", fn, a, kw)),
			CallLater=lambda ms, fn, *a, **kw: timers.append((ms, fn, a, kw)),
		)
		fake_speech_mgr = types.SimpleNamespace(cancel=lambda: calls.append(("cancel",)))
		spoken_cmds = []
		fake_cb_cls = type("CallbackCommand", (), {"__init__": lambda self, fn: setattr(self, "fn", fn)})
		fake_speech_cmds = types.SimpleNamespace(CallbackCommand=fake_cb_cls, BaseCallbackCommand=fake_cb_cls, _CancellableSpeechCommand=object)
		fake_speech = types.SimpleNamespace(
			_manager=fake_speech_mgr,
			commands=fake_speech_cmds,
			pauseSpeech=lambda sw: None,
			speak=lambda seq, **kw: spoken_cmds.append((seq, kw)),
		)
		pkg_name = "_toon_cc_pkg"
		fake_pkg = types.ModuleType(pkg_name)
		fake_pkg.__path__ = [ADDON_PKG]
		fake_remote = types.ModuleType(f"{pkg_name}.remote")
		fake_remote.__path__ = [os.path.join(ADDON_PKG, "remote")]
		fake_i18n = types.ModuleType(f"{pkg_name}.i18n")
		fake_i18n.tr = lambda s: s
		fake_cues = types.ModuleType(f"{pkg_name}.remote.cues")
		fake_cues.clipboardReceived = lambda: None
		fake_input = types.ModuleType(f"{pkg_name}.remote.input")
		fake_input.BrailleInputGesture = object
		fake_input.sendKey = lambda *a, **kw: None
		fake_cfg_mod = types.SimpleNamespace(conf=types.SimpleNamespace(spec={}))
		fake_addon = types.SimpleNamespace(initTranslation=lambda: None)
		fake_sysutils = types.SimpleNamespace(hasUiAccess=lambda: False)
		fake_sec = types.SimpleNamespace(isRunningOnSecureDesktop=lambda: False)
		fake_ep = types.SimpleNamespace(
			Action=type("Action", (), {"__init__": lambda self: setattr(self, "_cbs", []), "register": lambda self, cb: self._cbs.append(cb), "unregister": lambda self, cb: None, "notify": lambda self, **kw: None}),
			Decider=type("Decider", (), {"__init__": lambda self: None, "register": lambda self, cb: None, "unregister": lambda self, cb: None}),
		)
		stubs = {
			pkg_name: fake_pkg,
			f"{pkg_name}.remote": fake_remote,
			f"{pkg_name}.i18n": fake_i18n,
			f"{pkg_name}.remote.cues": fake_cues,
			f"{pkg_name}.remote.input": fake_input,
			"api": types.SimpleNamespace(copyToClip=lambda text="": None),
			"addonHandler": fake_addon,
			"braille": types.SimpleNamespace(decide_enabled=fake_ep.Decider(), handler=types.SimpleNamespace(enabled=False, displaySize=0)),
			"braille.display.driver": types.SimpleNamespace(BrailleDisplayDriver=object),
			"braille.display.gesture": types.SimpleNamespace(BrailleDisplayGesture=object),
			"braille.input.gesture": types.SimpleNamespace(BrailleInputGesture=object),
			"braille.extensions": types.SimpleNamespace(decide_enabled=fake_ep.Decider()),
			"config": fake_cfg_mod,
			"core": types.SimpleNamespace(_hasShutdownBeenTriggered=False),
			"extensionPoints": fake_ep,
			"globalVars": types.SimpleNamespace(appArgs=types.SimpleNamespace(secure=False)),
			"gui": types.SimpleNamespace(mainFrame=None, messageBox=lambda *a, **kw: None),
			"inputCore": types.SimpleNamespace(decide_handleRawKey=fake_ep.Decider(), NoInputGestureAction=Exception),
			"keyboardHandler": types.SimpleNamespace(
				KeyboardInputGesture=type("KG", (), {"__init__": lambda self, mods, vk, sc, ext: setattr(self, "isModifier", False), "script": None, "_generalizeModifiers": staticmethod(lambda m: m)}),
				canModifiersPerformAction=lambda m: False,
			),
			"logHandler": types.SimpleNamespace(log=types.SimpleNamespace(info=lambda *a, **kw: None, debug=lambda *a, **kw: None, warning=lambda *a, **kw: None, error=lambda *a, **kw: None)),
			"nvwave": types.SimpleNamespace(playWaveFile=lambda *a, **kw: None),
			"speech": fake_speech,
			"speech.commands": types.SimpleNamespace(CallbackCommand=fake_cb_cls, BaseCallbackCommand=fake_cb_cls, _CancellableSpeechCommand=object),
			"speech.priorities": types.SimpleNamespace(Spri=types.SimpleNamespace(NOW=spri_now, NORMAL=object())),
			"speech.types": types.SimpleNamespace(SpeechSequence=list),
			"speech.extensions": types.SimpleNamespace(post_speechPaused=fake_ep.Action(), pre_speechQueued=fake_ep.Action()),
			"systemUtils": fake_sysutils,
			"tones": types.SimpleNamespace(beep=lambda *a, **kw: None),
			"ui": fake_ui,
			"utils.security": fake_sec,
			"winUser": types.SimpleNamespace(VK_NONE=0),
			"wx": fake_wx,
		}
		with patch.dict(sys.modules, stubs):
			spec_compat = importlib.util.spec_from_file_location(f"{pkg_name}.remote.compat", os.path.join(ADDON_PKG, "remote", "compat.py"))
			compat_mod = importlib.util.module_from_spec(spec_compat)
			sys.modules[f"{pkg_name}.remote.compat"] = compat_mod
			spec_compat.loader.exec_module(compat_mod)

			# Off-thread call must marshal via wx.CallAfter
			is_main[0] = False
			compat_mod.delayedMessage("from-worker")
			self.assertEqual(len(calls), 1)
			self.assertEqual(calls[0][0], "callAfter")
			self.assertEqual(calls[0][2], ("from-worker",))

			# Main-thread call schedules 350ms timer, activates protection, executes inside wrap, and clears via CallbackCommand
			is_main[0] = True
			calls.clear()
			spoken_cmds.clear()
			wrap_state = {"inside": False, "seen_inside": False}
			def _wrap(fn):
				wrap_state["inside"] = True
				try:
					fn()
				finally:
					wrap_state["inside"] = False
			fake_ui.message = lambda text, **kw: (wrap_state.__setitem__("seen_inside", wrap_state["inside"]), calls.append(("msg", text, kw)))
			compat_mod.delayedMessage("status-msg", wrap=_wrap)
			self.assertTrue(compat_mod.isStatusSpeechActive())
			self.assertEqual(len(timers), 1)
			self.assertEqual(timers[0][0], 350)
			timers[0][1]()
			self.assertTrue(wrap_state["seen_inside"])
			self.assertEqual(calls[-1], ("msg", "status-msg", {"speechPriority": spri_now}))
			self.assertEqual(len(spoken_cmds), 1)
			spoken_cmds[0][0][0].fn()
			self.assertFalse(compat_mod.isStatusSpeechActive())

			# 2. LocalMachine.cancelSpeech must NOT interrupt active local status speech, then resumes after CallbackCommand
			spec_lm = importlib.util.spec_from_file_location(f"{pkg_name}.remote.localMachine", os.path.join(ADDON_PKG, "remote", "localMachine.py"))
			lm_mod = importlib.util.module_from_spec(spec_lm)
			spec_lm.loader.exec_module(lm_mod)
			lm = lm_mod.LocalMachine()
			compat_mod._markStatusSpeech("active status")
			calls.clear()
			lm.cancelSpeech()
			self.assertEqual(calls, [])
			compat_mod.clearStatusSpeech()
			lm.cancelSpeech()
			self.assertEqual(len(calls), 1)
			self.assertEqual(calls[0][0], "callAfter")

			# 3. configuration.SPEC["returnLocalOnDrop"] defaults to True
			spec_cfg = importlib.util.spec_from_file_location(f"{pkg_name}.remote.configuration", os.path.join(ADDON_PKG, "remote", "configuration.py"))
			cfg_mod = importlib.util.module_from_spec(spec_cfg)
			sys.modules[f"{pkg_name}.remote.configuration"] = cfg_mod
			spec_cfg.loader.exec_module(cfg_mod)
			self.assertEqual(cfg_mod.SPEC["returnLocalOnDrop"], "boolean(default=True)")

			# 4. Behavioral RemoteClient tests: unpaired key-up guard, follower mute refusal, unconditional auto-return
			spec_ci = importlib.util.spec_from_file_location(f"{pkg_name}.remote.connectionInfo", os.path.join(ADDON_PKG, "remote", "connectionInfo.py"))
			ci_mod = importlib.util.module_from_spec(spec_ci)
			sys.modules[f"{pkg_name}.remote.connectionInfo"] = ci_mod
			spec_ci.loader.exec_module(ci_mod)
			spec_proto = importlib.util.spec_from_file_location(f"{pkg_name}.remote.protocol", os.path.join(ADDON_PKG, "remote", "protocol.py"))
			proto_mod = importlib.util.module_from_spec(spec_proto)
			sys.modules[f"{pkg_name}.remote.protocol"] = proto_mod
			spec_proto.loader.exec_module(proto_mod)
			for mod_name in ("remote.secureDesktop", "remote.serializer", "remote.session", "remote.transport"):
				m = types.ModuleType(f"{pkg_name}.{mod_name}")
				m.SecureDesktopHandler = object
				m.JSONSerializer = object
				m.FollowerSession = object
				m.LeaderSession = object
				m.RelayTransport = object
				m.WebSocketRelayTransport = object
				sys.modules[f"{pkg_name}.{mod_name}"] = m
			fake_cues.disconnected = lambda *a, **kw: None
			spec_cl = importlib.util.spec_from_file_location(f"{pkg_name}.remote.client", os.path.join(ADDON_PKG, "remote", "client.py"))
			cl_mod = importlib.util.module_from_spec(spec_cl)
			spec_cl.loader.exec_module(cl_mod)

			sent_keys = []
			rc = object.__new__(cl_mod.RemoteClient)
			rc.onStateChanged = lambda: None
			rc.onLost = lambda: None
			rc.sendingKeys = True
			rc.keyModifiers = set()
			rc.hostPendingModifiers = set()
			rc.handledLocally = set()
			rc.forwarded = {}
			rc.localScripts = set()
			rc.manualMute = False
			rc.joined = True
			rc.secureDesktop = False
			rc.sdHandler = types.SimpleNamespace(leaveSecureDesktop=lambda: None)
			rc.localMachine = types.SimpleNamespace(receivingBraille=False)
			rc.info = types.SimpleNamespace(mode=ci_mod.ConnectionMode.LEADER)
			rc.session = types.SimpleNamespace(
				connectedFollowersCount=1,
				transport=types.SimpleNamespace(connected=True),
				unregisterBrailleInput=lambda: None,
				_stopFollowerLeftTimer=lambda: None,
				clearPeers=lambda: None,
			)
			rc._sendKey = lambda keyCode, pressed, scanCode=None: sent_keys.append((keyCode, pressed))

			# Unpaired key-up (e.g. Escape/Enter released after resumeControlAfterDialog) stays local
			res_up = rc.processKeyInput(vkCode=27, scanCode=1, extended=False, pressed=False)
			self.assertTrue(res_up)
			self.assertEqual(sent_keys, [])

			# Paired key-down then key-up forwards both cleanly
			res_down = rc.processKeyInput(vkCode=65, scanCode=30, extended=False, pressed=True)
			res_up2 = rc.processKeyInput(vkCode=65, scanCode=30, extended=False, pressed=False)
			self.assertFalse(res_down)
			self.assertFalse(res_up2)
			self.assertEqual(sent_keys, [((65, False), True), ((65, False), False)])

			# toggleMute refuses on follower and toggles on controller
			rc.info = types.SimpleNamespace(mode=ci_mod.ConnectionMode.FOLLOWER)
			rc.toggleMute()
			self.assertFalse(rc.manualMute)
			rc.info = types.SimpleNamespace(mode=ci_mod.ConnectionMode.LEADER)
			rc.toggleMute()
			self.assertTrue(rc.manualMute)

			# _checkControllerPeers always returns to local even without config option
			rc.sendingKeys = True
			rc.session.connectedFollowersCount = 0
			rc._checkControllerPeers()
			self.assertFalse(rc.sendingKeys)

			# _connectionLost always returns to local
			rc.sendingKeys = True
			rc.session.transport = fake_tr = rc.session.transport
			rc._connectionLost(fake_tr)
			self.assertFalse(rc.sendingKeys)
			self.assertFalse(rc.joined)

			# pushClipboard rejects >256 KiB payload without sending on transport
			sent_msgs = []
			rc.joined = True
			rc.session.connectedClientsCount = 1
			rc.session.transport.connected = True
			rc.session.transport = types.SimpleNamespace(connected=True, send=lambda *a, **kw: sent_msgs.append((a, kw)))
			sys.modules["api"].getClipData = lambda: "x" * (256 * 1024 + 10)
			rc.pushClipboard()
			self.assertEqual(sent_msgs, [])

			# FollowerSession.close() must NOT crash with AttributeError
			fake_tr_mod = types.ModuleType(f"{pkg_name}.remote.transport")
			fake_tr_mod.RelayTransport = object
			sys.modules[f"{pkg_name}.remote.transport"] = fake_tr_mod
			unreg = []
			sys.modules["braille.extensions"].filter_displaySize = types.SimpleNamespace(unregister=lambda fn: unreg.append(fn))
			sys.modules["braille"].filter_displaySize = sys.modules["braille.extensions"].filter_displaySize
			sys.modules["speech.extensions"].speechCanceled = fake_ep.Action()
			sys.modules["nvwave"].decide_playWaveFile = fake_ep.Decider()
			sys.modules["scriptHandler"] = types.SimpleNamespace()
			sys.modules["brailleInput"] = types.SimpleNamespace()
			spec_sess = importlib.util.spec_from_file_location(f"{pkg_name}.remote.session", os.path.join(ADDON_PKG, "remote", "session.py"))
			sess_mod = importlib.util.module_from_spec(spec_sess)
			spec_sess.loader.exec_module(sess_mod)
			fs = object.__new__(sess_mod.FollowerSession)
			fs.pressedKeys = {}
			fs.callbacksAdded = False
			fs.leaders = {}
			fs.followers = set()
			fs.transport = types.SimpleNamespace(close=lambda: unreg.append("transport.close"))
			fs.localMachine = types.SimpleNamespace(handleFilterDisplaySize="fds_cb", setBrailleDisplaySize=lambda s: None)
			fs.close()
			self.assertIn("transport.close", unreg)
			self.assertIn("fds_cb", unreg)

		# P2PTransferClient.upload raises p2p_disconnected immediately if is_file_ready drops
		import io
		from queue import Queue
		import transfer as tr_mod
		dead_q = Queue()
		dead_q.put('{"type":"ready"}')
		dead_peer = types.SimpleNamespace(is_file_ready=False, file_buffered_amount=lambda: 0, send_file_binary=lambda b: False, send_file_text=lambda s: False)
		offer = Offer("d" * 32, "p2p", "a.bin", 10, "0" * 32, "0" * 16)
		with self.assertRaises(tr_mod.TransferError) as ctx:
			tr_mod.P2PTransferClient(dead_peer, dead_q).upload(io.BytesIO(b"0123456789"), offer, "sec")
		self.assertEqual(ctx.exception.code, "p2p_disconnected")

		# 5. __init__.py & dialogs.py static contracts + dead-code removal
		init_src = (pathlib.Path(ADDON_PKG) / "__init__.py").read_text("utf-8")
		self.assertIn('gesture="kb:windows+shift+f11"', init_src)
		self.assertIn('"script_controlCenter"', init_src)
		self.assertIn("if self._by_controller():\n\t\t\treturn", init_src)
		self.assertIn("was_pending = self.client.pending", init_src)
		self.assertIn("if connected and self.client.controller:", init_src)
		self.assertIn('"Mute my microphone"', init_src)
		self.assertIn('"Unmute my microphone"', init_src)
		self.assertIn('"My microphone off"', init_src)
		self.assertIn('"My microphone on"', init_src)

		client_src = (pathlib.Path(ADDON_PKG) / "remote" / "client.py").read_text("utf-8")
		self.assertNotIn("lostWhileControlling", client_src)
		self.assertNotIn("_checkFollowerBack", client_src)
		self.assertNotIn('getRemoteConfig()["returnLocalOnDrop"]', client_src)

		dialogs_src = (pathlib.Path(ADDON_PKG) / "dialogs.py").read_text("utf-8")
		self.assertIn("class ControlCenterDialog", dialogs_src)
		self.assertNotIn("returnLocalOnDrop", dialogs_src)
		self.assertIn('"Allow the controlling computer to hear my microphone turning on and off"', dialogs_src)
		self.assertIn('"Turn on my microphone when connected"', dialogs_src)


if __name__ == "__main__":
	unittest.main()
