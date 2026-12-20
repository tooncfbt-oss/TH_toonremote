import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
import threading
import unittest

ADDON_PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "globalPlugins", "TH_toonremote")
if ADDON_PKG not in sys.path:
	sys.path.insert(0, ADDON_PKG)

import debuglog
from p2p import P2PPeer
from transfer import Offer, P2PTransferClient
from voice import VoiceCipher, pack_voice_batch, unpack_voice_batch


class P2PTests(unittest.TestCase):
	def setUp(self):
		self._tmpdir = tempfile.TemporaryDirectory()
		self._orig_log_path = debuglog.LOG_PATH
		debuglog.LOG_PATH = os.path.join(self._tmpdir.name, "p2p_test.log")

	def tearDown(self):
		debuglog.LOG_PATH = self._orig_log_path
		self._tmpdir.cleanup()

	def test_cand_type_parsing(self):
		self.assertEqual(
			P2PPeer._cand_type("candidate:1 1 UDP 2122260223 192.168.1.2 50000 typ host"),
			"host",
		)
		self.assertEqual(
			P2PPeer._cand_type("candidate:2 1 UDP 1686052607 203.0.113.5 54321 typ srflx raddr 192.168.1.2 rport 50000"),
			"srflx",
		)
		self.assertEqual(P2PPeer._cand_type("malformed"), "unknown")

	def test_p2p_voice_and_file_transfer(self):
		q_a_file: Queue = Queue()
		q_b_file: Queue = Queue()
		voice_received = threading.Event()
		voice_box: list[bytes] = []
		voice_a_received = threading.Event()
		voice_a_box: list[bytes] = []
		a_p2p = threading.Event()
		b_p2p = threading.Event()
		ctrl_a_box: list[str] = []
		ctrl_b_box: list[str] = []
		ctrl_a_received = threading.Event()
		ctrl_b_received = threading.Event()

		peer_a_ref: list[P2PPeer] = []
		peer_b_ref: list[P2PPeer] = []

		def send_to_b(msg: dict):
			if peer_b_ref:
				peer_b_ref[0].handle_signal(msg)

		def send_to_a(msg: dict):
			if peer_a_ref:
				peer_a_ref[0].handle_signal(msg)

		def on_b_voice(data: bytes):
			voice_box.append(data)
			voice_received.set()

		def on_a_voice(data: bytes):
			voice_a_box.append(data)
			voice_a_received.set()

		def on_a_ctrl(text: str):
			ctrl_a_box.append(text)
			ctrl_a_received.set()

		def on_b_ctrl(text: str):
			ctrl_b_box.append(text)
			ctrl_b_received.set()

		peer_a = P2PPeer(
			is_offerer=True,
			send_signal=send_to_b,
			on_mode_change=lambda m: a_p2p.set() if m == "p2p" else None,
			on_voice_data=on_a_voice,
			on_file_message=q_a_file.put,
			on_control_message=on_a_ctrl,
			ice_servers=[],
		)
		peer_b = P2PPeer(
			is_offerer=False,
			send_signal=send_to_a,
			on_mode_change=lambda m: b_p2p.set() if m == "p2p" else None,
			on_voice_data=on_b_voice,
			on_file_message=q_b_file.put,
			on_control_message=on_b_ctrl,
			ice_servers=[],
		)
		peer_a_ref.append(peer_a)
		peer_b_ref.append(peer_b)

		try:
			peer_b.start()
			peer_a.start()
			self.assertTrue(a_p2p.wait(5.0), "Peer A did not reach P2P mode")
			self.assertTrue(b_p2p.wait(5.0), "Peer B did not reach P2P mode")

			import time
			deadline = time.monotonic() + 3.0
			while time.monotonic() < deadline and not (peer_a.is_control_ready and peer_b.is_control_ready):
				time.sleep(0.02)
			self.assertTrue(peer_a.is_control_ready, "Peer A control channel not ready")
			self.assertTrue(peer_b.is_control_ready, "Peer B control channel not ready")

			self.assertTrue(peer_a.send_control('{"type":"key","vk_code":65,"pressed":true}'))
			self.assertTrue(ctrl_b_received.wait(3.0), "Control message not received by Peer B")
			self.assertEqual(ctrl_b_box[0], '{"type":"key","vk_code":65,"pressed":true}')

			self.assertTrue(peer_b.send_control('{"type":"speak","sequence":["hello"]}'))
			self.assertTrue(ctrl_a_received.wait(3.0), "Control message not received by Peer A")
			self.assertEqual(ctrl_a_box[0], '{"type":"speak","sequence":["hello"]}')

			# 1. Test E2EE voice packet over P2P unreliable DataChannel
			cipher_tx = VoiceCipher("p2p-secret", "voice_controller_to_controlled")
			cipher_rx = VoiceCipher("p2p-secret", "voice_controller_to_controlled")
			frames = [b"\x11\x22\x33", b"\x44\x55\x66"]
			sealed = cipher_tx.seal(1, pack_voice_batch(frames))
			self.assertTrue(peer_a.send_voice(sealed))
			self.assertTrue(voice_received.wait(3.0), "Voice packet not received over P2P")
			opened = cipher_rx.open(1, voice_box[0])
			self.assertEqual(unpack_voice_batch(opened), frames)

			# 1b. Bidirectional: Peer B (answerer) -> Peer A (offerer)
			self.assertTrue(peer_b.send_voice(sealed))
			self.assertTrue(voice_a_received.wait(3.0), "Voice packet from answerer not received over P2P")
			opened_a = cipher_rx.open(1, voice_a_box[0])
			self.assertEqual(unpack_voice_batch(opened_a), frames)

			# 2. Test 1.2 MB E2EE file transfer over P2P reliable DataChannel
			with tempfile.TemporaryDirectory() as tmpdir:
				tmp = Path(tmpdir)
				src_file = tmp / "p2p_sample.bin"
				payload = os.urandom(1_200_000)
				src_file.write_bytes(payload)
				out_dir = tmp / "downloads"
				out_dir.mkdir()

				job_id = "b" * 32
				secret = "p2p-file-secret"
				offer = Offer(job_id, "p2p", "p2p_sample.bin", len(payload), os.urandom(16).hex(), os.urandom(8).hex())
				dl_result = {}

				def run_dl():
					dl_result["path"] = P2PTransferClient(peer_b, q_b_file).download(offer, out_dir, secret)

				dt = threading.Thread(target=run_dl, daemon=True)
				dt.start()
				with src_file.open("rb") as f:
					P2PTransferClient(peer_a, q_a_file).upload(f, offer, secret)
				dt.join(timeout=10.0)
				self.assertEqual(dl_result["path"].read_bytes(), payload)
		finally:
			peer_a.close()
			peer_b.close()

	def test_p2p_transfer_paces_chunks_when_audio_active(self):
		from unittest.mock import patch
		import transfer

		class FakePeer:
			is_file_ready = True

			def __init__(self, rx_queue):
				self.rx_queue = rx_queue
				self.sent_sizes = []
				self.total = 0

			def file_buffered_amount(self):
				return 0

			def send_file_binary(self, payload):
				data_len = len(payload) - transfer._OFFSET_STRUCT.size
				self.sent_sizes.append(data_len)
				self.total += data_len
				self.rx_queue.put(f'{{"type":"ack","offset":{self.total}}}')
				return True

			def send_file_text(self, text):
				if '"done"' in text:
					self.rx_queue.put('{"type":"complete"}')
				return True

		for active, expected_max in ((True, transfer.AUDIO_CHUNK_SIZE), (False, transfer.CHUNK_SIZE)):
			q: Queue = Queue()
			q.put('{"type":"ready"}')
			peer = FakePeer(q)
			data = os.urandom(100_000)
			offer = Offer("c" * 32, "p2p", "clip.bin", len(data), os.urandom(16).hex(), os.urandom(8).hex())
			import io
			with patch.object(transfer, "sleep") as mock_sleep:
				P2PTransferClient(peer, q, audio_active=lambda a=active: a).upload(io.BytesIO(data), offer, "sec")
			self.assertLessEqual(max(peer.sent_sizes), expected_max)
			if active:
				self.assertGreater(mock_sleep.call_count, 0)
			else:
				self.assertEqual(mock_sleep.call_count, 0)


if __name__ == "__main__":
	unittest.main()
