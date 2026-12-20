# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Remote client adapted from NVDA Remote Access for TH Toon Remote."""

from dataclasses import replace
from functools import partial

import api
import braille
import core
import globalVars
import gui
import inputCore
from keyboardHandler import KeyboardInputGesture, canModifiersPerformAction
from logHandler import log
import tones
import ui
from utils.security import isRunningOnSecureDesktop
from speech.priorities import Spri
import winUser
import wx

from ..i18n import tr as _
from . import compat, cues
from .configuration import getRemoteConfig
from .connectionInfo import ConnectionInfo, ConnectionMode, Privacy
from .localMachine import LocalMachine
from .protocol import RemoteMessageType
from .secureDesktop import SecureDesktopHandler
from .serializer import JSONSerializer
from .session import FollowerSession, LeaderSession
from .transport import RelayTransport, WebSocketRelayTransport


class RemoteClient:
	def __init__(self, onStateChanged, onJoined, onLost, certificatePrompt):
		self.onStateChanged = onStateChanged
		self.onJoined = onJoined
		self.onLost = onLost
		self.certificatePrompt = certificatePrompt
		self.localScripts = set()
		self.localMachine = LocalMachine()
		self.session = None
		self.info = None
		self._callbacks = []
		self.joined = False
		self.terminated = False
		self.secureDesktop = isRunningOnSecureDesktop()
		self.keyModifiers = set()
		self.hostPendingModifiers = set()
		self.handledLocally = set()
		self.forwarded = {}
		self.sendingKeys = False
		self.manualMute = False
		self.onResult = None
		self.keyChecked = True  # the secure-desktop copy joins its own private channel, nothing to check
		self.sdHandler = SecureDesktopHandler()
		compat.decide_handleRawKey.register(self.processKeyInput)
		if self.secureDesktop:
			if info := self.sdHandler.initializeSecureDesktop():
				self._start(info)
				self.session.transport.connectedEvent.wait(self.sdHandler.SD_CONNECT_BLOCK_TIMEOUT)

	@property
	def pending(self):
		return self.session is not None

	@property
	def controller(self):
		info = self.info
		return info is not None and info.mode == ConnectionMode.LEADER

	@property
	def transport(self):
		session = self.session
		return session.transport if session is not None else None

	def isConnected(self):
		transport = self.transport
		return self.joined and transport is not None and transport.connected

	def connect(self, mode, key, privacy=Privacy.NORMAL, onResult=None):
		"""onResult(None) once the key is checked and the session joined, or onResult(message) when the key is
		used by another pair or the server cannot be reached (the connection is then closed)."""
		if not (self.pending or self.secureDesktop or self.terminated or globalVars.appArgs.secure):
			self.onResult = onResult
			self.keyChecked = False
			self._start(ConnectionInfo(mode, key, Privacy(privacy), relayUrl=getRemoteConfig()["relayUrl"]))

	def _report(self, error):
		callback, self.onResult = self.onResult, None
		if callback is not None:
			callback(error)
			return True
		return False

	def _start(self, info):
		if info.insecure:
			transport = RelayTransport.create(info, JSONSerializer())
		else:
			transport = WebSocketRelayTransport.create(info, JSONSerializer())
		self.info = info
		self.session = (LeaderSession if self.controller else FollowerSession)(self.localMachine, transport)
		if not self.controller and not self.secureDesktop:
			self.sdHandler.followerSession = self.session
		self._callbacks.clear()
		for event, handler in (
			(transport.transportCertificateAuthenticationFailed, self._certificateFailed),
			(transport.transportConnectionFailed, self._connectionFailed),
			(transport.transportDisconnected, self._connectionLost),
			(transport.transportClosing, self._closed),
		):
			callback = partial(wx.CallAfter, handler, transport)
			self._callbacks.append(callback)
			event.register(callback)
		transport.registerInbound(RemoteMessageType.CHANNEL_JOINED, self._channelJoined)
		if self.controller:
			transport.registerInbound(RemoteMessageType.CLIENT_LEFT, self._checkControllerPeers)
		self.onStateChanged()
		transport.reconnectorThread.start()

	def _channelJoined(self, channel, clients=None):
		if self.joined or self.info is None or channel != self.info.room:
			return
		# Only one pair per key: on the first join, another computer of our own mode in the room means another
		# pair is using this key. Leave before anything is sent. Not checked on automatic reconnects, where our own
		# dropped connection may still be listed for a while.
		if not self.keyChecked:
			self.keyChecked = True
			mine = str(self.info.mode)
			if any(isinstance(c, dict) and c.get("connection_type") == mine for c in (clients or ())):
				log.info("TH Toon Remote key already in use by another pair")
				self.disconnect(silent=True, keepResult=True)
				if not self._report(_("This key is already in use. Choose another key.")):
					compat.delayedMessage(_("This key is already in use. Choose another key."))
				return
		self.joined = True
		if self.session is not None:
			self.session.handleChannelJoined(channel, clients)
		self.onStateChanged()
		self._report(None)
		if not self.secureDesktop:
			self.onJoined(self.info)
		# Bug fix 2026-12-04 ("controlling" sound not heard): the session has just played controlling.wav for every
		# computer already in the room; NVDA stops a playing wave when the next one starts, so playing our own
		# connected/controlled sound now cut it off. NVDA Remote plays its own sound first (at the TCP connect) and
		# controlling.wav last, so here our own sound is played only when nobody else is in the room yet.
		quiet = bool(self.session.connectedClientsCount)
		cfg = getRemoteConfig()
		report = cfg["reportConnectionTypes"] and not self.secureDesktop and self.info.privacy != Privacy.NORMAL
		if self.controller:
			if not quiet:
				cues.connected()
			if report:
				compat.delayedMessage(_("Connected with {type}").format(type=cues.report_label(self.info.privacy)))
			else:
				compat.delayedMessage(_("Connected"))
		else:
			cues.controlServerConnected(
				wave=not quiet,
				message=_("Connected as controlled computer with {type}").format(type=cues.report_label(self.info.privacy))
				if report else None,
			)

	def _checkControllerPeers(self):
		if self.sendingKeys and not self.session.connectedFollowersCount:
			# The controlled computer left while we were controlling it: always return control to this computer.
			self.session._stopFollowerLeftTimer()
			self._resetControl()
			self.onStateChanged()
			compat.delayedMessage(
				_("The controlled computer disconnected. Controlling this computer."),
				speechPriority=Spri.NOW,
			)

	def _certificateFailed(self, transport):
		if transport is not self.transport:
			return
		info = self.info
		fingerprint = transport.lastFailFingerprint
		self.disconnect(silent=True, keepResult=True)
		if fingerprint and not self.secureDesktop and self.certificatePrompt(fingerprint):
			if not self.pending and not self.terminated:
				self._start(replace(info, fingerprint=fingerprint))
				return
		self._report(_("Unable to connect to the TH Toon Remote server."))

	def _connectionFailed(self, transport):
		if transport is not self.transport or transport.successfulConnects or self.secureDesktop:
			return
		kind = getattr(transport, "lastConnectErrorKind", "")
		attempts = getattr(transport, "connectAttempts", 1)
		if kind == "network" and (self.onResult is None or attempts < 3):
			# Let ConnectorThread keep retrying transient network/DNS/edge blips (indefinitely during startup auto-connect)
			return
		if kind == "tls":
			message = _("Unable to verify the server security certificate. Check Windows time, Windows Updates, or antivirus HTTPS scanning.")
		elif kind == "http_429":
			message = _("This connection key room is busy or full. Please try again in a moment or use another key.")
		elif kind == "http_403":
			message = _("Connection was blocked by the server or network firewall (HTTP 403).")
		else:
			message = _("Unable to connect to the TH Toon Remote server.")
		self.disconnect(silent=True, keepResult=True)
		if not self._report(message):
			compat.delayedMessage(message)

	def _connectionLost(self, transport):
		if transport is not self.transport:
			return
		wasJoined = self.joined
		wasControlling = self.sendingKeys
		# Always return control to the local computer when the connection drops.
		self._resetControl()
		self.session.clearPeers()
		self.joined = False
		if not self.secureDesktop:
			self.sdHandler.leaveSecureDesktop()
			self.onLost()
		self.onStateChanged()
		if wasJoined:
			cues.disconnected(wasControlling)

	def _closed(self, transport):
		if transport is self.transport:
			self.disconnect()

	def confirmDisconnect(self):
		if not self.pending:
			compat.delayedMessage(_("Not connected"))
			return
		if (
			self.isConnected() and not self.controller
			and getRemoteConfig()["confirmDisconnectAsFollower"] and not core._hasShutdownBeenTriggered
			and gui.messageBox(
				_("Are you sure you want to disconnect from the TH Toon Remote session?"),
				_("Confirm Disconnection"),
				wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
				parent=gui.mainFrame,
			) != wx.YES
		):
			return
		self.disconnect()

	def disconnect(self, *, silent=False, keepResult=False):
		if not keepResult:
			self.onResult = None
		if not self.pending:
			return
		session = self.session
		wasControlling = self.sendingKeys
		self._resetControl()
		self.session = None
		self.info = None
		self.joined = False
		self.manualMute = False
		self.localMachine.isMuted = False
		self.sdHandler.followerSession = None
		if not self.secureDesktop:
			self.onLost()
		session.close()
		self._callbacks.clear()
		self.onStateChanged()
		if not silent:
			cues.disconnected(wasControlling)

	def terminate(self):
		self.terminated = True
		compat.decide_handleRawKey.unregister(self.processKeyInput)
		self.disconnect(silent=True)
		self.sdHandler.terminate()
		self.localMachine.terminate()
		self.localScripts.clear()

	def toggleMute(self):
		if not self.isConnected():
			compat.delayedMessage(_("Not connected"))
			return
		if not self.controller:
			compat.delayedMessage(_("Not the controlling computer"))
			return
		self.manualMute = not self.manualMute
		self.onStateChanged()
		compat.delayedMessage(_("Muted remote") if self.manualMute else _("Unmuted remote"))

	def pushClipboard(self):
		if not self.isConnected():
			compat.delayedMessage(_("Not connected"))
			return
		if not self.session.connectedClientsCount:
			compat.delayedMessage(_("No one else is connected"))
			return
		try:
			text = api.getClipData()
			if isinstance(text, str) and len(text.encode("utf-8")) > 256 * 1024:
				compat.delayedMessage(_("Clipboard text is too large to send."))
				return
			self.transport.send(RemoteMessageType.SET_CLIPBOARD_TEXT, text=text)
			cues.clipboardPushed()
		except (TypeError, OSError):
			log.debug("Unable to push clipboard", exc_info=True)
			compat.delayedMessage(_("Unable to send clipboard"))

	def sendSAS(self):
		if not self.isConnected():
			compat.delayedMessage(_("Not connected"))
		elif not self.controller:
			compat.delayedMessage(_("Not the controlling computer"))
		elif not self.session.connectedFollowersCount:
			compat.delayedMessage(_("No controlled computers are connected"))
		else:
			self.transport.send(RemoteMessageType.SEND_SAS)

	def processKeyInput(self, vkCode=None, scanCode=None, extended=None, pressed=None):
		keyCode = (vkCode, extended)
		if not pressed and keyCode in self.handledLocally:
			self.handledLocally.discard(keyCode)
			return False
		if not pressed and keyCode in self.hostPendingModifiers:
			self.hostPendingModifiers.discard(keyCode)
			return True
		if not self.sendingKeys:
			return True
		gesture = KeyboardInputGesture(self.keyModifiers, vkCode, scanCode, extended)
		if gesture.isModifier:
			if pressed:
				self.keyModifiers.add(keyCode)
			else:
				self.keyModifiers.discard(keyCode)
		elif pressed:
			action = gesture.script
			if action in self.localScripts:
				self.handledLocally.add(keyCode)
				self._consumeRemoteModifiers()
				wx.CallAfter(action, gesture)
				return False
		if not self.isConnected() or not self.session.connectedFollowersCount:
			# Control is automatically returned on drop; drop any stray key if peer vanished mid-dispatch.
			return False
		if pressed:
			self.forwarded[keyCode] = scanCode
		elif keyCode in self.forwarded:
			self.forwarded.pop(keyCode, None)
		else:
			# Key was pressed locally before sendingKeys turned on (e.g. Escape/Enter closing ControlCenterDialog);
			# let local Windows receive its key-up instead of leaking an unpaired key-up to the remote computer.
			return True
		self._sendKey(keyCode, pressed, scanCode)
		return False

	def _sendKey(self, keyCode, pressed, scanCode=None):
		if (transport := self.transport) is not None:
			transport.send(
				RemoteMessageType.KEY, vk_code=keyCode[0], extended=keyCode[1],
				pressed=pressed, scan_code=scanCode,
			)

	def _consumeRemoteModifiers(self):
		if canModifiersPerformAction(KeyboardInputGesture._generalizeModifiers(self.keyModifiers)):
			self._sendKey((winUser.VK_NONE, False), True)
			self._sendKey((winUser.VK_NONE, False), False)

	def pauseControlForDialog(self) -> bool:
		"""Temporarily return keyboard input to this computer while a local modal dialog is open."""
		if not self.sendingKeys:
			return False
		self._resetControl()
		self.onStateChanged()
		return True

	def resumeControlAfterDialog(self) -> bool:
		"""Restore remote keyboard control after a local modal dialog closes, if peer is still present."""
		if (
			self.isConnected()
			and self.controller
			and self.session is not None
			and self.session.connectedFollowersCount > 0
			and not self.sendingKeys
		):
			self.sendingKeys = True
			if braille.handler.enabled:
				self.session.registerBrailleInput()
				self.localMachine.receivingBraille = True
			self.onStateChanged()
			return True
		return False

	def toggleRemoteKeyControl(self, gesture):
		if self.sendingKeys:
			# first, so this computer can always be taken back (also while the connection is down)
			self._switchToLocalControl()
		elif not self.isConnected():
			compat.delayedMessage(_("Not connected"))
		elif not self.controller:
			compat.delayedMessage(_("Not the controlling computer"))
		elif not self.session.connectedFollowersCount:
			compat.delayedMessage(_("No controlled computers are connected"))
		else:
			self.hostPendingModifiers = set(gesture.modifiers)
			self.sendingKeys = True
			if braille.handler.enabled:
				self.session.registerBrailleInput()
				self.localMachine.receivingBraille = True
			self.onStateChanged()
			compat.delayedMessage(_("Controlling remote computer"))

	def _resetControl(self):
		wasSending = self.sendingKeys
		self.sendingKeys = False
		if wasSending and self.isConnected():
			self._consumeRemoteModifiers()
			for key, scan in self.forwarded.copy().items():
				self._sendKey(key, False, scan)
		self.forwarded.clear()
		self.keyModifiers.clear()
		self.localMachine.receivingBraille = False
		if self.controller:
			self.session.unregisterBrailleInput()

	def _switchToLocalControl(self):
		self._resetControl()
		self.onStateChanged()
		compat.delayedMessage(_("Controlling local computer"))

	def registerLocalScript(self, script):
		self.localScripts.add(script)
