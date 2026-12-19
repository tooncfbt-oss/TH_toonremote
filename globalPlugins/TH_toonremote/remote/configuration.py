# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Configuration adapted from NVDA Remote Access for TH Toon Remote."""

import config

SPEC = {
	"confirmDisconnectAsFollower": "boolean(default=True)",
	"autoconnect": "boolean(default=False)",
	"mode": "option('master', 'slave', default='master')",
	"key": "string(default='')",
	"autoPrivacy": "option('control', 'normal', 'mic', 'files', default='normal')",
	"uiLanguage": "option('th', 'en', default='th')",
	# how many connections this computer made from the Connect dialog in each mode (the more used one is
	# selected first when the dialog opens)
	"usedMaster": "integer(default=0, min=0)",
	"usedSlave": "integer(default=0, min=0)",
	# added 2026-12-04 (user): connection report, microphone privacy, control mode after a drop
	"reportConnectionTypes": "boolean(default=False)",
	"micSoundsToController": "boolean(default=False)",
	"micOnConnect": "boolean(default=False)",
	"returnLocalOnDrop": "boolean(default=False)",
	"trustedFingerprint": "string(default='')",
	"seenMOTD": "string(default='')",
	"relayUrl": "string(default='wss://th-toonremote-relay.toon-nsw.workers.dev')",
	"enableP2P": "boolean(default=True)",
	"reportConnectionMode": "boolean(default=True)",
	"autoSendDevLog": "boolean(default=True)",
}


def register():
	config.conf.spec["TH_toonremote"] = SPEC


def getRemoteConfig():
	if "TH_toonremote" not in config.conf.spec:
		register()
	return config.conf["TH_toonremote"]
