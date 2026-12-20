"""TH Toon Remote for NVDA."""

import addonHandler
import api
import config
import core
import globalCommands
import globalPluginHandler
import globalVars
import gui
from gui.settingsDialogs import NVDASettingsDialog
from logHandler import log
from scriptHandler import script
import tones
import ui
from utils.security import isRunningOnSecureDesktop
import wx

from queue import Queue
import time

from .remote.configuration import getRemoteConfig, register
try:
	register()
except Exception:
	pass

from .dialogs import CertificateDialog, ConnectDialog, ControlCenterDialog, ToonRemoteSettingsPanel, key_error, privacy_label, settingsChanged
from . import debuglog, devlog_upload, p2p as p2p_mod, updater
from .files import Files
from .i18n import tr as _
from .p2p import P2PPeer
from .remote import cues
from .remote.compat import delayedMessage
from .remote.client import RemoteClient
from .remote.connectionInfo import ConnectionMode, Privacy
from .remote.protocol import RemoteMessageType as Message
from .voice import Voice
from .media_audio import MEDIA_MAGIC, MediaAudioReceiver, MediaAudioSender, is_opus_available


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	scriptCategory = _("TH Toon Remote")

	def __init__(self):
		super().__init__()
		log.info("TH Toon Remote started")
		register()
		self.voice = None
		self.mediaSender = None
		self.mediaReceiver = None
		self.mediaAudioActive = False
		self.mediaAudioPending = False
		self._mediaPendingTimer = None
		self._savedManualMuteBeforeMedia = None
		self.files = None
		self.p2p = None
		self.p2pFileQueue = None
		self.p2pPeerOrigin = None
		self.p2pUnavailable = False
		self._p2pFallbackTimer = None
		self.connectionMode = "relay"
		self.peerPrivacy = {}
		self.micAutoDone = False  # "Turn on the microphone when connected" already applied in this connection
		self.announcedPrivacy = None
		# the microphone starts off; Alt+NVDA+M turns it on (or the "Turn on the microphone when connected" option)
		self.manualMicMute = True
		# Alt+NVDA+U: silence the other computer's microphone here (user 2026-12-01; was part of Mute remote, Home)
		self.voicePlaybackMuted = False
		self.reportedNoMicrophone = False
		self.menu = None
		self.connectDialog = None
		self.certificateDialog = None
		self.controlCenterDialog = None
		self.terminated = False
		self.started = False
		self.client = RemoteClient(self._refresh, self._joined, self._lost, self._certificate_prompt)
		send_keys = getattr(globalCommands.commands, "script_sendKeys", None)
		if send_keys is not None:
			self.client.registerLocalScript(send_keys)
		for name in (
			"script_connect", "script_disconnect", "script_muteRemote", "script_clipboard",
			"script_sendFile", "script_sendSAS", "script_muteMicrophone", "script_muteOtherMicrophone", "script_toggleControl",
			"script_controlCenter", "script_connectionStatus", "script_toggleSystemAudio",
		):
			self.client.registerLocalScript(getattr(self, name))
		self.menuAvailable = not (isRunningOnSecureDesktop() or globalVars.appArgs.secure)
		if self.menuAvailable:
			self._create_menu()
			NVDASettingsDialog.categoryClasses.append(ToonRemoteSettingsPanel)
			settingsChanged.register(self._refresh)
			core.postNvdaStartup.register(self._startup)
			self._refresh()

	def _startup(self):
		if self.started:
			return
		self.started = True
		updater.check_in_background()  # quietly: says something only when a newer version is on GitHub
		try:
			builtin_enabled = config.conf["remote"]["enabled"]
		except Exception:
			builtin_enabled = False
		if builtin_enabled:
			log.warning("NVDA built-in Remote Access and TH Toon Remote are both enabled")
			delayedMessage(_("NVDA Remote Access is also on; turn it off in NVDA settings to avoid conflicts."))
		cfg = getRemoteConfig()
		if cfg["autoconnect"]:
			if error := key_error(cfg["key"]):
				delayedMessage(error)
			else:
				self.client.connect(ConnectionMode(cfg["mode"]), cfg["key"], Privacy.NORMAL)

	def _create_menu(self):
		self.tray = gui.mainFrame.sysTrayIcon
		self.menu = wx.Menu()
		self.menuHandlers = []
		self._menuLayout = None
		self._menuOpen = False
		self._menuDirty = False
		self._menuDefs = {
			"connection": (wx.NewIdRef(), self._toggle_connection),
			"mute": (wx.NewIdRef(), self._toggle_mute),
			"clip": (wx.NewIdRef(), self.client.pushClipboard),
			"file": (wx.NewIdRef(), self._send_file),
			"sas": (wx.NewIdRef(), self.client.sendSAS),
			"mic": (wx.NewIdRef(), self._toggle_mic),
			"otherMic": (wx.NewIdRef(), self._toggle_other_mic),
			"mediaAudio": (wx.NewIdRef(), lambda: self._toggle_system_audio(from_menu=True)),
			"status": (wx.NewIdRef(), lambda: self._announce_connection_status(from_menu=True)),
			"copyLog": (wx.NewIdRef(), self._copy_debug_log),
			"sendLog": (wx.NewIdRef(), self._send_debug_log),
			"options": (wx.NewIdRef(), self._options),
		}
		for item_id, action in self._menuDefs.values():
			def run(event, cb=action):
				wx.CallAfter(cb)

			self.tray.Bind(wx.EVT_MENU, run, id=item_id)
			self.menuHandlers.append((item_id, run))
		self.tray.Bind(wx.EVT_MENU_OPEN, self._on_menu_open)
		self.tray.Bind(wx.EVT_MENU_CLOSE, self._on_menu_close)
		self.submenuItem = self.tray.toolsMenu.AppendSubMenu(self.menu, _("&TH Toon Remote"))

	def _on_menu_open(self, event):
		if event.GetMenu() is self.menu:
			self._menuOpen = True
		event.Skip()

	def _on_menu_close(self, event):
		if event.GetMenu() is self.menu:
			self._menuOpen = False
			if self._menuDirty:
				self._menuDirty = False
				wx.CallAfter(self._refresh)
		event.Skip()

	def _has_peer(self):
		session = self.client.session
		return bool(session is not None and session.connectedClientsCount > 0)

	def _has_follower(self):
		session = self.client.session
		return bool(session is not None and session.connectedFollowersCount > 0)

	def _desired_menu_entries(self):
		"""Return ordered (key, label) pairs for actions currently usable (unused items are hidden, not disabled)."""
		connected = self.client.isConnected()
		has_peer = connected and self._has_peer()
		entries = []
		if not self.client.pending:
			entries.append(("connection", _("Connect...")))
		if connected and self.client.controller:
			entries.append(("mute", _("Unmute remote") if self.client.manualMute else _("Mute remote")))
		if has_peer:
			entries.append(("clip", _("Send clipboard")))
		if self._files_allowed():
			entries.append(("file", _("Send file...")))
		if connected and self.client.controller and self._has_follower():
			entries.append(("sas", _("Send Control+Alt+Delete")))
		if self._mic_allowed():
			entries.append(("mic", _("Unmute my microphone") if self.manualMicMute else _("Mute my microphone")))
			entries.append((
				"otherMic",
				_("Unmute the other computer's microphone") if self.voicePlaybackMuted else _("Mute the other computer's microphone"),
			))
		if self._media_audio_allowed():
			entries.append((
				"mediaAudio",
				_("Stop listening to system audio (Stereo Mix)") if self.mediaAudioActive else _("Listen to system audio (Stereo Mix)"),
			))
		if self.client.pending:
			entries.append(("status", _("Connection status")))
			# Place Disconnect away from top of menu/Control Center to prevent accidental drops on the controller.
			entries.append(("connection", _("Disconnect")))
		entries.append(("copyLog", _("Copy debug log")))
		entries.append(("sendLog", _("Send debug log to developer...")))
		entries.append(("options", _("Options...")))
		return entries

	def _refresh(self):
		if self.menu is None:
			return
		self.client.localMachine.isMuted = self.client.manualMute
		if self.voice:
			self.voice.set_muted(self.manualMicMute)
			self.voice.set_playback_muted(self.voicePlaybackMuted)
		entries = self._desired_menu_entries()
		layout = tuple(entries)
		if layout == self._menuLayout:
			self._menuDirty = False
			return
		if self._menuOpen:
			self._menuDirty = True
			return
		self._menuDirty = False
		self._menuLayout = layout
		for existing in list(self.menu.GetMenuItems()):
			self.menu.Delete(existing.GetId())
		for key, label in entries:
			item_id, _action = self._menuDefs[key]
			self.menu.Append(item_id, label)

	# ------------------------------------------------------------ privacy
	# Each side tells the other its Privacy choice (TOON_PRIVACY). The microphone and file transfer work only
	# when both sides allow them; control and the clipboard always work. Each side also enforces its own
	# choice: it never starts its microphone or accepts a file that its own choice forbids.

	def _own_privacy(self):
		info = self.client.info
		return info.privacy if info is not None else Privacy.NORMAL

	def _mic_allowed(self):
		return (
			self.client.isConnected() and self._own_privacy().allowsMic
			and bool(self.peerPrivacy) and all(p.allowsMic for p in self.peerPrivacy.values())
		)

	def _files_allowed(self):
		return (
			self.client.isConnected() and self._own_privacy().allowsFiles
			and bool(self.peerPrivacy) and all(p.allowsFiles for p in self.peerPrivacy.values())
		)

	def _send_privacy(self, force=False, **kwargs):
		transport = self.client.transport
		session = self.client.session
		# Alone in the room, the relay would answer "nvda_not_connected" ("Remote NVDA not connected" is
		# spoken); whoever joins later gets our choice from the client_joined event instead.
		# force: a peer just told us its choice, so someone is surely there (the joiner's own count may still be 0)
		if transport is not None and session is not None and (force or session.connectedClientsCount > 0):
			transport.send(Message.TOON_PRIVACY, privacy=str(self._own_privacy()))

	def _on_privacy(self, privacy=None, origin=None):
		try:
			value = Privacy(privacy)
		except ValueError:
			return
		if type(origin) is not int:
			return
		new_peer = origin not in self.peerPrivacy
		self.peerPrivacy[origin] = value
		if self.p2pPeerOrigin is None:
			self.p2pPeerOrigin = origin
		if new_peer:
			self._report_peer(value)
		# Bug fix 2026-12-01 (key "antant", controlled side could not turn its microphone on): the computer that
		# joins second runs _joined before the room's client list is counted, so it never sent its choice and the
		# first computer never learned that the microphone is allowed. Answer every new peer with our own choice.
		if new_peer:
			self._send_privacy(force=True)
		self._apply_privacy()

	def _on_peer_left(self, user_id=None, client=None):
		peer = client.get("id") if isinstance(client, dict) else user_id
		# announcedPrivacy is kept: when the same kind of computer comes back (a reconnect), the connection type
		# is not said again; it is said only if what is allowed changes
		self.peerPrivacy.pop(peer, None)
		if not self.peerPrivacy:
			if self.voice is not None:
				self.voice.stop()
				self.voice = None
			self._stop_p2p()
		self._refresh()

	# ------------------------------------------------------------ connection report (user 2026-12-04)
	# "Target connected with Normal connection, match" on the controlling computer, "Controller connected with ...,
	# not match" on the controlled one. An TH Toon Remote peer tells its type (TOON_PRIVACY); a plain NVDA Remote /
	# Remote Access never does, so in an old-Remote room a peer that stays silent for 3 s is reported as old Remote.

	def _report_peer(self, privacy):
		if not getRemoteConfig()["reportConnectionTypes"]:
			return
		mine = self._own_privacy()
		label = cues.report_label(privacy)
		if self.client.controller:
			text = _("Target connected with {type}").format(type=label)
		else:
			text = _("Controller connected with {type}").format(type=label)
		result = _("match") if privacy == mine else _("not match")
		delayedMessage(f"{text}, {result}")

	def _on_client_joined(self, client=None, **kwargs):
		self._send_privacy()
		if self.client.controller:
			self._stop_p2p()
			self._schedule_p2p_fallback(1500)
		else:
			self._stop_p2p()
			self._maybe_start_p2p()
			if self.p2p is not None and getRemoteConfig()["enableP2P"] and self.client.isConnected():
				self.client.transport.send(Message.TOON_P2P_SIGNAL, kind="ready")
		self._refresh()

	def _apply_privacy(self):
		if not self.peerPrivacy or not self.client.isConnected():
			return
		mic, files = self._mic_allowed(), self._files_allowed()
		turnOn = False
		if mic and not self.micAutoDone:
			# once per connection, so a peer that reconnects does not turn the microphone on again
			self.micAutoDone = True
			if getRemoteConfig()["micOnConnect"] and self.manualMicMute:
				self.manualMicMute = False
				turnOn = True
		if mic and self.voice is None:
			self._start_voice(self.client.info)
		elif not mic and self.voice is not None:
			self.voice.stop()
			self.voice = None
		self._refresh()
		state = (mic, files)
		if state != self.announcedPrivacy:
			self.announcedPrivacy = state
			if not (mic and files):
				if mic:
					text = _("Connection: {privacy}").format(privacy=privacy_label(Privacy.MIC))
				elif files:
					text = _("Connection: {privacy}").format(privacy=privacy_label(Privacy.FILES))
				else:
					text = _("Connection: {privacy}").format(privacy=privacy_label(Privacy.CONTROL))
				delayedMessage(text)
		if turnOn:
			# after "Connection: ..." (a delayed message); the same cue as Alt+NVDA+M
			wx.CallLater(300, self._mic_cue)

	def _start_voice(self, info):
		voice = Voice(
			info.key, self.client.controller, log, lambda: wx.CallAfter(self._no_microphone, voice),
			muted=self.manualMicMute, room=info.room, relay_url=info.relayUrl,
			p2p_send=lambda pkt: self.p2p.send_voice(pkt) if self.p2p is not None else False,
		)
		self.voice = voice
		self._refresh()
		voice.start()

	def _send_p2p_control(self, text: str) -> bool:
		peer = self.p2p
		session = self.client.session
		if peer is None or session is None or session.connectedClientsCount != 1:
			return False
		return peer.send_control(text)

	def _maybe_start_p2p(self):
		if self.p2pUnavailable:
			return
		if self.p2p is not None:
			if self.p2p.is_dead:
				self._stop_p2p()
			else:
				return
		if not self.client.isConnected():
			return
		if not getRemoteConfig()["enableP2P"]:
			return
		session = self.client.session
		if session is None or session.connectedClientsCount <= 0:
			return
		transport = self.client.transport
		if transport is None:
			return
		self.p2pFileQueue = Queue()
		try:
			peer = P2PPeer(
				is_offerer=self.client.controller,
				send_signal=lambda payload: wx.CallAfter(
					lambda: transport.send(Message.TOON_P2P_SIGNAL, **payload) if self.client.isConnected() else None
				),
				on_mode_change=lambda mode: wx.CallAfter(self._on_p2p_mode_change, mode),
				on_voice_data=self._on_p2p_voice_data,
				on_file_message=lambda msg: (q := self.p2pFileQueue) and q.put(msg),
				on_control_message=lambda text: transport.feed_p2p_control(text, origin=self.p2pPeerOrigin),
				on_voice_ready_change=lambda ready: wx.CallAfter(self._on_p2p_voice_ready_change, ready),
				log=log,
			)
			self.p2p = peer
			peer.start()
			if hasattr(transport, "p2pControlSender"):
				transport.p2pControlSender = self._send_p2p_control
		except Exception as e:
			if p2p_mod._rtc_error is not None:
				self.p2pUnavailable = True
				debuglog.dlog("p2p", f"start_failed err={type(e).__name__}: {e} (disabled for session)")
			else:
				debuglog.dlog("p2p", f"start_failed err={type(e).__name__}: {e}")
			log.warning("TH Toon Remote could not start P2P", exc_info=True)
			devlog_upload.upload_async(f"p2p_start_failed:{type(e).__name__}")
			self._stop_p2p()

	def _cancel_p2p_fallback(self):
		timer, self._p2pFallbackTimer = self._p2pFallbackTimer, None
		if timer is not None:
			try:
				timer.Stop()
			except Exception:
				pass

	def _schedule_p2p_fallback(self, delay_ms=1500):
		self._cancel_p2p_fallback()
		if self.terminated or self.p2pUnavailable or not self.client.controller:
			return
		if not getRemoteConfig()["enableP2P"] or not self.client.isConnected():
			return
		self._p2pFallbackTimer = wx.CallLater(delay_ms, self._p2p_fallback_start)

	def _p2p_fallback_start(self):
		self._p2pFallbackTimer = None
		if self.terminated or self.p2pUnavailable or not self.client.controller:
			return
		if self.p2p is None or self.p2p.is_dead:
			self._maybe_start_p2p()

	def _stop_p2p(self):
		self._cancel_p2p_fallback()
		was_media = self.mediaAudioActive or self.mediaAudioPending or self.mediaSender is not None or self.mediaReceiver is not None
		if was_media:
			self._stop_system_audio(announce=False)
			if self.client.controller and self.client.isConnected():
				delayedMessage(_("System audio listening stopped because P2P connection was lost"))
		peer, self.p2p = self.p2p, None
		self.p2pFileQueue = None
		self.p2pPeerOrigin = None
		self.connectionMode = "relay"
		if self.client.transport is not None and hasattr(self.client.transport, "p2pControlSender"):
			self.client.transport.p2pControlSender = None
		if peer is not None:
			peer.close()
		self._refresh()

	def _on_p2p_signal(self, origin=None, **payload):
		if self.p2pUnavailable:
			return
		peer_origin = origin if isinstance(origin, int) else self.p2pPeerOrigin
		if peer_origin is not None:
			self.p2pPeerOrigin = peer_origin
		if payload.get("kind") == "ready":
			self._cancel_p2p_fallback()
			if self.client.controller and getRemoteConfig()["enableP2P"] and self.client.isConnected():
				if self.p2p is not None and not self.p2p.is_dead and self.p2p.is_file_ready:
					return
				self._stop_p2p()
				if peer_origin is not None:
					self.p2pPeerOrigin = peer_origin
				self._maybe_start_p2p()
			return
		if payload.get("kind") == "sdp" and payload.get("sdp_type") == "offer" and not self.client.controller:
			if self.p2p is not None:
				self._stop_p2p()
				if peer_origin is not None:
					self.p2pPeerOrigin = peer_origin
		if self.p2p is None and getRemoteConfig()["enableP2P"] and self.client.isConnected():
			self._maybe_start_p2p()
		if self.p2p is not None:
			self.p2p.handle_signal(payload)

	def _on_p2p_voice_ready_change(self, ready):
		if not ready and (self.mediaAudioActive or self.mediaAudioPending or self.mediaSender is not None or self.mediaReceiver is not None):
			was_active = self.mediaAudioActive or self.mediaAudioPending
			self._stop_system_audio(announce=False)
			if was_active and self.client.controller and self.client.isConnected():
				delayedMessage(_("System audio listening stopped because P2P connection was lost"))
		self._refresh()

	def _on_p2p_mode_change(self, mode):
		prev = self.connectionMode
		self.connectionMode = mode
		if mode != "p2p" and (self.mediaAudioActive or self.mediaAudioPending or self.mediaSender is not None or self.mediaReceiver is not None):
			was_active = self.mediaAudioActive or self.mediaAudioPending
			self._stop_system_audio(announce=False)
			if was_active and self.client.controller:
				delayedMessage(_("System audio listening stopped because P2P connection was lost"))
		self._refresh()
		if not getRemoteConfig()["reportConnectionMode"] or not self.client.isConnected():
			return
		if mode == "p2p" and prev != "p2p" and self._has_peer():
			delayedMessage(_("Direct connection (P2P) active"))
		elif mode == "relay" and prev == "p2p":
			delayedMessage(_("Switched back to server relay"))

	def _connection_status_text(self):
		if not self.client.pending:
			return _("Not connected")
		if not self.client.isConnected():
			return _("Connecting to server relay...")
		if not self._has_peer():
			return _("Connected to server relay (waiting for the other computer)")
		if self.connectionMode == "p2p" and self.p2p is not None and not self.p2p.is_dead:
			return _("Connected directly (P2P)")
		if self.p2p is not None and not self.p2p.is_dead:
			return _("Connected via server relay (trying direct P2P...)")
		if self.p2pUnavailable:
			return _("Connected via server relay (P2P unavailable)")
		return _("Connected via server relay")

	def _announce_connection_status(self, from_menu=False):
		msg = self._connection_status_text()
		delayedMessage(msg)

	@script(description=_("Announce the current remote connection mode (P2P or server relay)"))
	def script_connectionStatus(self, gesture):
		self._announce_connection_status(from_menu=False)

	def _copy_debug_log(self):
		text = debuglog.read_tail(200)
		if not text:
			delayedMessage(_("No debug log has been created yet."))
			return
		api.copyToClip(text)
		delayedMessage(_("Debug log copied to clipboard."))

	def _send_debug_log(self):
		text, snap_size = debuglog.read_tail_with_size(300)
		if not text or not devlog_upload.compute_fingerprint(text):
			delayedMessage(_("No debug log has been created yet."))
			return
		if devlog_upload.is_duplicate_manual(text):
			delayedMessage(_("This diagnostic log has already been sent to the developer (no new events yet)."))
			return

		def _done(ok):
			wx.CallAfter(
				delayedMessage,
				_("Diagnostic log sent to developer. Thank you!")
				if ok
				else _("Failed to send diagnostic log. Please check your internet connection."),
			)

		queued = devlog_upload.upload_async(
			"manual",
			manual=True,
			log_text=text,
			uploaded_bytes=snap_size,
			on_done=_done,
		)
		if queued:
			delayedMessage(_("Sending diagnostic log to developer..."))
		else:
			delayedMessage(_("A diagnostic log upload is already in progress."))

	def _audio_active(self):
		"""True while voice is actually flowing or system audio is running (read from the file worker thread)."""
		voice = self.voice
		voice_flowing = voice is not None and voice.is_audio_flowing()
		return (
			voice_flowing
			or self.mediaAudioActive
			or self.mediaSender is not None
			or self.mediaReceiver is not None
		)

	def _joined(self, info):
		self.peerPrivacy = {}
		self.announcedPrivacy = None
		self.micAutoDone = False
		self.connectionMode = "relay"
		debuglog.dlog("plugin", f"joined mode={info.mode} privacy={info.privacy} room={info.room[:12]} relay={info.relayUrl}")
		transport = self.client.transport
		self.files = Files(
			transport, self._local_for_file, lambda: self.client.session.connectedClientsCount,
			self._files_allowed, info.key, self._block_remote_input,
			relay_url=info.relayUrl, room=info.room,
			get_p2p=lambda: self.p2p, get_p2p_queue=lambda: self.p2pFileQueue,
			audio_active=self._audio_active,
		)
		self.client.session.registerFileHandlers(self.files)
		transport.registerInbound(Message.TOON_PRIVACY, self._on_privacy)
		transport.registerInbound(Message.TOON_P2P_SIGNAL, self._on_p2p_signal)
		transport.registerInbound(Message.TOON_MEDIA_AUDIO, self._on_media_audio_msg)
		transport.registerInbound(Message.CLIENT_JOINED, self._on_client_joined)
		transport.registerInbound(Message.CLIENT_LEFT, self._on_peer_left)
		self._send_privacy()
		if self.client.controller:
			if self.client.session.connectedClientsCount > 0:
				self._schedule_p2p_fallback(1500)
		else:
			self._maybe_start_p2p()
			if self.p2p is not None and getRemoteConfig()["enableP2P"] and self.client.session.connectedClientsCount > 0:
				transport.send(Message.TOON_P2P_SIGNAL, kind="ready")
		self._refresh()

	def _lost(self):
		self._stop_system_audio(announce=False)
		self._stop_p2p()
		if self.voice:
			self.voice.stop()
			self.voice = None
		if self.files:
			self.files.close()
			self.files = None
		self.peerPrivacy = {}
		self.announcedPrivacy = None
		self.manualMicMute = True
		self.voicePlaybackMuted = False

	def _no_microphone(self, voice):
		if self.voice is voice and not self.reportedNoMicrophone:
			self.reportedNoMicrophone = True
			delayedMessage(_("No microphone found"))

	def _toggle_connection(self):
		if self.client.pending:
			self.client.confirmDisconnect()
		else:
			self._connect()

	def _connect(self):
		if self.terminated:
			return
		if self.client.pending:
			delayedMessage(_("Already connected") if self.client.isConnected() else _("Connection is already in progress"))
			return
		if not self.menuAvailable or self.connectDialog is not None or self.certificateDialog is not None:
			return
		with ConnectDialog(gui.mainFrame, self._attempt) as dialog:
			self.connectDialog = dialog
			gui.mainFrame.prePopup()
			try:
				answer = dialog.ShowModal()
			finally:
				self.connectDialog = None
				self._stop_attempt_timer()
				gui.mainFrame.postPopup()
		if answer != wx.ID_OK and self.client.pending and not self.client.joined:
			# cancelled while the key was being checked
			self.client.disconnect(silent=True)

	def _attempt(self, mode, key, privacy, done):
		"""Connect from the Connect dialog; done(None) when joined, done(message) when not (key in use, no server)."""
		self._stop_attempt_timer()

		def result(error):
			self._stop_attempt_timer()
			if error is None:
				# one more successful connection in this mode (decides which mode is selected next time)
				cfg = getRemoteConfig()
				name = "usedMaster" if mode == ConnectionMode.LEADER else "usedSlave"
				cfg[name] = cfg[name] + 1
			done(error)

		def timeout():
			self.attemptTimer = None
			self.client.disconnect(silent=True)
			done(_("Unable to connect to the TH Toon Remote server."))

		self.attemptTimer = wx.CallLater(20000, timeout)
		self.client.connect(mode, key, privacy, onResult=result)

	def _stop_attempt_timer(self):
		timer = getattr(self, "attemptTimer", None)
		self.attemptTimer = None
		if timer is not None:
			timer.Stop()

	def _certificate_prompt(self, fingerprint):
		with CertificateDialog(gui.mainFrame, fingerprint) as dialog:
			self.certificateDialog = dialog
			gui.mainFrame.prePopup()
			try:
				answer = dialog.ShowModal()
			finally:
				self.certificateDialog = None
				gui.mainFrame.postPopup()
		if answer == wx.ID_YES:
			getRemoteConfig()["trustedFingerprint"] = fingerprint
		return answer in (wx.ID_YES, wx.ID_NO)

	def _options(self):
		gui.mainFrame.popupSettingsDialog(NVDASettingsDialog, ToonRemoteSettingsPanel)

	def _toggle_mic(self):
		if not self.client.isConnected():
			delayedMessage(_("Not connected"))
			return
		if not self._mic_allowed():
			delayedMessage(_("The microphone is off for this connection."))
			return
		if self._by_controller():
			return
		self.manualMicMute = not self.manualMicMute
		self._refresh()
		self._mic_cue()

	def _desired_control_entries(self, was_controlling: bool = False):
		entries = []
		if self.client.isConnected() and self.client.controller and self._has_follower():
			entries.append((
				"toggleControl",
				_("Switch to controlling local computer") if was_controlling else _("Switch to controlling remote computer"),
			))
		entries.extend(self._desired_menu_entries())
		return entries

	def _open_control_center(self):
		if self.terminated or not self.menuAvailable:
			return
		if self._by_controller():
			return
		if any(d is not None for d in (self.controlCenterDialog, self.connectDialog, self.certificateDialog)):
			return
		was_pending = self.client.pending
		was_controlling = self.client.pauseControlForDialog()
		entries = self._desired_control_entries(was_controlling=was_controlling)
		selected = None
		with ControlCenterDialog(gui.mainFrame, entries) as dialog:
			self.controlCenterDialog = dialog
			gui.mainFrame.prePopup()
			try:
				answer = dialog.ShowModal()
				if answer == wx.ID_OK:
					selected = dialog.selected_key
			finally:
				self.controlCenterDialog = None
				gui.mainFrame.postPopup()
		if selected is None:
			if was_controlling:
				self.client.resumeControlAfterDialog()
			return
		if selected == "toggleControl":
			if was_controlling:
				delayedMessage(_("Controlling local computer"))
			elif self.client.resumeControlAfterDialog():
				delayedMessage(_("Controlling remote computer"))
			else:
				delayedMessage(_("Not connected") if not self.client.isConnected() else _("No controlled computers are connected"))
			return
		if selected == "connection" and was_pending and not self.client.pending:
			delayedMessage(_("Not connected"))
			return
		_item_id, action = self._menuDefs[selected]
		if selected in ("connection", "file", "options"):
			wx.CallAfter(action)
			return
		action()
		if was_controlling:
			self.client.resumeControlAfterDialog()

	def _mic_cue(self):
		session = self.client.session
		# Privacy (user 2026-12-04): on the controlled computer the microphone on/off cue stays here unless
		# "Allow the controlling computer to hear my microphone turning on and off" is ticked.
		wrap = (
			session.localOnly
			if (
				session is not None and not self.client.controller
				and not getRemoteConfig()["micSoundsToController"] and hasattr(session, "localOnly")
			)
			else None
		)
		if self.manualMicMute:
			hz, msg = 400, _("My microphone off")
		else:
			hz, msg = 1000, _("My microphone on")
		if wrap is not None:
			wrap(lambda: tones.beep(hz, 80))
		else:
			tones.beep(hz, 80)
		delayedMessage(msg, wrap=wrap)

	def _toggle_other_mic(self):
		if not self.client.isConnected():
			delayedMessage(_("Not connected"))
			return
		if not self._mic_allowed():
			delayedMessage(_("The microphone is off for this connection."))
			return
		if self._by_controller():
			return
		self.voicePlaybackMuted = not self.voicePlaybackMuted
		self._refresh()
		if self.voicePlaybackMuted:
			delayedMessage(_("The other computer's microphone muted"))
		else:
			delayedMessage(_("The other computer's microphone unmuted"))

	def _by_controller(self):
		"""On the controlled computer, True (and says so) when the action was just started by the controller's
		keys: the microphone, "Mute remote" and accepting files belong to the person at this computer."""
		if self.client.isConnected() and not self.client.controller and self.client.localMachine.inputFromRemote():
			log.info("TH Toon Remote refused an action started by the controlling computer")
			delayedMessage(_("Only the person at this computer can do this."))
			return True
		return False

	def _toggle_mute(self):
		if self._by_controller():
			return
		self._savedManualMuteBeforeMedia = None
		self.client.toggleMute()

	def _block_remote_input(self, on):
		self.client.localMachine.blockRemoteInput = on

	def _local_for_file(self):
		if self.client.sendingKeys:
			self.client._switchToLocalControl()

	def _send_file(self):
		if self.files is None or not self.client.isConnected():
			delayedMessage(_("Not connected"))
			return
		if not self._files_allowed():
			delayedMessage(_("File transfer is off for this connection."))
			return
		# the controller may not send this computer's files to itself (e.g. through this computer's NVDA menu)
		if self._by_controller():
			return
		self.files.choose()

	@script(description=_("Connect to TH Toon Remote"), gestures=["kb:alt+NVDA+pageUp", "kb:alt+NVDA+r"])
	def script_connect(self, gesture):
		wx.CallAfter(self._connect)

	@script(description=_("Disconnect from TH Toon Remote"), gesture="kb:alt+NVDA+pageDown")
	def script_disconnect(self, gesture):
		wx.CallAfter(self._disconnect_key)

	def _disconnect_key(self):
		# Close an open Control Center or Connect dialog cleanly; defer confirmDisconnect so postPopup() finishes first.
		cc = self.controlCenterDialog
		if cc is not None and cc.IsModal():
			cc.EndModal(wx.ID_CANCEL)
			wx.CallAfter(self.client.confirmDisconnect)
			return
		dialog = self.connectDialog
		if dialog is not None and dialog.IsModal():
			dialog.checking = False
			dialog.EndModal(wx.ID_CANCEL)
			return
		self.client.confirmDisconnect()

	@script(description=_("Mute or unmute remote audio"), gesture="kb:alt+NVDA+home")
	def script_muteRemote(self, gesture):
		self._toggle_mute()

	@script(description=_("Send clipboard"), gesture="kb:alt+NVDA+end")
	def script_clipboard(self, gesture):
		self.client.pushClipboard()

	@script(description=_("Send a file"), gesture="kb:alt+NVDA+f")
	def script_sendFile(self, gesture):
		wx.CallAfter(self._send_file)

	@script(description=_("Send Control+Alt+Delete"), gesture="kb:alt+NVDA+delete")
	def script_sendSAS(self, gesture):
		self.client.sendSAS()

	@script(description=_("Mute or unmute my microphone"), gesture="kb:alt+NVDA+m")
	def script_muteMicrophone(self, gesture):
		self._toggle_mic()

	@script(description=_("Mute or unmute the other computer's microphone"), gesture="kb:alt+NVDA+u")
	def script_muteOtherMicrophone(self, gesture):
		self._toggle_other_mic()

	@script(description=_("Switch between controlling the local and remote computers"), gesture="kb:windows+f11")
	def script_toggleControl(self, gesture):
		self.client.toggleRemoteKeyControl(gesture)

	@script(description=_("Open TH Toon Remote Control Center"), gesture="kb:windows+shift+f11")
	def script_controlCenter(self, gesture):
		wx.CallAfter(self._open_control_center)

	def _on_p2p_voice_data(self, data):
		if data[:4] == MEDIA_MAGIC:
			r = self.mediaReceiver
			if r is not None:
				r.feed_packet(data)
			return
		v = self.voice
		if v is not None:
			v.feed_p2p_packet(data)

	def _media_audio_allowed(self):
		return (
			self.client.isConnected()
			and self.client.controller
			and self._mic_allowed()
			and self.connectionMode == "p2p"
			and self.p2p is not None
			and self.p2p.is_voice_ready
		)

	def _media_audio_unavailable_reason(self):
		if not self.client.isConnected():
			return _("Not connected")
		if not self.client.controller:
			return _("System audio listening is only available on the controlling computer")
		if not self._mic_allowed():
			return _("System audio listening requires microphone permission on both computers")
		if self.connectionMode != "p2p":
			if self.p2p is not None and not self.p2p.is_dead:
				return _("Direct P2P connection is still being established. Please try again in a moment.")
			return _("System audio listening requires a direct P2P connection; currently connected via server relay")
		if self.p2p is None or not self.p2p.is_voice_ready:
			return _("Direct P2P audio channel is not ready yet. Please try again in a moment.")
		return _("System audio listening is only available when connected via P2P as controller")

	def _cancel_media_pending_timer(self):
		timer, self._mediaPendingTimer = self._mediaPendingTimer, None
		if timer is not None:
			try:
				timer.Stop()
			except Exception:
				pass

	def _on_media_pending_timeout(self):
		self._mediaPendingTimer = None
		if not self.mediaAudioPending:
			return
		self.mediaAudioPending = False
		self._refresh()
		delayedMessage(_("Failed to start system audio: {error}").format(error="timeout"))

	def _toggle_system_audio(self, from_menu=False):
		if not self._media_audio_allowed():
			delayedMessage(self._media_audio_unavailable_reason())
			return
		transport = getattr(self.client, "transport", None)
		if transport is None:
			return
		if self.mediaAudioPending:
			return
		if self.mediaAudioActive:
			transport.send(Message.TOON_MEDIA_AUDIO, action="stop")
			self._stop_system_audio(announce=True, from_menu=from_menu)
		else:
			self.mediaAudioPending = True
			self._cancel_media_pending_timer()
			self._mediaPendingTimer = wx.CallLater(8000, self._on_media_pending_timeout)
			self._refresh()
			transport.send(Message.TOON_MEDIA_AUDIO, action="start", opus=is_opus_available())

	def _stop_system_audio(self, announce=False, from_menu=False):
		self._cancel_media_pending_timer()
		if self.mediaSender is not None:
			self.mediaSender.stop()
			self.mediaSender = None
		if self.mediaReceiver is not None:
			self.mediaReceiver.stop()
			self.mediaReceiver = None
		was_active = self.mediaAudioActive
		self.mediaAudioActive = False
		self.mediaAudioPending = False
		if self._savedManualMuteBeforeMedia is not None:
			self.client.manualMute = self._savedManualMuteBeforeMedia
			self._savedManualMuteBeforeMedia = None
		if announce and was_active:
			delayedMessage(_("System audio listening stopped"))
		self._refresh()

	def _on_media_receiver_error(self, receiver, err_msg):
		if receiver is not self.mediaReceiver:
			return
		transport = getattr(self.client, "transport", None)
		if transport is not None and self.client.isConnected():
			transport.send(Message.TOON_MEDIA_AUDIO, action="stop")
		self._stop_system_audio(announce=False)
		devlog_upload.upload_async(f"media_receiver_error:{err_msg or 'unknown'}")
		delayedMessage(_("Failed to start system audio: {error}").format(error=err_msg or "unknown"))

	def _on_media_audio_msg(self, action=None, mode=None, error=None, opus=True, **kwargs):
		transport = getattr(self.client, "transport", None)
		if action == "start":
			if self.client.controller or not self._mic_allowed() or self.connectionMode != "p2p" or self.p2p is None or not self.p2p.is_voice_ready:
				if transport is not None:
					transport.send(Message.TOON_MEDIA_AUDIO, action="error", error="P2P not active")
				return
			if self.mediaSender is not None:
				self.mediaSender.stop()
				self.mediaSender = None
			sender = None

			def _on_started(capture_mode):
				if sender is not self.mediaSender:
					return
				tr = getattr(self.client, "transport", None)
				if tr is not None and self.client.isConnected():
					tr.send(Message.TOON_MEDIA_AUDIO, action="started", mode=capture_mode)

			def _on_error(err_msg):
				if sender is not self.mediaSender:
					return
				self.mediaSender = None
				tr = getattr(self.client, "transport", None)
				if tr is not None and self.client.isConnected():
					tr.send(Message.TOON_MEDIA_AUDIO, action="error", error=err_msg)
				devlog_upload.upload_async(f"media_sender_error:{err_msg or 'unknown'}")

			sender = MediaAudioSender(
				self.client.info.key,
				p2p_send=lambda pkt: (p := self.p2p) is not None and p.send_voice(pkt),
				log=log,
				allow_opus=bool(opus),
				on_started=lambda m: wx.CallAfter(_on_started, m),
				on_error=lambda e: wx.CallAfter(_on_error, e),
			)
			self.mediaSender = sender
			sender.start()
		elif action == "stop":
			if self.mediaSender is not None:
				self.mediaSender.stop()
				self.mediaSender = None
			if transport is not None:
				transport.send(Message.TOON_MEDIA_AUDIO, action="stopped")
		elif action == "started":
			self._cancel_media_pending_timer()
			self.mediaAudioPending = False
			if not self.client.controller or self.connectionMode != "p2p":
				if transport is not None and self.client.isConnected():
					transport.send(Message.TOON_MEDIA_AUDIO, action="stop")
				return
			if self.mediaReceiver is not None:
				self.mediaReceiver.stop()
			receiver = None
			receiver = MediaAudioReceiver(
				self.client.info.key,
				log=log,
				on_error=lambda err: wx.CallAfter(self._on_media_receiver_error, receiver, err),
			)
			receiver.start()
			self.mediaReceiver = receiver
			self.mediaAudioActive = True
			if mode == "device":
				if self._savedManualMuteBeforeMedia is None:
					self._savedManualMuteBeforeMedia = self.client.manualMute
				self.client.manualMute = True
				delayedMessage(_("Remote computer is using Windows 10 device loopback; remote NVDA speech has been muted temporarily"))
			else:
				if self._savedManualMuteBeforeMedia is not None:
					self.client.manualMute = self._savedManualMuteBeforeMedia
					self._savedManualMuteBeforeMedia = None
				delayedMessage(_("System audio listening started"))
			self._refresh()
		elif action == "stopped":
			self._stop_system_audio(announce=True)
		elif action == "error":
			self._stop_system_audio(announce=False)
			delayedMessage(_("Failed to start system audio: {error}").format(error=error or "unknown"))

	@script(description=_("Toggle listening to remote system audio (Stereo Mix)"))
	def script_toggleSystemAudio(self, gesture):
		self._toggle_system_audio()

	def terminate(self):
		self.terminated = True
		self._stop_system_audio(announce=False)
		self._cancel_p2p_fallback()
		for dialog in (self.controlCenterDialog, self.connectDialog, self.certificateDialog):
			if dialog is not None and dialog.IsModal():
				dialog.EndModal(wx.ID_CANCEL)
		if self.menuAvailable:
			core.postNvdaStartup.unregister(self._startup)
			NVDASettingsDialog.categoryClasses.remove(ToonRemoteSettingsPanel)
			settingsChanged.unregister(self._refresh)
		self.client.terminate()
		if self.menu is not None:
			self.tray.Unbind(wx.EVT_MENU_OPEN, handler=self._on_menu_open)
			self.tray.Unbind(wx.EVT_MENU_CLOSE, handler=self._on_menu_close)
			for item_id, handler in self.menuHandlers:
				self.tray.Unbind(wx.EVT_MENU, handler=handler, id=item_id)
			self.tray.toolsMenu.DestroyItem(self.submenuItem)
			self.menu = None
		super().terminate()
