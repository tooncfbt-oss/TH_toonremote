"""Braille names that moved in NVDA 2026 (the old ones still work there but log a deprecation warning
and will be removed). NVDA 2025.x only has the old names."""

import braille

try:
	from braille.display.driver import BrailleDisplayDriver
	from braille.display.gesture import BrailleDisplayGesture
	from braille.input.gesture import BrailleInputGesture
	from braille.extensions import decide_enabled
except ImportError:  # NVDA 2025.x
	import brailleInput

	BrailleDisplayDriver = braille.BrailleDisplayDriver
	BrailleDisplayGesture = braille.BrailleDisplayGesture
	BrailleInputGesture = brailleInput.BrailleInputGesture
	decide_enabled = braille.decide_enabled


def brailleExtension(name):
	"""A braille extension point (pre_writeCells, filter_displaySize, displayChanged, ...): from
	braille.extensions where NVDA has it, else the old place on the braille module."""
	try:
		from braille import extensions
	except ImportError:
		extensions = None
	if extensions is not None and hasattr(extensions, name):
		return getattr(extensions, name)
	return getattr(braille, name)


# ---------------------------------------------------------------------------------------------
# NVDA 2024.1 (and older) lack some extension points that NVDA 2025+ has. On a newer NVDA the real
# ones are used; here small stand-ins give the same register/unregister/notify behaviour.
# ---------------------------------------------------------------------------------------------
import threading

import extensionPoints
import ui
import wx
from logHandler import log

_patchLock = threading.Lock()


def delayedMessage(text, *args, **kwargs):
	"""ui.delayedMessage (NVDA 2025+): speak a message a moment later so it does not cut off other speech."""
	real = getattr(ui, "delayedMessage", None)
	if real is not None:
		return real(text, *args, **kwargs)
	wx.CallAfter(wx.CallLater, 700, ui.message, text)


try:
	from speech.extensions import post_speechPaused, pre_speechQueued
except ImportError:  # NVDA 2024.1: only speechCanceled exists there

	class _PatchedAction(extensionPoints.Action):
		"""An Action whose NVDA hook is installed when the first handler registers."""

		def __init__(self, install):
			super().__init__()
			self._install = install

		def register(self, handler):
			with _patchLock:
				self._install()
			super().register(handler)

	_installed = set()

	def _installSpeechPatches():
		import speech
		import speech.speech as speechModule
		from speech.priorities import Spri

		if "speech" in _installed:
			return
		_installed.add("speech")

		manager = getattr(speech, "_manager", None)
		if manager is not None and getattr(manager, "speak", None) is not None:
			originalManagerSpeak = manager.speak

			def managerSpeak(speechSequence, priority=Spri.NORMAL, *args, **kwargs):
				normPriority = Spri.NORMAL if priority is None else priority
				try:
					pre_speechQueued.notify(speechSequence=speechSequence, priority=normPriority)
				except Exception:
					log.exception("TH Toon Remote: speech forwarding failed")
				return originalManagerSpeak(speechSequence, normPriority, *args, **kwargs)

			manager.speak = managerSpeak
		else:
			originalSpeak = speechModule.speak

			def speak(speechSequence, *args, **kwargs):
				try:
					priority = kwargs.get("priority")
					if priority is None and len(args) >= 2:
						priority = args[1]
					if priority is None:
						priority = Spri.NORMAL
					pre_speechQueued.notify(speechSequence=speechSequence, priority=priority)
				except Exception:
					log.exception("TH Toon Remote: speech forwarding failed")
				return originalSpeak(speechSequence, *args, **kwargs)

			for module in (speechModule, speech):
				if getattr(module, "speak", None) is originalSpeak:
					module.speak = speak

		originalPause = speechModule.pauseSpeech

		def pauseSpeech(switch):
			result = originalPause(switch)
			try:
				post_speechPaused.notify(switch=switch)
			except Exception:
				log.exception("TH Toon Remote: speech pause forwarding failed")
			return result

		for module in (speechModule, speech):
			if getattr(module, "pauseSpeech", None) is originalPause:
				module.pauseSpeech = pauseSpeech

	pre_speechQueued = _PatchedAction(_installSpeechPatches)
	post_speechPaused = _PatchedAction(_installSpeechPatches)


try:
	from inputCore import decide_handleRawKey
except ImportError:  # NVDA 2024.1: wrap the low-level keyboard hook callbacks instead

	class _RawKeyDecider(extensionPoints.Decider):
		def __init__(self):
			super().__init__()
			self._originals = None

		def register(self, handler):
			super().register(handler)
			self._hook()

		def unregister(self, handler):
			super().unregister(handler)
			if not list(self.handlers):
				self._unhook()

		def _hook(self):
			import winInputHook

			with _patchLock:
				if self._originals is not None:
					return
				originalDown, originalUp = winInputHook.keyDownCallback, winInputHook.keyUpCallback
				self._originals = (originalDown, originalUp)

				def keyDown(vkCode, scanCode, extended, injected):
					if not injected and not self._decide(vkCode, scanCode, extended, True):
						return False
					return originalDown(vkCode, scanCode, extended, injected) if originalDown else True

				def keyUp(vkCode, scanCode, extended, injected):
					if not injected and not self._decide(vkCode, scanCode, extended, False):
						return False
					return originalUp(vkCode, scanCode, extended, injected) if originalUp else True

				self._wrappers = (keyDown, keyUp)
				winInputHook.setCallbacks(keyDown=keyDown, keyUp=keyUp)

		def _decide(self, vkCode, scanCode, extended, pressed):
			try:
				return self.decide(vkCode=vkCode, scanCode=scanCode, extended=extended, pressed=pressed)
			except Exception:
				log.exception("TH Toon Remote: raw key handler failed")
				return True

		def _unhook(self):
			import winInputHook

			with _patchLock:
				if self._originals is None:
					return
				originalDown, originalUp = self._originals
				self._originals = None
				# only restore what is still ours, so another add-on's hook is not undone
				if winInputHook.keyDownCallback is self._wrappers[0]:
					winInputHook.setCallbacks(keyDown=originalDown)
				if winInputHook.keyUpCallback is self._wrappers[1]:
					winInputHook.setCallbacks(keyUp=originalUp)

	decide_handleRawKey = _RawKeyDecider()