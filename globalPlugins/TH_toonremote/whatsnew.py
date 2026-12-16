"""Select GitHub release notes and show them before an update."""

import re


_LANGUAGE_HEADERS = {
	"English": False,
	"## English": False,
	"ภาษาไทย": True,
	"## ภาษาไทย": True,
	"Thai": True,
	"## Thai": True,
}
_THAI = re.compile(r"[\u0E00-\u0E7F]")
_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)")


def release_notes(body, thai):
	"""Return plain-text notes in the preferred language, with a fallback."""
	lines = (body or "").splitlines()
	has_headers = any(line.strip() in _LANGUAGE_HEADERS for line in lines)
	sections = {False: [], True: []}
	section = None
	for line in lines:
		header = _LANGUAGE_HEADERS.get(line.strip())
		if header is not None:
			section = header
			continue
		if has_headers and section is None:
			continue

		text = re.sub(r"^\s*#+\s*", "", line)
		text = re.sub(r"^\s*[-*]\s+", "", text)
		text = text.replace("**", "").replace("__", "").replace("`", "").rstrip()
		if text.lstrip().casefold().startswith("download:"):
			continue
		if text and not _MARKDOWN_LINK.sub("", text).strip():
			continue
		text = _MARKDOWN_LINK.sub(r"\1", text).rstrip()

		if section is not None:
			languages = (section,)
		elif text:
			languages = (bool(_THAI.search(line)),)
		else:
			languages = (False, True)
		for language in languages:
			notes = sections[language]
			if text or (notes and (has_headers or notes[-1])):
				notes.append(text)

	return "\n".join(sections[thai]).rstrip() or "\n".join(sections[not thai]).rstrip()


def ask_update(name, version, current, body, _):
	"""Show release notes on the GUI thread using the add-on's translator."""
	import gui
	import wx
	from .i18n import is_thai

	frame = gui.mainFrame
	notes = release_notes(body, is_thai())
	intro = _("A new version of {name} ({version}) is available. You have {current}.").format(
		name=name, version=version, current=current,
	)
	message = "\n".join((intro, "", _("What's new:"), notes or _("No details were given for this version.")))
	title = _("{name} update").format(name=name)
	with wx.Dialog(frame, title=title, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER) as dialog:
		label = _("What's new")
		label_ctrl = wx.StaticText(dialog, label=label)
		text = wx.TextCtrl(
			dialog, value=message, name=label, style=wx.TE_MULTILINE | wx.TE_READONLY,
			size=dialog.FromDIP((520, 260)),
		)
		update = wx.Button(dialog, wx.ID_OK, label=_("Update"))
		not_now = wx.Button(dialog, wx.ID_CANCEL, label=_("Not now"))
		update.SetDefault()
		dialog.SetEscapeId(wx.ID_CANCEL)

		border = dialog.FromDIP(10)
		buttons = wx.BoxSizer(wx.HORIZONTAL)
		buttons.Add(update, flag=wx.RIGHT, border=border)
		buttons.Add(not_now)
		layout = wx.BoxSizer(wx.VERTICAL)
		layout.Add(label_ctrl, flag=wx.TOP | wx.LEFT | wx.RIGHT, border=border)
		layout.Add(text, 1, wx.ALL | wx.EXPAND, border)
		layout.Add(buttons, flag=wx.ALIGN_RIGHT | wx.LEFT | wx.RIGHT | wx.BOTTOM, border=border)
		dialog.SetSizerAndFit(layout)
		dialog.CentreOnScreen()

		frame.prePopup()
		try:
			text.SetFocus()
			text.SetInsertionPoint(0)
			return dialog.ShowModal() == wx.ID_OK
		finally:
			frame.postPopup()
