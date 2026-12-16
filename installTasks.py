import struct

import addonHandler
import config
import gui
from logHandler import log
import wx

addonHandler.initTranslation()


def onInstall():
	"""TH Toon Remote and NVDA's built-in Remote Access use the same keys, so both cannot run.
	Yes = turn Remote Access off and install. No = cancel the installation (nothing is installed)."""
	# NVDA 2024.1 (32-bit) installs the legacy package, which ships no 64-bit DLLs: it uses the
	# relay (WSS) and the pure-Python voice codec. NVDA's manifest minimum version gates the rest.
	try:
		enabled = config.conf["remote"]["enabled"]
	except Exception:
		return
	if not enabled:
		return
	answer = gui.messageBox(
		_(
			"NVDA's built-in Remote Access is turned on. It uses the same keys as TH Toon Remote, "
			"so both cannot work together.\n\n"
			"Yes: turn off Remote Access and install TH Toon Remote.\n"
			"No: cancel the installation."
		),
		_("TH Toon Remote"),
		wx.YES_NO | wx.YES_DEFAULT | wx.ICON_QUESTION,
	)
	if answer != wx.YES:
		log.info("TH Toon Remote installation cancelled: the user kept NVDA Remote Access on")
		# an exception from onInstall makes NVDA stop and remove the installation
		raise RuntimeError("Installation cancelled: NVDA Remote Access is still on.")
	try:
		config.conf["remote"]["enabled"] = False
		config.conf.save()
	except Exception:
		log.exception("TH Toon Remote could not save the built-in Remote Access setting")
