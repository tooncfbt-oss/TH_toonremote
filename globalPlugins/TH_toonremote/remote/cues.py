# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

import os
from typing import TypedDict

import nvwave
import ui

from ..i18n import tr as _
from .compat import delayedMessage

# <add-on>\sounds: this file is <add-on>\globalPlugins\TH_toonremote\remote\cues.py
SOUNDS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "sounds")


class Cue(TypedDict, total=False):
	wave: str | None
	message: str | None


# Declarative dictionary of all possible cues (translated dynamically in _playCue / controlServerConnected)
CUES: dict[str, Cue] = {
	"connected": {
		"wave": "connected",
	},
	"disconnected": {
		"wave": "disconnected",
		"message": "Disconnected",
	},
	"controlServerConnected": {
		"wave": "controlled",
		"message": "Connected as controlled computer",
	},
	"clientConnected": {
		"wave": "controlling",  # the two computers have met (NVDA Remote's own sound name)
	},
	"clientDisconnected": {
		"wave": "disconnected",  # as in NVDA Remote
	},
	"clipboardPushed": {
		"wave": "clipboardPush",
		"message": "Clipboard sent",
	},
	"clipboardReceived": {
		"wave": "clipboardReceive",
		"message": "Clipboard received",
	},
}


def _playCue(cueName: str) -> None:
	"""Helper function to play a cue by name"""
	# Play the sound from <add-on>\sounds (the user's set, 2026-12-01; names as in NVDA Remote)
	if wave := CUES[cueName].get("wave"):
		path = os.path.join(SOUNDS, wave + ".wav")
		if os.path.isfile(path):
			nvwave.playWaveFile(path, asynchronous=True)

	# Show message if specified
	if message := CUES[cueName].get("message"):
		delayedMessage(_(message))


def connected():
	_playCue("connected")


def disconnected(wasControlling=False):
	"""wasControlling: the keys were going to the other computer, so also say they are back here."""
	if not wasControlling:
		_playCue("disconnected")
		return
	path = os.path.join(SOUNDS, CUES["disconnected"]["wave"] + ".wav")
	if os.path.isfile(path):
		nvwave.playWaveFile(path, asynchronous=True)
	# Translators: the session ended while this computer was controlling the other one
	delayedMessage(_("Disconnected. Controlling this computer."))


def controlServerConnected(wave=True, message=None):
	"""wave=False: another computer is already in the room and its controlling.wav is playing (not cut off).
	message: said instead of "Connected as controlled computer" (the connection type report)."""
	if wave:
		path = os.path.join(SOUNDS, CUES["controlServerConnected"]["wave"] + ".wav")
		if os.path.isfile(path):
			nvwave.playWaveFile(path, asynchronous=True)
	delayedMessage(message or _(CUES["controlServerConnected"]["message"]))


def report_label(privacy):
	"""The connection type in the connection report ("Connected with ...", "Target connected with ...")."""
	from .connectionInfo import Privacy

	return {
		# Translators: connection type in the connection report, e.g. "Connected with Normal connection"
		Privacy.CONTROL: _("Normal connection"),
		Privacy.NORMAL: _("Both microphone and file transfer"),
		Privacy.MIC: _("Microphone only"),
		Privacy.FILES: _("File transfer only"),
	}[Privacy(privacy)]


def clientConnected():
	_playCue("clientConnected")


def clientDisconnected():
	_playCue("clientDisconnected")


def clipboardPushed():
	_playCue("clipboardPushed")


def clipboardReceived():
	_playCue("clipboardReceived")
