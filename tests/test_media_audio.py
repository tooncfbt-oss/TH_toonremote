from array import array
import ctypes as ct
import math
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ADDON_PKG = os.path.join(
	os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
	"globalPlugins",
	"TH_toonremote",
)
if ADDON_PKG not in sys.path:
	sys.path.insert(0, ADDON_PKG)

import debuglog
import media_audio as ma


def _sine_stereo_48k(freq: float = 440.0, frames: int = ma.FRAME_SAMPLES, amp: int = 12000) -> bytes:
	out = array("h")
	for n in range(frames):
		val = int(amp * math.sin(2.0 * math.pi * freq * n / ma.SAMPLE_RATE))
		out.append(val)
		out.append(val)
	if sys.byteorder != "little":
		out.byteswap()
	return out.tobytes()


class MediaAudioTests(unittest.TestCase):
	def setUp(self):
		self._tmpdir = tempfile.TemporaryDirectory()
		self._orig_log_path = debuglog.LOG_PATH
		debuglog.LOG_PATH = os.path.join(self._tmpdir.name, "media_test.log")

	def tearDown(self):
		debuglog.LOG_PATH = self._orig_log_path
		self._tmpdir.cleanup()

	def test_com_struct_layouts_32_and_64_bit(self):
		self.assertEqual(ct.sizeof(ma._WAVEFORMATEX), 18)
		self.assertEqual(ma._PROPVARIANT.cbSize.offset, 8)
		if struct.calcsize("P") == 8:
			self.assertEqual(ct.sizeof(ma._PROPVARIANT), 24)
			self.assertEqual(ma._PROPVARIANT.pBlobData.offset, 16)
		else:
			self.assertEqual(ct.sizeof(ma._PROPVARIANT), 16)
			self.assertEqual(ma._PROPVARIANT.pBlobData.offset, 12)

	def test_stereo_opus_roundtrip_correlation(self):
		enc = ma.StereoOpusEncoder()
		dec = ma.StereoOpusDecoder()
		try:
			pcm = _sine_stereo_48k(440.0)
			pkt = enc.encode(pcm)
			self.assertGreater(len(pkt), 10)
			out = dec.decode(pkt)
			self.assertEqual(len(out), ma.FRAME_BYTES)
			samples = array("h")
			samples.frombytes(out)
			peak = max(abs(s) for s in samples)
			self.assertGreater(peak, 3000)
		finally:
			enc.close()
			dec.close()

	def test_stereo_ulaw_roundtrip_no_dc_offset(self):
		enc = ma.StereoUlawEncoder()
		dec = ma.StereoUlawDecoder()
		pcm = _sine_stereo_48k(440.0)
		pkt = enc.encode(pcm)
		self.assertTrue(pkt.startswith(ma.ULAW_MAGIC))
		out = dec.decode(pkt)
		self.assertEqual(len(out), ma.FRAME_BYTES)

		orig = array("h")
		orig.frombytes(pcm)
		recv = array("h")
		recv.frombytes(out)
		mean_dc = sum(recv) / len(recv)
		self.assertLess(abs(mean_dc), 250.0)
		# Positive correlation with original 440 Hz sine wave
		corr = sum(a * b for a, b in zip(orig, recv))
		self.assertGreater(corr, 1e9)

	def test_universal_decoder_returns_silence_when_opus_missing(self):
		dec = ma.UniversalStereoDecoder()
		dec._opus = None
		out = dec.decode(ma.CODEC_OPUS, b"\xaa\xbb\xcc\xdd")
		self.assertEqual(out, b"\x00" * ma.FRAME_BYTES)

	def test_pcm_converter_44100_float_24bit_and_51_downmix(self):
		# 44.1 kHz float32 stereo across two chunks
		conv = ma.PcmTo48kStereo(44100, 2, 32, True)
		fl = array("f")
		for i in range(1000):
			s = 0.25 * math.sin(2.0 * math.pi * 440.0 * i / 44100.0)
			fl.append(s)
			fl.append(s)
		raw = fl.tobytes()
		frames1 = conv.convert(raw[: len(raw) // 2])
		frames2 = conv.convert(raw[len(raw) // 2 :])
		all_frames = frames1 + frames2
		self.assertGreaterEqual(len(all_frames), 1)
		self.assertEqual(len(all_frames[0]), ma.FRAME_BYTES)

		# 5.1 (6 ch) 16-bit where only Center channel (index 2) has signal
		conv51 = ma.PcmTo48kStereo(48000, 6, 16, False)
		s51 = array("h")
		for _ in range(ma.FRAME_SAMPLES):
			s51.extend((0, 0, 10000, 0, 0, 0))
		out51 = conv51.convert(s51.tobytes())
		self.assertEqual(len(out51), 1)
		dec51 = array("h")
		dec51.frombytes(out51[0])
		self.assertGreater(dec51[0], 6500)
		self.assertGreater(dec51[1], 6500)

		# 24-bit stereo PCM
		conv24 = ma.PcmTo48kStereo(48000, 2, 24, False)
		sample24 = (10000 << 8).to_bytes(3, "little", signed=True)
		out24 = conv24.convert(sample24 * (ma.FRAME_SAMPLES * 2))
		self.assertEqual(len(out24), 1)

	def test_media_cipher_med1_aad_and_auth(self):
		c1 = ma.MediaCipher("secret-room-key-123")
		c2 = ma.MediaCipher("secret-room-key-123")
		c_wrong = ma.MediaCipher("wrong-key")
		pkt = c1.seal(7, ma.CODEC_OPUS, b"hello-opus")
		self.assertTrue(pkt.startswith(ma.MEDIA_MAGIC))
		# Tampered header fails AAD
		bad = bytearray(pkt)
		bad[16] = ma.CODEC_ULAW
		self.assertIsNone(c2.open(bytes(bad)))
		self.assertIsNone(c_wrong.open(pkt))
		self.assertEqual(c2.open(pkt), (7, ma.CODEC_OPUS, b"hello-opus"))

	def test_media_audio_receiver_end_to_end_with_mock_waveout(self):
		played = []

		class FakeWaveOut:
			def __init__(self, log=None):
				pass

			def queued(self):
				return 0

			def play(self, pcm):
				played.append(pcm)
				return True

			def close(self):
				pass

		enc = ma.StereoOpusEncoder()
		try:
			with patch.object(ma, "_StereoWaveOut", FakeWaveOut):
				rx = ma.MediaAudioReceiver("k-e2e-test")
				rx.start()
				try:
					deadline = time.monotonic() + 2.0
					while rx._cipher is None and time.monotonic() < deadline:
						time.sleep(0.01)
					self.assertIsNotNone(rx._cipher)
					pcm = _sine_stereo_48k(440.0)
					for seq in range(1, 5):
						pkt = rx._cipher.seal(seq, ma.CODEC_OPUS, enc.encode(pcm))
						rx.feed_packet(pkt)
					deadline = time.monotonic() + 2.0
					while len(played) < 3 and time.monotonic() < deadline:
						time.sleep(0.02)
					self.assertGreaterEqual(len(played), 3)
					self.assertEqual(len(played[0]), ma.FRAME_BYTES)
				finally:
					rx.stop()
		finally:
			enc.close()

	def test_completion_handler_pinning_and_release(self):
		h = ma._CompletionHandlerCOM(lambda _op: None)
		self.assertIn(h, ma._ACTIVE_HANDLERS)
		h.release_initial_ref()
		self.assertNotIn(h, ma._ACTIVE_HANDLERS)

	def test_force_ulaw_codec_negotiation(self):
		enc = ma.SwitchableStereoEncoder(force_ulaw=True)
		try:
			codec_id, pkt = enc.encode(_sine_stereo_48k(440.0))
			self.assertEqual(codec_id, ma.CODEC_ULAW)
			self.assertTrue(pkt.startswith(ma.ULAW_MAGIC))
		finally:
			enc.close()

	def test_pcm_converter_32bit_int(self):
		conv = ma.PcmTo48kStereo(48000, 2, 32, False)
		arr = array("i", [10000 << 16, -10000 << 16] * ma.FRAME_SAMPLES)
		if sys.byteorder != "little":
			arr.byteswap()
		frames = conv.convert(arr.tobytes())
		self.assertEqual(len(frames), 1)
		out = array("h")
		out.frombytes(frames[0])
		self.assertEqual(out[0], 10000)
		self.assertEqual(out[1], -10000)

	def test_p2p_voice_ready_change_callback(self):
		import p2p
		ready_a, ready_b = [], []
		pa = pb = None

		def sig_a(payload):
			if pb is not None:
				pb.handle_signal(payload)

		def sig_b(payload):
			if pa is not None:
				pa.handle_signal(payload)

		# Use a Queue so signaling happens off the libdatachannel callback thread (matching real usage)
		import queue, threading
		qa, qb = queue.Queue(), queue.Queue()
		stop_q = threading.Event()

		def pump(q, target_fn):
			while not stop_q.is_set():
				try:
					item = q.get(timeout=0.05)
					target_fn(item)
				except queue.Empty:
					pass

		pa = p2p.P2PPeer(
			is_offerer=True, send_signal=lambda p: qb.put(p), on_mode_change=lambda _m: None,
			on_voice_data=lambda _d: None, on_file_message=lambda _m: None,
			on_voice_ready_change=lambda r: ready_a.append(r), ice_servers=[],
		)
		pb = p2p.P2PPeer(
			is_offerer=False, send_signal=lambda p: qa.put(p), on_mode_change=lambda _m: None,
			on_voice_data=lambda _d: None, on_file_message=lambda _m: None,
			on_voice_ready_change=lambda r: ready_b.append(r), ice_servers=[],
		)
		ta = threading.Thread(target=pump, args=(qa, pa.handle_signal), daemon=True)
		tb = threading.Thread(target=pump, args=(qb, pb.handle_signal), daemon=True)
		ta.start()
		tb.start()
		try:
			pb.start()
			pa.start()
			deadline = time.monotonic() + 5.0
			while (True not in ready_a or True not in ready_b) and time.monotonic() < deadline:
				time.sleep(0.02)
			self.assertIn(True, ready_a)
			self.assertIn(True, ready_b)
		finally:
			stop_q.set()
			pa.close()
			pb.close()


if __name__ == "__main__":
	unittest.main()
