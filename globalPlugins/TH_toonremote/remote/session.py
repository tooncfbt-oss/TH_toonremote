# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""NVDA Remote session management and message routing.

Implements the session layer for NVDA Remote, handling message routing,
connection roles, and NVDA feature coordination between instances.

Core Operation:
-------------
1. Transport layer delivers typed messages (RemoteMessageType)
2. Session routes messages to registered handlers
3. Handlers execute on wx main thread via CallAfter
4. Results flow back through transport layer

Connection Roles:
--------------
Leader (Controlling)
	- Captures and forwards input
	- Receives remote output (speech/braille)
	- Manages connection state
	- Patches input handling

Follower (Controlled)
	- Executes received commands
	- Forwards output to leader(s)
	- Tracks connected leaders
	- Patches output handling

Key Components:
------------
:class:`RemoteSession`
	Base session managing shared functionality:
	- Message handler registration
	- Connection validation
	- Version compatibility
	- MOTD handling

:class:`LeaderSession`
	Controls remote instance:
	- Input capture/forwarding
	- Remote output reception
	- Connection management
	- Leader-specific patches

:class:`FollowerSession`
	Controlled by remote instance:
	- Command execution
	- Output forwarding
	- Multi-leader support
	- Follower-specific patches

Thread Safety:
------------
All message handlers execute on wx main thread via CallAfter
to ensure thread-safe NVDA operations.

See Also:
	transport.py: Network communication
	local_machine.py: NVDA interface
"""

from collections.abc import Collection
import hashlib
from collections import defaultdict
from typing import Any, Final

import braille
import brailleInput
import gui
import inputCore
import scriptHandler
import speech
import speech.commands
import tones
import ui
import wx
from logHandler import log
try:
	from nvwave import decide_playWaveFile
except ImportError:  # older NVDA (2024.1) has no wave hook, so wave cues are just not forwarded
	from extensionPoints import Decider

	decide_playWaveFile = Decider()
from speech.extensions import speechCanceled

from . import compat, configuration, connectionInfo, cues
from .compat import post_speechPaused, pre_speechQueued
from ..i18n import tr as _
from .localMachine import LocalMachine
from .protocol import RemoteMessageType
from .transport import RelayTransport

EXCLUDED_SPEECH_COMMANDS = (
	speech.commands.BaseCallbackCommand,
	# _CancellableSpeechCommands are not designed to be reported and are used internally by NVDA. (#230)
	speech.commands._CancellableSpeechCommand,
)


class RemoteSession:
	"""Base class for a session that runs on either the leader or follower machine.

	:note: Handles core session tasks:
	    - Version compatibility checks
	    - Message of the day handling
	    - Connection management
	    - Transport registration
	"""

	transport: RelayTransport
	"""The transport layer handling network communication"""

	localMachine: LocalMachine
	"""Interface to control the local NVDA instance"""

	mode: connectionInfo.ConnectionMode | None = None
	"""Session mode - either 'leader' or 'follower'"""

	callbacksAdded: bool = False
	"""Whether callbacks are currently registered"""

	leaders: Collection[str]
	"""Information about connected leaders."""

	followers: Collection[str]
	"""Information about connected followers."""

	def __init__(
		self,
		localMachine: LocalMachine,
		transport: RelayTransport,
	) -> None:
		"""Initialise the remote session.

		:param localMachine: Interface to control local NVDA instance
		:param transport: Network transport layer instance
		"""
		log.info("Initializing Remote Session")
		self.localMachine = localMachine
		self.callbacksAdded = False
		self.transport = transport
		self.transport.registerInbound(
			RemoteMessageType.VERSION_MISMATCH,
			self.handleVersionMismatch,
		)
		self.transport.registerInbound(RemoteMessageType.MOTD, self.handleMOTD)
		self.transport.registerInbound(
			RemoteMessageType.SET_CLIPBOARD_TEXT,
			self.localMachine.setClipboardText,
		)
		self.transport.registerInbound(
			RemoteMessageType.CLIENT_JOINED,
			self.handleClientConnected,
		)
		self.transport.registerInbound(
			RemoteMessageType.CLIENT_LEFT,
			self.handleClientDisconnected,
		)

	def handleVersionMismatch(self) -> None:
		"""Handle protocol version mismatch between client and server.

		:note: Called when transport detects incompatible protocol versions.
		    - Displays localized error message
		    - Closes transport connection
		    - Prevents further communication
		"""
		log.error("Protocol version mismatch detected with relay server")
		ui.message(
			_(
				# Translators: The fixed relay rejected the add-on protocol version.
				"The TH Toon Remote server is not compatible with this version of the add-on.",
			),
		)
		self.transport.close()

	def handleMOTD(self, motd: str, force_display: bool = False) -> None:
		"""Handle Message of the Day from relay server.

		:param motd: Message text to display
		:param force_display: If True, always show message even if seen before
		:note: Shows message if:
		    - Not shown before (tracked by hash)
		    - force_display is True
		    Used for service announcements, maintenance notices, etc.
		    Message hashes stored per-server in config.
		"""
		if force_display or self.shouldDisplayMotd(motd):
			gui.messageBox(
				parent=gui.mainFrame,
				# Translators: Title of a dialog showing a message sent by a Remote Access server.
				caption=_("Message from TH Toon Remote Server"),
				message=motd,
			)

	def shouldDisplayMotd(self, motd: str) -> bool:
		"""Check if MOTD should be displayed.

			:param motd: Message to check
			:return: True if message should be shown
			:note: Compares message hash against previously shown messages
			    stored in config file per server

			.. warning::
		Calling this method will cause the MoTD to be registered as shown if it has not been already.
		"""
		conf = configuration.getRemoteConfig()
		motdBytes = motd.encode("utf-8", errors="surrogatepass")
		hashed = hashlib.sha256(motdBytes).hexdigest()
		if conf["seenMOTD"] == hashed:
			return False
		conf["seenMOTD"] = hashed
		return True

	def handleClientConnected(self, client: dict[str, Any] | None) -> None:
		"""Handle new client connection.

		:param client: Dictionary containing client connection details
		:note: Logs connection info and plays connection sound
		"""
		log.info(f"Client connected: {client!r}")
		cues.clientConnected()

	def handleClientDisconnected(self, client: dict[str, Any] | None = None) -> None:
		"""Handle client disconnection.

		:param client: Optional client info dictionary
		:note: Plays disconnection sound when remote client disconnects
		"""
		cues.clientDisconnected()

	def close(self) -> None:
		self.transport.close()

	def clearPeers(self) -> None:
		self.leaders.clear()
		self.followers.clear()

	def registerFileHandlers(self, files) -> None:
		for kind, handler in (
			(RemoteMessageType.TOON_TRANSFER_BUSY, files.handleBusy),
			(RemoteMessageType.TOON_FILE_OFFER, files.handleOffer),
			(RemoteMessageType.TOON_FILE_REPLY, files.handleReply),
			(RemoteMessageType.TOON_FILE_READY, files.handleReady),
			(RemoteMessageType.CLIENT_LEFT, files.handlePeerLeft),
		):
			self.transport.registerInbound(kind, handler)

	@property
	def connectedLeadersCount(self) -> int:
		return len(self.leaders)

	@property
	def connectedFollowersCount(self) -> int:
		return len(self.followers)

	@property
	def connectedClientsCount(self) -> int:
		return self.connectedLeadersCount + self.connectedFollowersCount


class FollowerSession(RemoteSession):
	"""Session that runs on the controlled (follower) NVDA instance.

	:ivar leaders: Information about connected leader clients
	:ivar leaderDisplaySizes: Braille display sizes of connected leaders
	:note: Handles:
	    - Command execution from leaders
	    - Output forwarding to leaders
	    - Multi-leader connections
	    - Braille display coordination
	"""

	# Connection mode - always follower
	mode: Final[connectionInfo.ConnectionMode] = connectionInfo.ConnectionMode.FOLLOWER
	# Information about connected leader clients
	leaders: dict[int, dict[str, Any]]
	leaderDisplaySizes: list[int]  # Braille display sizes of connected leaders
	followers: set[str]

	def __init__(
		self,
		localMachine: LocalMachine,
		transport: RelayTransport,
	) -> None:
		super().__init__(localMachine, transport)
		self.transport.registerInbound(
			RemoteMessageType.KEY,
			self.handleKey,
		)
		self.leaders = defaultdict(dict)
		self.leaderDisplaySizes = []
		self.pressedKeys = defaultdict(dict)
		self.bridgedKeyRelease = None
		self.followers = set()
		self.transport.transportClosing.register(self.handleTransportClosing)
		self.transport.registerInbound(
			RemoteMessageType.CHANNEL_JOINED,
			self.handleChannelJoined,
		)
		self.transport.registerInbound(
			RemoteMessageType.SET_BRAILLE_INFO,
			self.handleBrailleInfo,
		)
		self.transport.registerInbound(
			RemoteMessageType.SET_DISPLAY_SIZE,
			self.setDisplaySize,
		)
		compat.brailleExtension("filter_displaySize").register(
			self.localMachine.handleFilterDisplaySize,
		)
		self.transport.registerInbound(
			RemoteMessageType.BRAILLE_INPUT,
			self.handleBrailleInput,
		)
		self.transport.registerInbound(
			RemoteMessageType.SEND_SAS,
			self.handleSAS,
		)

	def handleKey(self, vk_code, extended, pressed, scan_code=None, origin=None):
		if type(vk_code) is not int or not 0 <= vk_code <= 255 or type(pressed) is not bool:
			return
		extended = bool(extended)
		key = (vk_code, extended)
		if pressed:
			self.pressedKeys[origin][key] = scan_code
		elif origin in self.pressedKeys:
			self.pressedKeys[origin].pop(key, None)
		if self.bridgedKeyRelease is None:
			self.localMachine.sendKey(vk_code, extended, pressed, scan_code)

	def releasePeerKeys(self, origin):
		for (vk_code, extended), scan in self.pressedKeys.pop(origin, {}).items():
			if self.bridgedKeyRelease is not None:
				self.bridgedKeyRelease(vk_code, extended, scan, origin)
			else:
				self.localMachine.sendKey(vk_code, extended, False, scan)

	def handleSAS(self):
		if self.bridgedKeyRelease is None:
			self.localMachine.sendSAS()

	def handleBrailleInput(self, **kwargs):
		if self.bridgedKeyRelease is None:
			self.localMachine.brailleInput(**kwargs)

	def setBridgedKeyRelease(self, release):
		for origin in list(self.pressedKeys):
			self.releasePeerKeys(origin)
		self.bridgedKeyRelease = release
		if release is not None:
			self.unregisterCallbacks()
		elif self.leaders:
			self.registerCallbacks()

	def clearPeers(self):
		for origin in list(self.pressedKeys):
			self.releasePeerKeys(origin)
		self.unregisterCallbacks()
		super().clearPeers()
		self.setDisplaySize()

	def close(self):
		super().close()
		self.clearPeers()
		compat.brailleExtension("filter_displaySize").unregister(self.localMachine.handleFilterDisplaySize)

	def registerCallbacks(self) -> None:
		if self.callbacksAdded or self.bridgedKeyRelease is not None:
			return
		self.transport.registerOutbound(
			tones.decide_beep,
			RemoteMessageType.TONE,
		)
		self.transport.registerOutbound(
			speechCanceled,
			RemoteMessageType.CANCEL,
		)
		self.transport.registerOutbound(decide_playWaveFile, RemoteMessageType.WAVE)
		self.transport.registerOutbound(post_speechPaused, RemoteMessageType.PAUSE_SPEECH)
		compat.brailleExtension("pre_writeCells").register(self.display)
		pre_speechQueued.register(self.sendSpeech)
		self.callbacksAdded = True

	def localOnly(self, action) -> None:
		"""Run action (beeps/speech) without sending its sounds, speech or braille to the controlling computer,
		e.g. the microphone on/off cue (privacy, 2026-12-04)."""
		if not self.callbacksAdded:
			action()
			return
		self.unregisterCallbacks()
		try:
			action()
		finally:
			if self.leaders:
				self.registerCallbacks()

	def unregisterCallbacks(self) -> None:
		if not self.callbacksAdded:
			return
		self.transport.unregisterOutbound(RemoteMessageType.TONE)
		self.transport.unregisterOutbound(RemoteMessageType.CANCEL)
		self.transport.unregisterOutbound(RemoteMessageType.WAVE)
		self.transport.unregisterOutbound(RemoteMessageType.PAUSE_SPEECH)
		compat.brailleExtension("pre_writeCells").unregister(self.display)
		pre_speechQueued.unregister(self.sendSpeech)
		self.callbacksAdded = False

	def handleClientConnected(self, client: dict[str, Any] | None = None) -> None:
		if not isinstance(client, dict) or type(client.get('id')) is not int:
			return
		super().handleClientConnected(client)
		if client.get("connection_type") == connectionInfo.ConnectionMode.LEADER.value:
			self.leaders[client["id"]]["active"] = True
		elif client.get("connection_type") == connectionInfo.ConnectionMode.FOLLOWER.value:
			self.followers.add(client["id"])
		if self.leaders:
			self.registerCallbacks()

	def handleChannelJoined(
		self,
		channel: str,
		clients: list[dict[str, Any]] | None = None,
		origin: int | None = None,
	) -> None:
		if clients is None:
			clients = []
		for client in clients:
			self.handleClientConnected(client)

	def handleTransportClosing(self) -> None:
		"""Handle cleanup when transport connection is closing.

		Removes any registered callbacks
		to ensure clean shutdown of remote features.
		"""
		self.unregisterCallbacks()

	def handleTransportDisconnected(self) -> None:
		"""Handle disconnection from the transport layer.

		Called when the transport connection is lost. This method:
		1. Plays a connection sound cue
		2. Removes any NVDA patches
		"""
		log.info("Transport disconnected from follower session")
		cues.clientDisconnected()

	def handleClientDisconnected(self, client: dict[str, Any] | None = None) -> None:
		if not isinstance(client, dict) or type(client.get('id')) is not int:
			return
		super().handleClientDisconnected(client)
		if client.get("connection_type") == connectionInfo.ConnectionMode.LEADER.value:
			log.info("Leader client disconnected: %r", client)
			self.leaders.pop(client["id"], None)
			self.releasePeerKeys(client["id"])
			self.setDisplaySize()
		elif client.get("connection_type") == connectionInfo.ConnectionMode.FOLLOWER.value:
			self.followers.discard(client["id"])
		if not self.leaders:
			self.unregisterCallbacks()

	def setDisplaySize(self, sizes: list[int] | None = None) -> None:
		self.leaderDisplaySizes = (
			sizes if sizes else [info.get("braille_numCells", 0) for info in self.leaders.values()]
		)
		log.debug("Setting follower display size to: %r", self.leaderDisplaySizes)
		self.localMachine.setBrailleDisplaySize(self.leaderDisplaySizes)

	def handleBrailleInfo(
		self,
		name: str | None = None,
		numCells: int = 0,
		origin: int | None = None,
	) -> None:
		if not self.leaders.get(origin):
			return
		self.leaders[origin]["braille_name"] = name
		self.leaders[origin]["braille_numCells"] = numCells
		self.setDisplaySize()

	def _filterUnsupportedSpeechCommands(self, speechSequence: list[Any]) -> list[Any]:
		"""Remove unsupported speech commands from a sequence.

		Filters out commands that cannot be properly serialized or executed remotely,
		like callback commands and cancellable commands.

		Returns:
				Filtered sequence containing only supported speech commands
		"""
		return list([item for item in speechSequence if not isinstance(item, EXCLUDED_SPEECH_COMMANDS)])

	def sendSpeech(self, speechSequence: list[Any], priority: str | None) -> None:
		"""Forward speech output to connected leader instances.

		Filters the speech sequence for supported commands and sends it
		to leader instances for speaking.
		"""
		self.transport.send(
			RemoteMessageType.SPEAK,
			sequence=self._filterUnsupportedSpeechCommands(
				speechSequence,
			),
			priority=priority,
		)

	def pauseSpeech(self, switch: bool) -> None:
		"""Toggle speech pause state on leader instances."""
		self.transport.send(type=RemoteMessageType.PAUSE_SPEECH, switch=switch)

	def display(self, cells: list[int]) -> None:
		"""Forward braille display content to leader instances.

		Only sends braille data if there are connected leaders with braille displays.
		"""
		# Only send braille data when there are controlling machines with a braille display
		if self.hasBrailleLeaders():
			self.transport.send(type=RemoteMessageType.DISPLAY, cells=cells)

	def hasBrailleLeaders(self) -> bool:
		"""Check if any connected leaders have braille displays.

		Returns:
				True if at least one leader has a braille display with cells > 0
		"""
		return bool([i for i in self.leaderDisplaySizes if i > 0])


class LeaderSession(RemoteSession):
	"""Session that runs on the controlling (leader) NVDA instance.

	:ivar followers: Information about connected follower clients
	:note: Handles:
	    - Control command sending
	    - Remote output reception
	    - Sound notification playback
	    - Client connection management
	    - Braille display sync
	    - Input handling patches
	"""

	mode: Final[connectionInfo.ConnectionMode] = connectionInfo.ConnectionMode.LEADER
	followers: dict[int, dict[str, Any]]  # Information about connected follower
	leaders: set[str]

	def __init__(
		self,
		localMachine: LocalMachine,
		transport: RelayTransport,
	) -> None:
		super().__init__(localMachine, transport)
		self.followers = defaultdict(dict)
		self.leaders = set()
		self.followerLeftTimer = None
		self.transport.registerInbound(
			RemoteMessageType.SPEAK,
			self.localMachine.speak,
		)
		self.transport.registerInbound(
			RemoteMessageType.CANCEL,
			self.localMachine.cancelSpeech,
		)
		self.transport.registerInbound(
			RemoteMessageType.PAUSE_SPEECH,
			self.localMachine.pauseSpeech,
		)
		self.transport.registerInbound(
			RemoteMessageType.TONE,
			self.localMachine.beep,
		)
		self.transport.registerInbound(
			RemoteMessageType.WAVE,
			self.localMachine.playWave,
		)
		self.transport.registerInbound(
			RemoteMessageType.DISPLAY,
			self.localMachine.display,
		)
		self.transport.registerInbound(
			RemoteMessageType.NVDA_NOT_CONNECTED,
			self.handleNVDANotConnected,
		)
		self.transport.registerInbound(
			RemoteMessageType.CHANNEL_JOINED,
			self.handleChannelJoined,
		)
		self.transport.registerInbound(
			RemoteMessageType.SET_BRAILLE_INFO,
			self.sendBrailleInfo,
		)

	def clearPeers(self):
		self.unregisterBrailleInput()
		self.unregisterCallbacks()
		super().clearPeers()

	def close(self):
		super().close()
		self.clearPeers()

	def registerCallbacks(self) -> None:
		if self.callbacksAdded:
			return
		compat.brailleExtension("displayChanged").register(self.sendBrailleInfo)
		compat.brailleExtension("displaySizeChanged").register(self.sendBrailleInfo)
		self.callbacksAdded = True

	def unregisterCallbacks(self) -> None:
		if not self.callbacksAdded:
			return
		compat.brailleExtension("displayChanged").unregister(self.sendBrailleInfo)
		compat.brailleExtension("displaySizeChanged").unregister(self.sendBrailleInfo)
		self.callbacksAdded = False

	def _stopFollowerLeftTimer(self):
		timer, self.followerLeftTimer = self.followerLeftTimer, None
		if timer is not None:
			timer.Stop()

	def _announceFollowerLeft(self):
		self.followerLeftTimer = None
		if not self.followers and self.transport.connected:
			# Translators: spoken on the controlling computer when the controlled one leaves the session
			ui.message(_("The controlled computer disconnected"))

	def close(self) -> None:
		self._stopFollowerLeftTimer()
		super().close()

	def handleNVDANotConnected(self) -> None:
		log.warning("Attempted to connect to remote NVDA that is not available")
		speech.cancelSpeech()
		ui.message(
			# Translators: Message for when the remote NVDA is not connected
			_("Remote NVDA not connected"),
		)

	def handleChannelJoined(
		self,
		channel: str,
		clients: list[dict[str, Any]] | None = None,
		origin: int | None = None,
	) -> None:
		if clients is None:
			clients = []
		for client in clients:
			self.handleClientConnected(client)

	def handleClientConnected(self, client: dict[str, Any] | None = None):
		if not isinstance(client, dict) or type(client.get('id')) is not int:
			return
		super().handleClientConnected(client)
		if client.get("connection_type") == connectionInfo.ConnectionMode.FOLLOWER.value:
			self.followers[client["id"]]["active"] = True
			self._stopFollowerLeftTimer()
		elif client.get("connection_type") == connectionInfo.ConnectionMode.LEADER.value:
			self.leaders.add(client["id"])
		self.sendBrailleInfo()
		if self.followers:
			self.registerCallbacks()

	def handleClientDisconnected(self, client: dict[str, Any] | None = None):
		"""Handle client disconnection.
		Also calls parent class disconnection handler.
		"""
		if not isinstance(client, dict) or type(client.get("id")) is not int:
			return
		super().handleClientDisconnected(client)
		log.info(f"Client disconnected: {client!r}")
		if client.get("connection_type") == connectionInfo.ConnectionMode.FOLLOWER.value:
			if self.followers.pop(client["id"], None) is not None and not self.followers:
				# Said only if no controlled computer is back within 3 s: a quick reconnect (network blip, NVDA
				# restart) stays quiet apart from the sounds.
				self._stopFollowerLeftTimer()
				self.followerLeftTimer = wx.CallLater(3000, self._announceFollowerLeft)
		elif client.get("connection_type") == connectionInfo.ConnectionMode.LEADER.value:
			self.leaders.discard(client["id"])
		if self.callbacksAdded and not self.followers:
			self.unregisterCallbacks()

	def sendBrailleInfo(
		self,
		display: compat.BrailleDisplayDriver | None = None,
		displaySize: int | None = None,
	) -> None:
		if display is None:
			display = braille.handler.display
		if displaySize is None:
			displaySize = braille.handler.displaySize
		log.debug(
			"Sending braille info to follower - display: %s, size: %d",
			display.name if display else "None",
			displaySize if displaySize else 0,
		)
		self.transport.send(
			type=RemoteMessageType.SET_BRAILLE_INFO,
			name=display.name if display else "",
			numCells=displaySize,
		)

	def handleDecideExecuteGesture(
		self,
		gesture: compat.BrailleDisplayGesture | compat.BrailleInputGesture,
	) -> bool:
		"""Handle and forward braille gestures to remote client.

		:param gesture: Braille display or input gesture to process
		:return: False if gesture was processed and sent, True otherwise
		:note: Extracts gesture details and script info before sending
		"""
		if isinstance(gesture, (compat.BrailleDisplayGesture, compat.BrailleInputGesture)):
			dict = {
				key: gesture.__dict__[key]
				for key in gesture.__dict__
				if isinstance(gesture.__dict__[key], (int, str, bool))
			}
			if gesture.script:
				name = scriptHandler.getScriptName(gesture.script)
				if name.startswith("kb"):
					location = ["globalCommands", "GlobalCommands"]
				else:
					location = scriptHandler.getScriptLocation(gesture.script).rsplit(".", 1)
				dict["scriptPath"] = location + [name]
			else:
				scriptData = None
				maps = [inputCore.manager.userGestureMap, inputCore.manager.localeGestureMap]
				if braille.handler.display.gestureMap:
					maps.append(braille.handler.display.gestureMap)
				for map in maps:
					for identifier in gesture.identifiers:
						try:
							scriptData = next(map.getScriptsForGesture(identifier))
							break
						except StopIteration:
							continue
				if scriptData:
					dict["scriptPath"] = [scriptData[0].__module__, scriptData[0].__name__, scriptData[1]]
			if hasattr(gesture, "source") and "source" not in dict:
				dict["source"] = gesture.source
			if hasattr(gesture, "model") and "model" not in dict:
				dict["model"] = gesture.model
			if hasattr(gesture, "id") and "id" not in dict:
				dict["id"] = gesture.id
			elif hasattr(gesture, "identifiers") and "identifiers" not in dict:
				dict["identifiers"] = gesture.identifiers
			if hasattr(gesture, "dots") and "dots" not in dict:
				dict["dots"] = gesture.dots
			if hasattr(gesture, "space") and "space" not in dict:
				dict["space"] = gesture.space
			if hasattr(gesture, "routingIndex") and "routingIndex" not in dict:
				dict["routingIndex"] = gesture.routingIndex
			self.transport.send(type=RemoteMessageType.BRAILLE_INPUT, **dict)
			return False
		else:
			return True

	def registerBrailleInput(self) -> None:
		"""Register handler for braille input gestures.

		:note: Connects to inputCore's gesture execution decision point
		"""
		inputCore.decide_executeGesture.register(self.handleDecideExecuteGesture)

	def unregisterBrailleInput(self) -> None:
		"""Unregister handler for braille input gestures.

		:note: Disconnects from inputCore's gesture execution decision point
		"""
		inputCore.decide_executeGesture.unregister(self.handleDecideExecuteGesture)
