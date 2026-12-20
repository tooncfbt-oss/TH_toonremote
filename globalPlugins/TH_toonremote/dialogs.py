import unicodedata

from extensionPoints import Action
import gui
from gui import guiHelper
from gui.settingsDialogs import SettingsPanel
import wx

from . import debuglog
from .i18n import tr as _
from .remote.compat import delayedMessage
from .remote.configuration import getRemoteConfig
from .remote.connectionInfo import ConnectionMode, Privacy
import ui
try:
	from speech.priorities import Spri
except ImportError:
	Spri = None

settingsChanged = Action()


def key_error(key):
	if not key:
		return _("Enter a connection key.")
	if any(unicodedata.category(char) in {"Cc", "Cs"} for char in key):
		return _("The key must not contain control characters.")
	if len(key.encode("utf-8")) > 128:
		return _("The key must be 128 UTF-8 bytes or fewer.")
	return None


def _validate_key(edit):
	error = key_error(edit.GetValue())
	if error:
		# an empty key: title "Error!" (as the user asked); other key problems keep "Invalid key"
		title = _("Error!") if not edit.GetValue() else _("Invalid key")
		gui.messageBox(error, title, wx.OK | wx.ICON_ERROR, parent=wx.GetTopLevelParent(edit))
		if edit.IsShownOnScreen():
			edit.SetFocus()
		return False
	return True


def privacy_label(privacy):
	"""Short wording, spoken after connecting ("Connection: ...")."""
	return {
		Privacy.CONTROL: _("Normal connection"),
		Privacy.NORMAL: _("Microphone and file transfer"),
		Privacy.MIC: _("Microphone only"),
		Privacy.FILES: _("File transfer only"),
	}[Privacy(privacy)]


# The Privacy list, in this order.
PRIVACY_CHOICES = (Privacy.CONTROL, Privacy.NORMAL, Privacy.MIC, Privacy.FILES)
# automatic connection supports all modes
AUTO_PRIVACY_CHOICES = PRIVACY_CHOICES


def privacy_choice_label(privacy):
	"""The longer wording used in the Privacy list."""
	return {
		Privacy.CONTROL: _("Normal connection"),
		Privacy.NORMAL: _("Connection with Both microphone and file transfer"),
		Privacy.MIC: _("Connection with Microphone only"),
		Privacy.FILES: _("Connection with File transfer only"),
	}[Privacy(privacy)]


class ListChoice:
	"""A labelled list box (a list does not wrap at the ends, unlike radio buttons)."""

	def __init__(self, helper, label, choices, value):
		self.values = [choice[0] for choice in choices]
		self.list = helper.addLabeledControl(label, wx.ListBox, choices=[choice[1] for choice in choices])
		self.list.SetSelection(self.values.index(value) if value in self.values else 0)

	@property
	def value(self):
		index = self.list.GetSelection()
		return self.values[index] if index != wx.NOT_FOUND else self.values[0]

	def focus(self):
		self.list.SetFocus()


class ConnectionFields:
	"""Mode, Key, Privacy (in this Tab order)."""

	def __init__(
		self, parent, sizer, mode=ConnectionMode.LEADER, key="", privacy=Privacy.NORMAL, showPrivacy=False,
		privacyChoices=PRIVACY_CHOICES,
	):
		helper = guiHelper.BoxSizerHelper(parent, sizer=sizer)
		self.modes = ListChoice(helper, _("&Mode:"), (
			(ConnectionMode.LEADER, _("Control another computer")),
			(ConnectionMode.FOLLOWER, _("Allow this computer to be controlled")),
		), mode)
		self.key = helper.addLabeledControl(_("&Key:"), wx.TextCtrl, value=key)
		self.key.SetMaxLength(128)
		self.privacies = None
		if showPrivacy:
			choices = [(p, privacy_choice_label(p)) for p in privacyChoices]
			self.privacies = ListChoice(helper, _("Connection &type:"), choices, privacy)

	@property
	def mode(self):
		return self.modes.value

	@property
	def privacy(self):
		return self.privacies.value if self.privacies is not None else Privacy.NORMAL

class ConnectDialog(wx.Dialog):
	"""OK does not close the dialog at once: attempt(mode, key, privacy, done) connects and checks that no other
	pair uses the key; done(None) closes it, done(message) shows the message and puts the focus back on Key."""

	def __init__(self, parent, attempt):
		super().__init__(parent, title=_("Connect"))
		self.attempt = attempt
		self.checking = False
		layout = wx.BoxSizer(wx.VERTICAL)
		fields = wx.BoxSizer(wx.VERTICAL)
		layout.Add(fields, flag=wx.EXPAND | wx.ALL, border=10)
		# the list order stays the same; the mode this computer has connected with more often is selected
		# (a tie keeps "Control another computer"). Privacy always starts at its first choice.
		cfg = getRemoteConfig()
		mode = ConnectionMode.FOLLOWER if cfg["usedSlave"] > cfg["usedMaster"] else ConnectionMode.LEADER
		self.fields = ConnectionFields(self, fields, mode=mode, privacy=Privacy.NORMAL, showPrivacy=False)
		layout.Add(self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL), flag=wx.EXPAND | wx.ALL, border=10)
		self.SetSizerAndFit(layout)
		self.CentreOnParent()
		self.fields.modes.focus()
		# Alt+M / Alt+K jump to Mode and Key in every language
		keys = []
		for letter, control in (("M", self.fields.modes.list), ("K", self.fields.key)):
			ref = wx.NewIdRef()
			self.Bind(wx.EVT_MENU, lambda event, c=control: c.SetFocus(), id=ref)
			keys.append((wx.ACCEL_ALT, ord(letter), ref))
		self.SetAcceleratorTable(wx.AcceleratorTable(keys))
		self.Bind(wx.EVT_BUTTON, self._on_ok, id=wx.ID_OK)
		self.Bind(wx.EVT_BUTTON, self._on_cancel, id=wx.ID_CANCEL)

	def _on_ok(self, event):
		if self.checking or not _validate_key(self.fields.key):
			return
		self.checking = True
		if Spri is not None:
			ui.message(_("Checking the key..."), speechPriority=Spri.NOW)
		else:
			ui.message(_("Checking the key..."))
		self.attempt(self.fields.mode, self.fields.key.GetValue(), self.fields.privacy, self._done)

	def _done(self, error):
		if not self.checking or not self.IsModal():
			return
		self.checking = False
		if error is None:
			self.EndModal(wx.ID_OK)
			return
		gui.messageBox(error, _("Connect"), wx.OK | wx.ICON_WARNING, parent=self)
		self.fields.key.SetFocus()
		self.fields.key.SelectAll()

	def _on_cancel(self, event):
		self.checking = False
		event.Skip()


class ControlCenterDialog(wx.Dialog):
	"""Single keyboard-accessible hub (Windows+Shift+F11) listing all currently usable TH Toon Remote actions."""

	def __init__(self, parent, entries):
		super().__init__(parent, title=_("TH Toon Remote Control Center"))
		self.keys = [key for key, _label in entries]
		labels = [label for _key, label in entries]
		layout = wx.BoxSizer(wx.VERTICAL)
		fields = wx.BoxSizer(wx.VERTICAL)
		helper = guiHelper.BoxSizerHelper(self, sizer=fields)
		self.list = helper.addLabeledControl(_("&Actions:"), wx.ListBox, choices=labels)
		self.list.SetMinSize((420, min(320, max(160, len(labels) * 28))))
		if labels:
			self.list.SetSelection(0)
		layout.Add(fields, flag=wx.EXPAND | wx.ALL, border=10)
		buttons = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
		layout.Add(buttons, flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, border=10)
		self.SetAffirmativeId(wx.ID_OK)
		self.SetEscapeId(wx.ID_CANCEL)
		self.SetSizerAndFit(layout)
		self.CentreOnParent()
		self.list.SetFocus()
		self.list.Bind(wx.EVT_LISTBOX_DCLICK, self._on_activate)
		self.Bind(wx.EVT_CHAR_HOOK, self._on_key)
		self.Bind(wx.EVT_BUTTON, self._on_activate, id=wx.ID_OK)

	@property
	def selected_key(self):
		idx = self.list.GetSelection()
		if idx != wx.NOT_FOUND and 0 <= idx < len(self.keys):
			return self.keys[idx]
		return None

	def _on_activate(self, event):
		if self.selected_key is not None:
			self.EndModal(wx.ID_OK)

	def _on_key(self, event):
		code = event.GetKeyCode()
		if code == wx.WXK_ESCAPE:
			self.EndModal(wx.ID_CANCEL)
			return
		if code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER, wx.WXK_SPACE) and self.FindFocus() is self.list:
			if self.selected_key is not None:
				self.EndModal(wx.ID_OK)
			return
		event.Skip()


class CertificateDialog(wx.MessageDialog):
	def __init__(self, parent, fingerprint):
		super().__init__(
			parent,
			_(
				"The identity of the TH Toon Remote server could not be verified.\n\n"
				"Confirm that the following SHA-256 certificate fingerprint is correct before connecting.\n"
				"Server certificate fingerprint: {fingerprint}\n\nContinue connecting?"
			).format(fingerprint=fingerprint),
			_("Security Warning"),
			wx.YES_NO | wx.CANCEL | wx.CANCEL_DEFAULT | wx.ICON_WARNING,
		)
		self.SetYesNoLabels(_("Connect and remember this certificate"), _("Connect once"))


class ToonRemoteSettingsPanel(SettingsPanel):
	title = _("TH Toon Remote")

	def makeSettings(self, settingsSizer):
		cfg = getRemoteConfig()
		helper = guiHelper.BoxSizerHelper(self, sizer=settingsSizer)
		self.langChoice = helper.addLabeledControl(
			_("&Language:"),
			wx.Choice,
			choices=[_("Thai (Default)"), _("English")],
		)
		self.langChoice.SetSelection(1 if cfg["uiLanguage"] == "en" else 0)
		self.relayUrl = helper.addLabeledControl(_("&Relay server URL:"), wx.TextCtrl, value=cfg["relayUrl"])
		self.options = []
		for name, label in (
			("enableP2P", _("Enable direct P2P upgrade when possible")),
			("reportConnectionMode", _("Announce when connection mode changes (P2P / Server)")),
			("micSoundsToController", _("Allow the controlling computer to hear my microphone turning on and off")),
			("micOnConnect", _("Turn on my microphone when connected")),
			("autoSendDevLog", _("Automatically send technical diagnostic logs on errors (temporary)")),
		):
			box = wx.CheckBox(self, label=label)
			box.SetValue(cfg[name])
			helper.addItem(box)
			self.options.append((name, box))
		self.confirm = wx.CheckBox(self, label=_("Confirm before disconnecting when controlled"))
		self.auto = wx.CheckBox(self, label=_("Automatically connect after NVDA starts"))
		for control in (self.confirm, self.auto):
			helper.addItem(control)
		self.confirm.SetValue(cfg["confirmDisconnectAsFollower"])
		self.auto.SetValue(cfg["autoconnect"])

		group_sizer = wx.StaticBoxSizer(wx.VERTICAL, self, label=_("Automatic connection"))
		self.group = group_sizer.GetStaticBox()
		self.fields = ConnectionFields(
			self.group, group_sizer, ConnectionMode(cfg["mode"]), cfg["key"], Privacy.NORMAL, showPrivacy=False,
		)
		helper.addItem(group_sizer)
		self.group_sizer = group_sizer
		self.settings_sizer = settingsSizer
		self._update_group()
		self.auto.Bind(wx.EVT_CHECKBOX, self._on_auto)
		self.checkUpdate = wx.Button(self, label=_("Check for update"))
		self.checkUpdate.Bind(wx.EVT_BUTTON, self._on_check_update)
		helper.addItem(self.checkUpdate)
		self.openLogBtn = wx.Button(self, label=_("Open debug log"))
		self.openLogBtn.Bind(wx.EVT_BUTTON, self._on_open_log)
		helper.addItem(self.openLogBtn)

	def _on_open_log(self, event):
		import os
		if not os.path.isfile(debuglog.LOG_PATH):
			delayedMessage(_("No debug log has been created yet."))
			return
		os.startfile(debuglog.LOG_PATH)

	def _on_check_update(self, event):
		from . import updater

		delayedMessage(_("Checking for updates..."))
		updater.check_in_background(manual=True)

	def _update_group(self):
		enabled = self.auto.GetValue()
		self.group.Enable(enabled)
		self.settings_sizer.Show(self.group_sizer, enabled, recursive=True)

	def _on_auto(self, event):
		self._update_group()
		self.Layout()
		self._sendLayoutUpdatedEvent()

	def isValid(self):
		from urllib.parse import urlparse
		url = self.relayUrl.GetValue().strip()
		parsed = urlparse(url)
		valid = (
			parsed.scheme.lower() in ("ws", "wss")
			and bool(parsed.hostname)
			and not parsed.query
			and not parsed.fragment
			and "/ws/" not in (parsed.path or "").lower()
			and not (parsed.path or "").lower().rstrip("/").endswith("/ws")
		)
		if not valid:
			gui.messageBox(
				_("Relay server URL must be a valid ws:// or wss:// address (without /ws/ path or query string)."),
				_("Invalid relay URL"),
				wx.OK | wx.ICON_ERROR,
				parent=self,
			)
			self.relayUrl.SetFocus()
			return False
		return not self.auto.GetValue() or _validate_key(self.fields.key)

	def onSave(self):
		cfg = getRemoteConfig()
		cfg["uiLanguage"] = "en" if self.langChoice.GetSelection() == 1 else "th"
		cfg["relayUrl"] = self.relayUrl.GetValue().strip().rstrip("/")
		for name, box in self.options:
			cfg[name] = box.GetValue()
		cfg["confirmDisconnectAsFollower"] = self.confirm.GetValue()
		cfg["autoconnect"] = self.auto.GetValue()
		if cfg["autoconnect"]:
			cfg["mode"] = self.fields.mode.value
			cfg["key"] = self.fields.key.GetValue()
			cfg["autoPrivacy"] = Privacy.NORMAL.value

	def postSave(self):
		settingsChanged.notify()
