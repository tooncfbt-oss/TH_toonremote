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
		finally:
			os.unlink(p)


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


if __name__ == "__main__":
	unittest.main()
