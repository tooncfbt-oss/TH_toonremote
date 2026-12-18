# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

from enum import StrEnum

PROTOCOL_VERSION: int = 2


class RemoteMessageType(StrEnum):
	# Connection and Protocol Messages
	PROTOCOL_VERSION = "protocol_version"
	JOIN = "join"
	CHANNEL_JOINED = "channel_joined"
	CLIENT_JOINED = "client_joined"
	CLIENT_LEFT = "client_left"

	# Control Messages
	KEY = "key"
	SPEAK = "speak"
	CANCEL = "cancel"
	PAUSE_SPEECH = "pause_speech"
	TONE = "tone"
	WAVE = "wave"
	SEND_SAS = "send_SAS"  # Send Secure Attention Sequence
	INDEX = "index"

	# Display and Braille Messages
	DISPLAY = "display"
	BRAILLE_INPUT = "braille_input"
	SET_BRAILLE_INFO = "set_braille_info"
	SET_DISPLAY_SIZE = "set_display_size"

	# Clipboard Operations
	SET_CLIPBOARD_TEXT = "set_clipboard_text"

	# System Messages
	MOTD = "motd"
	VERSION_MISMATCH = "version_mismatch"
	PING = "ping"
	ERROR = "error"
	NVDA_NOT_CONNECTED = (
		"nvda_not_connected"  # This was added in version 2 but never implemented on the server
	)


	TOON_TRANSFER_BUSY = "toon_transfer_busy"
	TOON_FILE_OFFER = "toon_file_offer"
	TOON_FILE_REPLY = "toon_file_reply"
	TOON_FILE_READY = "toon_file_ready"
	TOON_PRIVACY = "toon_privacy"
	TOON_P2P_SIGNAL = "toon_p2p_signal"
	TOON_MEDIA_AUDIO = "toon_media_audio"
