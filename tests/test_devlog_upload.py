import os
import sys
import tempfile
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
import devlog_upload as dl


class DevLogUploadTests(unittest.TestCase):
	def setUp(self):
		self._tmpdir = tempfile.TemporaryDirectory()
		self._orig_log_path = debuglog.LOG_PATH
		debuglog.LOG_PATH = os.path.join(self._tmpdir.name, "debug.log")
		dl._last_manual_hash = ""
		dl._last_manual_ts = 0.0

	def tearDown(self):
		debuglog.LOG_PATH = self._orig_log_path
		self._tmpdir.cleanup()

	def test_endpoint_url(self):
		self.assertEqual(
			dl.endpoint_url("wss://th-toonremote-relay.toon-nsw.workers.dev/"),
			"https://th-toonremote-relay.toon-nsw.workers.dev/devlog",
		)
		self.assertEqual(dl.endpoint_url("ws://127.0.0.1:8787"), "http://127.0.0.1:8787/devlog")

	def test_scrub_log_removes_secrets_room_hash_and_user_path(self):
		room_hash = "toon-" + "a1b2c3d4" * 8
		raw = (
			f"joined room={room_hash}\n"
			"key=my-super-secret-key token=abc123\n"
			"Authorization: Bearer eyJhbGciOi.fake\n"
			r"path C:\Users\ToonSecret\AppData\Roaming\nvda\addons"
		)
		clean = dl.scrub_log(raw)
		self.assertNotIn(room_hash, clean)
		self.assertIn("toon-a1b2c3d4...", clean)
		self.assertNotIn("my-super-secret-key", clean)
		self.assertNotIn("abc123", clean)
		self.assertNotIn("eyJhbGciOi.fake", clean)
		self.assertNotIn("ToonSecret", clean)
		self.assertIn(r"C:\Users\<user>", clean)

	def test_auto_upload_cooldown(self):
		dl._last_auto_ts = 0.0
		dl._last_auto_fail_ts = 0.0
		dl._auto_in_flight = False
		self.assertTrue(dl._can_send_auto(1000.0))
		# Checking cooldown does not consume it before upload finishes.
		self.assertTrue(dl._can_send_auto(1001.0))
		dl._record_auto_result(True, now=1000.0)
		self.assertFalse(dl._can_send_auto(1200.0))
		self.assertTrue(dl._can_send_auto(1601.0))
		# Failure triggers a short 60s backoff instead of burning the 10-minute cooldown.
		dl._last_auto_ts = 0.0
		dl._record_auto_result(False, now=2000.0)
		self.assertFalse(dl._can_send_auto(2030.0))
		self.assertTrue(dl._can_send_auto(2061.0))

	def test_upload_async_manual_posts_scrubbed_payload(self):
		posted = []
		done_event = __import__("threading").Event()

		def fake_post(url, payload, timeout=15.0):
			posted.append((url, payload))

		with patch.object(dl, "_post_json", side_effect=fake_post):
			queued = dl.upload_async(
				"manual",
				manual=True,
				relay_url="wss://relay.example",
				log_text=r"key=secret C:\Users\Alice\log.txt",
				on_done=lambda _ok: done_event.set(),
			)
			self.assertTrue(queued)
			self.assertTrue(done_event.wait(2.0))

		self.assertEqual(len(posted), 1)
		url, payload = posted[0]
		self.assertEqual(url, "https://relay.example/devlog")
		self.assertEqual(payload["reason"], "manual")
		self.assertNotIn("secret", payload["log_text"])
		self.assertNotIn("Alice", payload["log_text"])

	def test_filter_noise_and_manual_duplicate_detection(self):
		base_log = "2026-12-19 09:51:40.670 [voice] mute_changed muted=True"
		mutated_log = (
			base_log
			+ "\n2026-12-19 09:52:43.163 [devlog] uploaded reason=manual manual=True bytes=100"
			+ "\n2026-12-19 09:52:45.000 [test] hello-debug-log"
		)
		self.assertEqual(dl.compute_fingerprint(base_log), dl.compute_fingerprint(mutated_log))
		self.assertNotIn("[devlog]", dl.scrub_log(mutated_log))
		self.assertNotIn("[test]", dl.scrub_log(mutated_log))

		self.assertFalse(dl.is_duplicate_manual(base_log, now=100.0))
		dl._record_manual_sent(dl.compute_fingerprint(base_log), now=100.0)
		self.assertTrue(dl.is_duplicate_manual(mutated_log, now=150.0))
		self.assertFalse(dl.is_duplicate_manual(mutated_log, now=401.0))

		with_new_event = mutated_log + "\n2026-12-19 09:53:00.000 [p2p] state_change state=2"
		self.assertFalse(dl.is_duplicate_manual(with_new_event, now=150.0))

		self.assertTrue(dl.is_duplicate_manual("2026-12-19 09:52:43.163 [devlog] uploaded ok", now=150.0))

	def test_clear_log_on_success_and_keep_on_failure(self):
		debuglog.dlog("plugin", "sample event")
		self.assertTrue(os.path.isfile(debuglog.LOG_PATH))

		done_fail = __import__("threading").Event()
		with patch.object(dl, "_post_json", side_effect=OSError("offline")):
			queued = dl.upload_async(
				"manual",
				manual=True,
				relay_url="wss://relay.example",
				log_text="sample event",
				on_done=lambda _ok: done_fail.set(),
			)
			self.assertTrue(queued)
			self.assertTrue(done_fail.wait(2.0))
		self.assertTrue(os.path.isfile(debuglog.LOG_PATH))

		done_ok = __import__("threading").Event()
		with patch.object(dl, "_post_json", return_value=None):
			queued = dl.upload_async(
				"manual",
				manual=True,
				relay_url="wss://relay.example",
				log_text="sample event",
				on_done=lambda _ok: done_ok.set(),
			)
			self.assertTrue(queued)
			self.assertTrue(done_ok.wait(2.0))
		self.assertFalse(os.path.exists(debuglog.LOG_PATH))
		self.assertTrue(debuglog.clear())  # idempotent when already deleted

	def test_clear_preserves_bytes_appended_after_snapshot(self):
		debuglog.dlog("plugin", "before-upload")
		text, snap_size = debuglog.read_tail_with_size(100)
		self.assertIn("before-upload", text)
		self.assertGreater(snap_size, 0)
		debuglog.dlog("plugin", "during-upload")
		self.assertTrue(debuglog.clear(uploaded_bytes=snap_size))
		self.assertTrue(os.path.isfile(debuglog.LOG_PATH))
		remaining = debuglog.read_tail(100)
		self.assertNotIn("before-upload", remaining)
		self.assertIn("during-upload", remaining)

	def test_upload_async_skips_empty_or_noise_only_log(self):
		with patch.object(dl, "_post_json") as mock_post:
			self.assertFalse(dl.upload_async("manual", manual=True, relay_url="wss://relay.example", log_text=""))
			self.assertFalse(
				dl.upload_async(
					"manual",
					manual=True,
					relay_url="wss://relay.example",
					log_text="2026-12-20 10:00:00.000 [devlog] uploaded ok\n2026-12-20 10:00:01.000 [test] noise",
				)
			)
			self.assertEqual(mock_post.call_count, 0)
			self.assertFalse(dl._manual_in_flight)
			self.assertFalse(dl._auto_in_flight)


if __name__ == "__main__":
	unittest.main()
