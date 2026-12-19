import os
import sys
import unittest
from unittest.mock import patch

ADDON_PKG = os.path.join(
	os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
	"globalPlugins",
	"TH_toonremote",
)
if ADDON_PKG not in sys.path:
	sys.path.insert(0, ADDON_PKG)

import devlog_upload as dl


class DevLogUploadTests(unittest.TestCase):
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
		self.assertTrue(dl._can_send_auto(1000.0))
		self.assertFalse(dl._can_send_auto(1200.0))
		self.assertTrue(dl._can_send_auto(1601.0))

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


if __name__ == "__main__":
	unittest.main()
