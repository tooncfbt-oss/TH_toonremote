# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Connection details adapted from NVDA Remote Access."""

from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
import hashlib


@lru_cache(maxsize=8)
def roomName(key: str) -> str:
	"""The name the servers see instead of the key (relay channel and audio-server key).

	One-way (PBKDF2-HMAC-SHA256, 100,000 rounds), so the relay server never learns the key itself, while the two
	computers still meet in the same room. The end-to-end encryption keys are made from the real key, which
	therefore never leaves the two computers. 69 ASCII characters, within the 128-byte limit."""
	digest = hashlib.pbkdf2_hmac("sha256", key.encode("utf-8"), b"toon-remote-room-v1", 100_000)
	return "toon-" + digest.hex()

DEFAULT_RELAY_URL = "wss://th-toonremote-relay.toon-nsw.workers.dev"


class ConnectionMode(StrEnum):
	LEADER = "master"
	FOLLOWER = "slave"


class Privacy(StrEnum):
	"""What else a connection may do besides control (control and clipboard always work)."""
	NORMAL = "normal"
	MIC = "mic"
	FILES = "files"
	# automatic connection at NVDA start: default is control, or any privacy mode chosen in Settings
	CONTROL = "control"

	@property
	def allowsMic(self):
		return self in (Privacy.NORMAL, Privacy.MIC)

	@property
	def allowsFiles(self):
		return self in (Privacy.NORMAL, Privacy.FILES)


@dataclass(frozen=True)
class ConnectionInfo:
	mode: ConnectionMode
	key: str
	privacy: Privacy = Privacy.NORMAL
	relayUrl: str = DEFAULT_RELAY_URL
	hostname: str = "127.0.0.1"
	port: int = 0
	# Only the internal secure desktop loopback relay uses an ephemeral certificate.
	insecure: bool = False
	fingerprint: str | None = None

	@property
	def room(self) -> str:
		"""What is sent to the server as the channel: derived from the key for the relay; the private local
		secure-desktop channel (insecure loopback, random name) is used as it is."""
		if self.insecure:
			return self.key
		return roomName(self.key)
