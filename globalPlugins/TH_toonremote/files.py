"""TH Toon Remote file transfer UI and relay coordination."""

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
from queue import Empty
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

import gui
from logHandler import log
import ui
import wx
try:
	from speech.priorities import Spri
except ImportError:
	Spri = None

from .i18n import tr as _
from .remote.compat import delayedMessage
from .remote.protocol import RemoteMessageType as Message
from .transfer import Cancelled, MAX_P2P_SIZE, MAX_RELAY_SIZE, MAX_SIZE, Offer, P2PTransferClient, WSTransferClient, TransferError, downloads_folder, sanitize_name

_MB = 1024 * 1024
_GB = 1024 * 1024 * 1024
_UUID = re.compile(r"[0-9a-f]{32}")


def _is_uuid(value):
	return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _size_text(size):
	if size < 1024:
		return _("{bytes} bytes").format(bytes=size)
	if size < _MB:
		return _("{kb:.1f} KB").format(kb=size / 1024)
	if size < _GB:
		return _("{mb:.1f} MB").format(mb=size / _MB)
	return _("{gb:.2f} GB").format(gb=size / _GB)


@dataclass
class Job:
	name: str
	size: int
	reservation: str
	phase: str
	path: Path | None = None
	peer: int | None = None
	target: str | None = None
	offer: Offer | None = None
	mode_label: str = ""
	count: int = 0
	cancel: Event = field(default_factory=Event)
	lock: Lock = field(default_factory=Lock)


class StatusDialog(wx.Dialog):
	def __init__(self, job, sending, cancel):
		super().__init__(
			gui.mainFrame,
			title=_("Sending file") if sending else _("Receiving file"),
			style=wx.CAPTION | wx.CLOSE_BOX,
		)
		self.job, self.sending, self.cancel = job, sending, cancel
		self.started = self.last_report = monotonic()
		self.confirming = False
		self.finished = False
		self.text = wx.TextCtrl(self, style=wx.TE_READONLY, size=(530, -1))
		self.text.SetName(_("Transfer status"))
		# NVDA reports this progress bar itself, as set in its "Progress bar output" option (beep, speak or both)
		self.gauge = wx.Gauge(self, range=100, size=(530, -1))
		self.percent = -1
		layout = wx.BoxSizer(wx.VERTICAL)
		layout.Add(self.text, flag=wx.ALL | wx.EXPAND, border=10)
		layout.Add(self.gauge, flag=wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, border=10)
		self.SetSizerAndFit(layout)
		self.CentreOnScreen()
		self.Bind(wx.EVT_CHAR_HOOK, self._key)
		self.Bind(wx.EVT_CLOSE, self._on_close)
		self.timer = wx.Timer(self)
		self.Bind(wx.EVT_TIMER, self._update, self.timer)
		self._update()
		self.timer.Start(250)

	def show(self):
		gui.mainFrame.prePopup()
		try:
			self.Show()
			self.text.SetFocus()
		finally:
			gui.mainFrame.postPopup()

	def _update(self, event=None):
		now = monotonic()
		count = self.job.count
		size = self.job.size
		eta = _("estimating time left")
		if count > 0:
			seconds = max(0, round((size - count) * (now - self.started) / count))
			if seconds < 60:
				eta = _("about {seconds} seconds left").format(seconds=seconds)
			else:
				minutes = round(seconds / 60)
				eta = (
					_("about 1 minute left") if minutes == 1
					else _("about {minutes} minutes left").format(minutes=minutes)
				)
		phase = self.job.phase
		if phase in {"reserve", "ask"}:
			status = _("Waiting for the other computer to accept {name}").format(name=self.job.name)
			self.started = now
		elif phase == "ready_wait" or (phase in {"upload", "download"} and count == 0):
			status = _("Starting to send {name}").format(name=self.job.name) if self.sending else (
				_("Waiting for the other computer to start sending {name}").format(name=self.job.name)
			)
			self.started = now
		else:
			mode = self.job.mode_label or _("via server")
			if size >= _GB:
				template = (
					_("Sending {name} ({mode}): {percent} percent, {count:.2f} of {size:.2f} GB, {eta}")
					if self.sending else
					_("Receiving {name} ({mode}): {percent} percent, {count:.2f} of {size:.2f} GB, {eta}")
				)
				status = template.format(
					name=self.job.name, mode=mode, percent=count * 100 // size if size else 100,
					count=count / _GB, size=size / _GB, eta=eta,
				)
			else:
				template = (
					_("Sending {name} ({mode}): {percent} percent, {count:.1f} of {size:.1f} MB, {eta}")
					if self.sending else
					_("Receiving {name} ({mode}): {percent} percent, {count:.1f} of {size:.1f} MB, {eta}")
				)
				status = template.format(
					name=self.job.name, mode=mode, percent=count * 100 // size if size else 100,
					count=count / _MB, size=size / _MB, eta=eta,
				)
		if status != self.text.GetValue():
			self.text.ChangeValue(status)
			self.text.SetInsertionPoint(0)
		percent = count * 100 // size if size and phase in {"upload", "download", "sent"} else 0
		if percent != self.percent:
			self.percent = percent
			self.gauge.SetValue(min(100, percent))
		if not self.confirming and now - self.last_report >= 10:
			self.last_report = now
			ui.message(status)

	def _key(self, event):
		key = event.GetKeyCode()
		if key == wx.WXK_SPACE:
			self._update()
			if Spri is not None:
				ui.message(self.text.GetValue(), speechPriority=Spri.NOW)
			else:
				ui.message(self.text.GetValue())
		elif key == wx.WXK_ESCAPE:
			self._confirm_cancel()

	def _on_close(self, event):
		if event.CanVeto():
			event.Veto()
			self._confirm_cancel()
		else:
			self.cancel(self.job)

	def _confirm_cancel(self):
		if self.confirming or self.finished:
			return
		self.confirming = True
		try:
			answer = gui.messageBox(
				_("Stop sending the file?") if self.sending else _("Stop receiving the file?"),
				_("TH Toon Remote"),
				wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
				parent=self,
			)
			if answer == wx.YES and not self.finished:
				self.cancel(self.job)
		finally:
			self.confirming = False
			if self.finished:
				self.Destroy()
			else:
				self.text.SetFocus()

	def finish(self):
		if self.finished:
			return
		self.finished = True
		self.timer.Stop()
		if not self.confirming:
			self.Destroy()


class Files:
	"""One file at a time across the relay channel. State changes run on the GUI thread.

	Sender: reserve (both sides agree nobody else is sending) -> ask (the receiver sees Yes/No; nothing is on
	the server yet) -> upload (after Yes; the receiver reads at the same time) -> sent -> the receiver says done.
	Receiver: prompt -> ready_wait (said Yes, waiting for the sender's server ticket) -> download -> done.
	The server deletes the file as soon as its last byte has been read; both sides also delete on any failure.
	"""

	def __init__(self, transport, switch_to_local, has_peer, allowed=lambda: True, secret="", block_remote=lambda on: None, relay_url="", room="", get_p2p=lambda: None, get_p2p_queue=lambda: None, audio_active=lambda: False):
		# block_remote(True) while the "receive this file?" question is open: only the person at this computer
		# may answer it, so the controller's key presses are dropped meanwhile
		self.block_remote = block_remote
		self.allowed = allowed  # False when either side's Privacy choice is "Microphone only"
		self.secret = secret  # the connection key: files are encrypted end to end with a key made from it
		self.relay_url = relay_url
		self.room = room
		self.get_p2p = get_p2p
		self.get_p2p_queue = get_p2p_queue
		self.audio_active = audio_active
		self.transport = transport
		self.switch_to_local = switch_to_local
		self.has_peer = has_peer
		self.node = uuid4().hex
		self.remote_busy = {}
		self.job = None
		self.status = None
		self.prompt = None
		self.reservation_timer = None
		self.closed = False
		self.choosing = False

	def _send(self, kind, **fields):
		if not self.closed:
			self.transport.send(kind, **fields)

	def _thread(self, target, *args):
		Thread(target=target, args=args, name="TH Toon file transfer", daemon=True).start()

	def _available(self):
		if self.closed:
			return False
		if self.job is not None:
			delayedMessage(_("A file is already being sent."))
			return False
		if self.remote_busy:
			delayedMessage(_("The other computer is sending a file. Try again when it has finished."))
			return False
		if not self.has_peer():
			delayedMessage(_("No one else is connected"))
			return False
		return True

	# ------------------------------------------------------------ sender

	def choose(self):
		if self.choosing or not self._available():
			return
		self.switch_to_local()
		self.choosing = True
		try:
			with wx.FileDialog(
				gui.mainFrame, message=_("Send file..."), style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
			) as dialog:
				gui.mainFrame.prePopup()
				try:
					if dialog.ShowModal() != wx.ID_OK:
						return
					path = Path(dialog.GetPath())
				finally:
					gui.mainFrame.postPopup()
		finally:
			self.choosing = False
		if not self._available():
			return
		try:
			size = path.stat().st_size
		except OSError:
			delayedMessage(_("Unable to open the selected file."))
			return
		p2p = self.get_p2p()
		is_p2p = p2p is not None and p2p.is_file_ready
		limit = MAX_P2P_SIZE if is_p2p else MAX_RELAY_SIZE
		if size > limit:
			if is_p2p:
				delayedMessage(_("The file is larger than 5 GB."))
			else:
				delayedMessage(_("The file is larger than 700 MB on server relay. Wait for direct P2P to send up to 5 GB."))
			return
		self.job = job = Job(path.name, size, uuid4().hex, "reserve", path=path)
		self._send(Message.TOON_TRANSFER_BUSY, busy=True, reservation=job.reservation, node=self.node)
		self.reservation_timer = wx.CallLater(8000, self._reservation_timeout, job)

	def _reservation_timeout(self, job):
		if job is self.job and job.phase == "reserve":
			self._finish(job, _("The other computer did not respond to the file transfer request."))

	def handleBusy(self, busy, reservation=None, node=None, ack=None, target=None, origin=None):
		if self.closed or type(busy) is not bool or type(origin) is not int or not _is_uuid(node):
			return
		job = self.job
		if ack is not None:
			if job and job.phase == "reserve" and ack == job.reservation and target == self.node:
				job.peer, job.target = origin, node
				job.phase = "ask"
				self.reservation_timer.Stop()
				self.reservation_timer = None
				# ask first: nothing goes to the server unless the other computer says Yes
				self._send(
					Message.TOON_FILE_OFFER, name=job.name, size=job.size,
					reservation=job.reservation, target=job.target,
				)
				self._show_status(job, True)
				delayedMessage(_("Waiting for the other computer to accept the file."))
			return
		if not _is_uuid(reservation):
			return
		if not busy:
			if self.remote_busy.get(origin) == (reservation, node):
				del self.remote_busy[origin]
			if (
				job and job.peer == origin and job.path is None and job.reservation == reservation
				and job.phase in {"prompt", "ready_wait", "download"}
			):
				self._abort(job, _("The other computer stopped sending the file."))
			return

		self.remote_busy[origin] = (reservation, node)
		# Simultaneous requests are settled before either side asks.
		if job and job.phase == "reserve" and reservation < job.reservation:
			self._finish(job, _("The other computer is sending a file. Try again when it has finished."))
		if self.job is None:
			self._send(Message.TOON_TRANSFER_BUSY, busy=False, node=self.node, ack=reservation, target=node)

	def handleReply(self, result=None, reservation=None, target=None, origin=None, **_ignored):
		job = self.job
		if (
			not job or job.path is None or job.reservation != reservation
			or (origin, target) != (job.peer, self.node) or not isinstance(result, str)
		):
			return
		if job.phase == "ask":
			if result == "accepted":
				job.phase = "upload"
				self._thread(self._upload, job)
			elif result == "declined":
				self._finish(job, _("The other computer declined the file."))
			return
		if job.phase not in {"upload", "sent"}:
			return
		if result == "done":
			self._finish(job, _("The other computer received the file."))
		elif result == "failed":
			self._abort(job, _("The other computer could not receive the file."))
		elif result == "cancelled":
			self._abort(job, _("The other computer stopped receiving the file."))

	def _drain_p2p_queue(self):
		q = self.get_p2p_queue()
		if q is None:
			return
		while True:
			try:
				q.get_nowait()
			except Empty:
				break
			except Exception:
				break

	def _upload(self, job):
		result = None
		p2p = self.get_p2p()
		p2p_queue = self.get_p2p_queue()
		if p2p is not None and p2p.is_file_ready and p2p_queue is not None:
			self._drain_p2p_queue()
			mode = "p2p"
			job.mode_label = _("direct P2P")
			client = P2PTransferClient(p2p, p2p_queue, audio_active=self.audio_active)
		else:
			mode = "ws-relay"
			job.mode_label = _("via server")
			client = WSTransferClient(self.relay_url, self.room, job.reservation)
		try:
			with job.path.open("rb") as file:
				if job.cancel.is_set():
					raise Cancelled()
				import os
				offer = Offer(job.reservation, mode, job.name, job.size, os.urandom(16).hex(), os.urandom(8).hex())
				wx.CallAfter(self._ready, job, offer)
				client.upload(
					file, offer, self.secret, cancel=job.cancel,
					progress=lambda count: setattr(job, "count", count),
				)
			result = True
		except Exception as error:
			result = error
		wx.CallAfter(self._uploaded, job, result)

	def _ready(self, job, offer):
		if self.job is job and job.phase == "upload" and not job.cancel.is_set():
			job.offer = offer
			fields = asdict(offer)
			del fields["name"], fields["size"]  # the receiver already has them from the question
			self._send(Message.TOON_FILE_READY, **fields, reservation=job.reservation, target=job.target)

	def _uploaded(self, job, result):
		if self.job is not job:
			return
		if job.cancel.is_set():
			self._abort(job)
			return
		if result is not True:
			self._log_error(result)
			if isinstance(result, TransferError) and result.code == "too_big":
				message = _("The file is larger than 700 MB.")
			elif isinstance(result, TransferError) and result.code == "server_full":
				message = _("The file transfer server is full.")
			elif isinstance(result, TransferError) and result.code == "too_many":
				message = _("Too many files from this computer are waiting on the server. Try again later.")
			else:
				message = _("Unable to send the file.")
			self._abort(job, message)
			return
		job.phase = "sent"
		self._hide_status()
		delayedMessage(_("File sent. Waiting for the other computer to finish receiving it."))

	# ------------------------------------------------------------ receiver

	def handleOffer(self, name=None, size=None, reservation=None, target=None, origin=None, **_ignored):
		if self.closed or target != self.node or type(origin) is not int:
			return
		busy = self.remote_busy.get(origin)
		if busy is None or busy[0] != reservation:
			return
		if not isinstance(name, str) or not name or type(size) is not int or not 0 <= size <= MAX_SIZE:
			return
		p2p = self.get_p2p()
		is_p2p = p2p is not None and p2p.is_file_ready
		if not self.allowed() or self.job is not None or (not is_p2p and size > MAX_RELAY_SIZE):
			# our own Privacy choice forbids files, or we are busy, or file exceeds relay limit: refuse without asking
			self._send(Message.TOON_FILE_REPLY, result="declined", reservation=reservation, target=busy[1])
			return
		job = self.job = Job(sanitize_name(name), size, reservation, "prompt", peer=origin, target=busy[1])
		with wx.MessageDialog(
			gui.mainFrame,
			_("The other computer sent you a file: {name} ({size}). Do you want to receive it?").format(
				name=job.name, size=_size_text(size),
			),
			_("Receive file"),
			wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
		) as dialog:
			self.prompt = dialog
			gui.mainFrame.prePopup()
			self.block_remote(True)
			try:
				accepted = dialog.ShowModal() == wx.ID_YES
			finally:
				self.block_remote(False)
				self.prompt = None
				gui.mainFrame.postPopup()
		if self.job is not job:
			return
		if not accepted:
			self._reply(job, "declined")
			self._finish(job)
			return
		job.phase = "ready_wait"
		self._reply(job, "accepted")
		self._show_status(job, False)

	def handleReady(self, id=None, down=None, salt=None, nonce=None, reservation=None, target=None, origin=None, **_ignored):
		job = self.job
		if (
			not job or job.path is not None or job.phase != "ready_wait" or job.reservation != reservation
			or (origin, target) != (job.peer, self.node)
		):
			return
		try:
			job.offer = Offer(id, down, job.name, job.size, salt, nonce)
		except TransferError:
			self._reply(job, "failed")
			self._finish(job, _("Unable to receive the file."))
			return
		job.phase = "download"
		self._thread(self._download, job)

	def _select_download_client(self, offer):
		p2p = self.get_p2p()
		p2p_queue = self.get_p2p_queue()
		p2p_ready = p2p is not None and p2p.is_file_ready and p2p_queue is not None
		# Honor the sender's chosen transport tag so a P2P transition mid-handshake cannot mismatch channels.
		# Legacy peers send down="ws", which keeps the automatic fallback behavior.
		if offer.down == "p2p":
			if not p2p_ready:
				raise TransferError("p2p_disconnected")
			return _("direct P2P"), P2PTransferClient(p2p, p2p_queue)
		if offer.down == "ws-relay" or not p2p_ready:
			return _("via server"), WSTransferClient(self.relay_url, self.room, offer.id)
		return _("direct P2P"), P2PTransferClient(p2p, p2p_queue)

	def _download(self, job):
		try:
			job.mode_label, client = self._select_download_client(job.offer)
			if isinstance(client, P2PTransferClient):
				self._drain_p2p_queue()
			result = client.download(
				job.offer, downloads_folder(), self.secret, cancel=job.cancel,
				progress=lambda count: setattr(job, "count", count),
			)
		except Exception as error:
			result = error
		wx.CallAfter(self._downloaded, job, result)

	def _downloaded(self, job, result):
		if self.job is not job:
			return
		if isinstance(result, Path):
			self._reply(job, "done")
			self._finish(job, _("File received: {name}, saved in Downloads.").format(name=result.name))
		elif job.cancel.is_set():
			self._reply(job, "cancelled")
			self._finish(job)
		else:
			self._log_error(result)
			self._reply(job, "failed")
			if isinstance(result, TransferError) and result.code == "disk_full":
				self._finish(job, _("Not enough free disk space to receive the file."))
			else:
				self._finish(job, _("Unable to receive the file."))

	def _reply(self, job, result):
		self._send(Message.TOON_FILE_REPLY, result=result, reservation=job.reservation, target=job.target)

	# ------------------------------------------------------------ both

	def handlePeerLeft(self, client=None, user_id=None):
		peer = client.get("id") if isinstance(client, dict) else user_id
		if type(peer) is not int:
			return
		self.remote_busy.pop(peer, None)
		if self.job and self.job.peer == peer:
			self._abort(self.job, _("File transfer cancelled."))

	def _show_status(self, job, sending):
		self.status = StatusDialog(job, sending, self._user_cancel)
		self.status.show()

	def _hide_status(self):
		if self.status is not None:
			self.status.finish()
			self.status = None

	@staticmethod
	def _log_error(error):
		# urllib failures can contain capability tokens in URLs.
		detail = error.code if isinstance(error, TransferError) else type(error).__name__
		log.warning("TH Toon Remote file transfer failed (%s)", detail)

	def _delete(self, id, token):
		pass

	def _user_cancel(self, job):
		if self.job is not job or job.cancel.is_set():
			return
		delayedMessage(_("File transfer cancelled."))
		if job.path is None and job.phase == "ready_wait":
			# receiver, before any data: tell the sender at once
			self._reply(job, "cancelled")
			self._finish(job)
		elif job.path is not None and job.phase == "ask":
			self._finish(job)  # the busy=False message closes the question on the other computer
		else:
			# a worker is running: it stops, and its callback tells the other side
			job.cancel.set()
			self._hide_status()

	def _abort(self, job, message=None):
		with job.lock:
			job.cancel.set()
		self._finish(job, message)

	def _finish(self, job, message=None):
		self.job = None
		self._drain_p2p_queue()
		self._hide_status()
		if self.reservation_timer is not None:
			self.reservation_timer.Stop()
			self.reservation_timer = None
		if self.prompt is not None and self.prompt.IsModal():
			self.prompt.EndModal(wx.ID_NO)
		if job.path is not None:
			self._send(Message.TOON_TRANSFER_BUSY, busy=False, reservation=job.reservation, node=self.node)
		if message:
			delayedMessage(message)

	def close(self):
		if self.job is not None:
			self._abort(self.job)
		self.closed = True
		self.remote_busy.clear()
