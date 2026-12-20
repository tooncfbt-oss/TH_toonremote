# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Network transport layer for NVDA Remote.

This module provides the core networking functionality for NVDA Remote.

Classes:
	Transport: Base class defining the transport interface
	TCPTransport: Implementation of secure TCP socket transport
	RelayTransport: Extended TCP transport for relay server connections
	ConnectorThread: Helper class for connection management

The transport layer handles:
	* Secure socket connections with SSL/TLS
	* Message serialization and deserialization
	* Connection management and reconnection
	* Event notifications for connection state changes
	* Message routing based on RemoteMessageType enum

All network operations run in background threads, while message handlers
are called on the main wxPython thread for thread-safety.
"""

from abc import ABC, abstractmethod
import hashlib
import select
import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass
from logHandler import log
from queue import Empty, Queue
from typing import Any, Literal, Optional, Self

import wx
from extensionPoints import Action, HandlerRegistrar

from . import configuration
from .connectionInfo import ConnectionInfo, DEFAULT_RELAY_URL
from .protocol import PROTOCOL_VERSION, RemoteMessageType
from .serializer import Serializer
from .ws_client import OPCODE_TEXT, WebSocketClient, WebSocketClosed, WebSocketError

try:
	from ..debuglog import dlog
except ImportError:
	def dlog(_cat: str, _msg: str) -> None:
		pass

try:
	from .. import devlog_upload
except ImportError:
	devlog_upload = None


@dataclass
class RemoteExtensionPoint:
	"""Bridges local extension points to remote message sending.

	This class connects local NVDA extension points to the remote transport layer,
	allowing local events to trigger remote messages with optional argument transformation.

	:note: The filter function, if provided, should take (*args, **kwargs) and return
	       a new kwargs dict to be sent in the message.
	"""

	extensionPoint: HandlerRegistrar
	"""The NVDA extension point to bridge"""

	messageType: RemoteMessageType
	"""The remote message type to send"""

	filter: Optional[Callable[..., dict[str, Any]]] = None
	"""Optional function to transform arguments before sending"""

	transport: Optional["Transport"] = None
	"""The transport instance (set on registration)"""

	def remoteBridge(self, *args: Any, **kwargs: Any) -> Literal[True]:
		"""Bridge function that gets registered to the extension point.

		Handles calling the filter if present and sending the message.

		:param args: Positional arguments from the extension point
		:param kwargs: Keyword arguments from the extension point
		:return: Always returns True to allow other handlers to process the event
		"""
		if self.filter is not None:
			# Filter should transform args/kwargs into just the kwargs needed for the message
			kwargs = self.filter(*args, **kwargs)
		if self.transport is not None:
			self.transport.send(self.messageType, **kwargs)
		return True

	def register(self, transport: "Transport") -> None:
		"""Register this bridge with a transport and the extension point."""
		self.transport = transport
		self.extensionPoint.register(self.remoteBridge)

	def unregister(self) -> None:
		"""Unregister this bridge from the extension point."""
		self.extensionPoint.unregister(self.remoteBridge)


class Transport(ABC):
	"""Base class defining the network transport interface for NVDA Remote.

	This abstract base class defines the interface that all network transports must implement.
	It provides core functionality for secure message passing, connection management,
	and event handling between NVDA instances.

	The Transport class handles:

	* Message serialization and routing using a pluggable serializer
	* Connection state management and event notifications
	* Registration of message type handlers
	* Thread-safe connection events

	To implement a new transport:

	1. Subclass Transport
	2. Implement connection logic in run()
	3. Call onTransportConnected() when connected
	4. Use send() to transmit messages
	5. Call appropriate event notifications

	Example:
		>>> serializer = JSONSerializer()
		>>> transport = TCPTransport(serializer, ("localhost", 8090))
		>>> transport.registerInbound(RemoteMessageType.key, handle_key)
		>>> transport.run()
	"""

	def __init__(self, serializer: Serializer) -> None:
		"""Initialize the transport.

		:param serializer: The serializer instance to use for message encoding/decoding
		"""
		self.serializer: Serializer = serializer
		"""The message serializer instance"""

		self.connected: bool = False
		""" True if transport has an active connection """

		self.successfulConnects: int = 0
		""" Counter of successful connection attempts """

		self.connectedEvent: threading.Event = threading.Event()
		""" Event that is set when connected """

		self.inboundHandlers: dict[RemoteMessageType, Action] = {}
		""" Registered message handlers """

		self.outboundHandlers: dict[RemoteMessageType, RemoteExtensionPoint] = {}
		""" Registered message handlers for outgoing messages"""

		self.transportConnected: Action = Action()
		"""Notifies when the transport is connected"""

		self.transportDisconnected: Action = Action()
		"""Notifies when the transport is disconnected"""

		self.transportCertificateAuthenticationFailed: Action = Action()
		"""Notifies when the transport fails to authenticate the certificate"""

		self.transportConnectionFailed: Action = Action()
		""" Notifies when the transport fails to connect """

		self.transportClosing: Action = Action()
		""" Notifies when the transport is closing """

	@abstractmethod
	def run(self) -> None:
		"""Connection logic for this transport."""
		...

	def onTransportConnected(self) -> None:
		"""Handle successful transport connection.

		:note: Called internally when connection established:
		    - Increments successful connection counter
		    - Sets connected flag to True
		    - Sets connected event
		    - Notifies transportConnected listeners
		"""
		self.successfulConnects += 1
		self.connected = True
		self.connectedEvent.set()
		self.transportConnected.notify()

	def registerInbound(self, type: RemoteMessageType, handler: Callable[..., None]) -> None:
		"""Register a handler for incoming messages of a specific type.

		:param type: The message type to handle
		:param handler: Callback function to process messages of this type
		:note: Multiple handlers can be registered for the same type.
		    Handlers are called asynchronously on wx main thread via CallAfter.
		    Handler will receive message payload as kwargs.
		:example:
		    >>> def handleKeypress(keyCode, pressed):
		    ...     print(f"Key {keyCode} {'pressed' if pressed else 'released'}")
		    >>> transport.registerInbound(RemoteMessageType.KEY, handleKeypress)
		"""
		if type not in self.inboundHandlers:
			log.debug(f"Creating new handler for {type}")
			self.inboundHandlers[type] = Action()
		log.debug(f"Registering handler for {type}")
		self.inboundHandlers[type].register(handler)

	def unregisterInbound(self, type: RemoteMessageType, handler: Callable) -> None:
		"""Remove a previously registered message handler.

		:param type: The message type to unregister from
		:param handler: The handler function to remove
		:note: If handler was not registered, this is a no-op
		"""
		self.inboundHandlers[type].unregister(handler)
		log.debug(f"Unregistered handler for {type}")

	def registerOutbound(
		self,
		extensionPoint: HandlerRegistrar,
		messageType: RemoteMessageType,
		filter: Optional[Callable[..., dict[str, Any]]] = None,
	) -> None:
		"""Register an extension point to a message type.

		:param extensionPoint: The extension point to register
		:param messageType: The message type to register the extension point to
		:param filter: Optional function to transform message before sending
		:note: Filter function should take (*args, **kwargs) and return new kwargs dict
		"""
		remoteExtension = RemoteExtensionPoint(
			extensionPoint=extensionPoint,
			messageType=messageType,
			filter=filter,
		)
		remoteExtension.register(self)
		self.outboundHandlers[messageType] = remoteExtension

	def unregisterOutbound(self, messageType: RemoteMessageType) -> None:
		"""Unregister an extension point from a message type.

		Args:
			messageType (RemoteMessageType): The message type to unregister the extension point from
		"""
		self.outboundHandlers[messageType].unregister()
		del self.outboundHandlers[messageType]

	@abstractmethod
	def send(self, type: RemoteMessageType, **kwargs: Any) -> None:
		"""Send a message through this transport.

		:param type: Message type, typically a RemoteMessageType enum value.
		:param kwargs: Message payload data to serialize.
		"""
		...


class TCPTransport(Transport):
	"""TLS transport adapted from NVDA Remote Access."""

	def __init__(self, address, serializer, timeout=5, insecure=False, fingerprint=None):
		super().__init__(serializer=serializer)
		self.address = address
		self.timeout = timeout
		self.insecure = insecure
		self.fingerprint = fingerprint
		self.lastFailFingerprint = None
		self.closed = False
		self.serverSock = None
		self.stateLock = threading.RLock()
		self.serverSockLock = threading.Lock()
		self.queue = Queue()
		self.buffer = b""
		self.reconnectorThread = ConnectorThread(self)

	def _openSocket(self, insecure=False):
		host, port = self.address
		context = ssl.create_default_context()
		context.minimum_version = ssl.TLSVersion.TLSv1_2
		if insecure:
			context.check_hostname = False
			context.verify_mode = ssl.CERT_NONE
		sock = socket.create_connection((host, port), self.timeout)
		try:
			sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
			if hasattr(socket, "SIO_KEEPALIVE_VALS"):
				try:
					sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 60000, 2000))
				except OSError:
					pass
			return context.wrap_socket(sock, server_hostname=host)
		except BaseException:
			sock.close()
			raise

	@staticmethod
	def _fingerprint(sock):
		return hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()

	def _connectSocket(self):
		if self.insecure:
			return self._openSocket(insecure=True)
		try:
			return self._openSocket()
		except ssl.SSLCertVerificationError:
			candidate = self._openSocket(insecure=True)
			try:
				self.lastFailFingerprint = self._fingerprint(candidate)
				trusted = self.fingerprint or configuration.getRemoteConfig()["trustedFingerprint"]
				if self.lastFailFingerprint == trusted:
					# Keep the exact socket whose certificate we just checked.
					return candidate
			except BaseException:
				candidate.close()
				raise
			candidate.close()
			raise

	def run(self):
		if self.closed:
			return
		try:
			sock = self._connectSocket()
		except ssl.SSLCertVerificationError:
			if not self.closed:
				self.transportCertificateAuthenticationFailed.notify()
			return
		except OSError:
			if not self.closed:
				self.transportConnectionFailed.notify()
			return

		with self.stateLock:
			if self.closed:
				sock.close()
				return
			self.serverSock = sock
			self.buffer = b""
			self.onTransportConnected()
			sender = threading.Thread(target=self.sendQueue, args=(sock,), name="TH Toon relay send", daemon=True)
			sender.start()
		try:
			self._readLoop(sock)
		except OSError:
			pass
		finally:
			with self.stateLock:
				self.connected = False
				self.connectedEvent.clear()
				self.serverSock = None
			self._shutdownSocket(sock)
			self.queue.put(None)
			sender.join()
			sock.close()
			while True:
				try:
					self.queue.get_nowait()
				except Empty:
					break
			if not self.closed:
				self.transportDisconnected.notify()

	def _readLoop(self, sock):
		while not self.closed:
			with self.serverSockLock:
				pending = sock.pending()
			if not pending and not select.select([sock], [], [], 0.25)[0]:
				continue
			with self.serverSockLock:
				sock.setblocking(False)
				try:
					data = sock.recv(16384)
				except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
					continue
				finally:
					sock.settimeout(self.timeout)
			if not data:
				return
			self.buffer += data
			while b"\n" in self.buffer:
				line, _, self.buffer = self.buffer.partition(b"\n")
				self.parse(line, sock)
			if len(self.buffer) > 4 * 1024 * 1024:
				log.warning("TH Toon Remote received an oversized relay message")
				return

	def parse(self, line, sock):
		try:
			obj = self.serializer.deserialize(line)
			if not isinstance(obj, dict):
				return
			messageType = RemoteMessageType(obj.pop("type"))
		except (ValueError, TypeError, KeyError, AttributeError):
			return
		if (handler := self.inboundHandlers.get(messageType)) is not None:
			wx.CallAfter(self._dispatch, sock, handler, obj)

	def _dispatch(self, sock, handler, obj):
		if sock is self.serverSock and self.connected:
			handler.notify(**obj)

	def sendQueue(self, sock):
		while (item := self.queue.get()) is not None:
			if self.closed or not self.connected:
				return
			try:
				with self.serverSockLock:
					sock.sendall(item)
			except OSError:
				self._shutdownSocket(sock)
				return

	def send(self, type, **kwargs):
		with self.stateLock:
			if self.connected:
				self.queue.put(self.serializer.serialize(type=type, **kwargs))

	@staticmethod
	def _shutdownSocket(sock):
		try:
			sock.shutdown(socket.SHUT_RDWR)
		except OSError:
			pass

	def close(self):
		with self.stateLock:
			if self.closed:
				return
			self.closed = True
			self.connected = False
			self.connectedEvent.clear()
			self.reconnectorThread.stopEvent.set()
			if self.serverSock is not None:
				self._shutdownSocket(self.serverSock)
		self.transportClosing.notify()


class RelayTransport(TCPTransport):
	"""Transport for connecting through a relay server.

	Extends TCPTransport with relay-specific protocol handling for channels
	and connection types. Manages protocol versioning and channel joining.
	"""

	def __init__(
		self,
		serializer: Serializer,
		address: tuple[str, int],
		timeout: int = 5,
		channel: str | None = None,
		connectionType: str | None = None,
		protocolVersion: int = PROTOCOL_VERSION,
		insecure: bool = False,
		fingerprint: str | None = None,
	) -> None:
		"""Initialize a new RelayTransport instance.

		:param serializer: Serializer for encoding/decoding messages
		:param address: Tuple of (host, port) to connect to
		:param timeout: Connection timeout in seconds, defaults to 0
		:param channel: Channel name to join, defaults to ``None``
		:param connectionType: Connection type identifier, defaults to ``None``
		:param protocolVersion: Protocol version to use, defaults to :const:`PROTOCOL_VERSION`
		:param insecure: Whether to skip certificate verification, defaults to ``False``
		"""
		super().__init__(
			address=address,
			serializer=serializer,
			timeout=timeout,
			insecure=insecure,
			fingerprint=fingerprint,
		)
		log.info(f"Connecting to {address}")
		self.channel: str | None = channel
		"""Relay channel name"""

		self.connectionType: str | None = connectionType
		""" Type of relay connection """

		self.protocolVersion: int = protocolVersion
		""" Protocol version in use """

		self.transportConnected.register(self.onConnected)

	@classmethod
	def create(cls, connectionInfo: ConnectionInfo, serializer: Serializer) -> Self:
		"""Create a RelayTransport from a ConnectionInfo object.

		:param connectionInfo: ConnectionInfo instance containing connection details
		:param serializer: Serializer instance for message encoding/decoding
		:return: Configured RelayTransport instance ready for connection
		"""
		return cls(
			serializer=serializer,
			address=(connectionInfo.hostname, connectionInfo.port),
			channel=connectionInfo.room,  # never the key itself (see connectionInfo.roomName)
			connectionType=connectionInfo.mode,
			insecure=connectionInfo.insecure,
			fingerprint=connectionInfo.fingerprint,
		)

	def onConnected(self) -> None:
		self.send(RemoteMessageType.PROTOCOL_VERSION, version=self.protocolVersion)
		self.send(RemoteMessageType.JOIN, channel=self.channel, connection_type=self.connectionType)


class ConnectorThread(threading.Thread):
	def __init__(self, connector: Transport, reconnectDelay: int = 5, backoff: tuple[float, ...] | None = None):
		super().__init__(name="TH Toon relay connect", daemon=True)
		self.connector = connector
		self.reconnectDelay = reconnectDelay
		self.backoff = backoff
		self.stopEvent = threading.Event()

	def run(self):
		import time
		attempt = 0
		while not self.stopEvent.is_set():
			started = time.monotonic()
			self.connector.run()
			if time.monotonic() - started >= 10.0:
				attempt = 0
			if self.backoff:
				delay = self.backoff[min(attempt, len(self.backoff) - 1)]
			else:
				delay = self.reconnectDelay
			attempt += 1
			if self.stopEvent.wait(delay):
				break


_P2P_CONTROL_TYPES = frozenset({
	RemoteMessageType.KEY,
	RemoteMessageType.SPEAK,
	RemoteMessageType.CANCEL,
	RemoteMessageType.PAUSE_SPEECH,
	RemoteMessageType.TONE,
	RemoteMessageType.WAVE,
	RemoteMessageType.SEND_SAS,
	RemoteMessageType.INDEX,
	RemoteMessageType.DISPLAY,
	RemoteMessageType.BRAILLE_INPUT,
	RemoteMessageType.SET_BRAILLE_INFO,
	RemoteMessageType.SET_DISPLAY_SIZE,
	RemoteMessageType.SET_CLIPBOARD_TEXT,
})


class WebSocketRelayTransport(Transport):
	"""WebSocket (WSS) transport for connecting through Cloudflare Workers + Durable Objects."""

	PING_INTERVAL = 20.0
	PONG_TIMEOUT = 50.0

	def __init__(
		self,
		serializer: Serializer,
		relayUrl: str,
		timeout: int = 10,
		channel: str | None = None,
		connectionType: str | None = None,
		protocolVersion: int = PROTOCOL_VERSION,
		insecure: bool = False,
	) -> None:
		super().__init__(serializer=serializer)
		self.relayUrl = (relayUrl or DEFAULT_RELAY_URL).strip().rstrip("/")
		self.timeout = timeout
		self.channel = channel
		self.connectionType = connectionType
		self.protocolVersion = protocolVersion
		self.insecure = insecure
		self.closed = False
		self.ws: WebSocketClient | None = None
		self.p2pControlSender: Callable[[str], bool] | None = None
		self.lastConnectError: Exception | None = None
		self.lastConnectErrorKind: str = ""
		self.connectAttempts: int = 0
		self.stateLock = threading.RLock()
		self.queue: Queue[str | None] = Queue()
		self.reconnectorThread = ConnectorThread(self, reconnectDelay=5, backoff=(1.0, 2.0, 5.0))
		self.transportConnected.register(self.onConnected)

	@classmethod
	def create(cls, connectionInfo: ConnectionInfo, serializer: Serializer) -> Self:
		return cls(
			serializer=serializer,
			relayUrl=connectionInfo.relayUrl,
			channel=connectionInfo.room,
			connectionType=connectionInfo.mode,
			insecure=connectionInfo.insecure,
		)

	def onConnected(self) -> None:
		self.send(RemoteMessageType.PROTOCOL_VERSION, version=self.protocolVersion)
		self.send(RemoteMessageType.JOIN, channel=self.channel, connection_type=self.connectionType)

	@staticmethod
	def _classify_connect_error(err: Exception) -> str:
		if isinstance(err, ssl.SSLCertVerificationError):
			return "tls"
		status_code = getattr(err, "status_code", None)
		if status_code == 429:
			return "http_429"
		if status_code == 403:
			return "http_403"
		if status_code in (400, 404, 426):
			return "http_4xx"
		return "network"

	def run(self) -> None:
		if self.closed:
			return
		url = f"{self.relayUrl}/ws/control?room={self.channel}"
		try:
			ws = WebSocketClient.connect(url, timeout=self.timeout, insecure=self.insecure)
		except (ssl.SSLCertVerificationError, WebSocketError, OSError, ValueError) as err:
			self.connectAttempts += 1
			self.lastConnectError = err
			kind = self._classify_connect_error(err)
			self.lastConnectErrorKind = kind
			safe_host = self.relayUrl.split("?", 1)[0]
			log.warning(
				"TH Toon Remote WSS connect failed host=%s kind=%s attempt=%d err=%s: %s",
				safe_host, kind, self.connectAttempts, type(err).__name__, err,
			)
			dlog("transport", f"ws_connect_failed host={safe_host} kind={kind} attempt={self.connectAttempts} err={type(err).__name__}: {err}")
			if devlog_upload is not None:
				try:
					devlog_upload.upload_async(f"ws_connect_failed:{kind}")
				except Exception:
					pass
			if not self.closed:
				self.transportConnectionFailed.notify()
			return

		self.lastConnectError = None
		self.lastConnectErrorKind = ""
		self.connectAttempts = 0

		with self.stateLock:
			if self.closed:
				ws.close(nonblocking=True)
				return
			self.ws = ws
			self.onTransportConnected()
			sender = threading.Thread(target=self.sendQueue, args=(ws,), name="TH Toon relay send", daemon=True)
			sender.start()

		try:
			self._readLoop(ws)
		except (OSError, ValueError, WebSocketError):
			pass
		finally:
			with self.stateLock:
				self.connected = False
				self.connectedEvent.clear()
				self.ws = None
			ws.close()
			self.queue.put(None)
			sender.join()
			while True:
				try:
					self.queue.get_nowait()
				except Empty:
					break
			if not self.closed:
				self.transportDisconnected.notify()

	def _readLoop(self, ws: WebSocketClient) -> None:
		import time
		last_rx = time.monotonic()
		next_ping = last_rx + self.PING_INTERVAL
		while not self.closed:
			frame = ws.recv(timeout=0.25)
			now = time.monotonic()
			if ws.last_rx > last_rx:
				last_rx = ws.last_rx
			if now - last_rx > self.PONG_TIMEOUT:
				dlog("transport", f"pong_timeout age={now - last_rx:.1f}s")
				raise WebSocketError("Pong timeout")
			if now >= next_ping:
				self.queue.put('{"type":"ping"}')
				next_ping = now + self.PING_INTERVAL
			if frame is None:
				continue
			opcode, payload = frame
			if opcode == OPCODE_TEXT:
				self.parse(payload, ws)

	def parse(
		self,
		line: bytes,
		ws: WebSocketClient,
		default_origin: int | None = None,
		allowed_types: frozenset[RemoteMessageType] | None = None,
	) -> None:
		try:
			obj = self.serializer.deserialize(line)
			if not isinstance(obj, dict):
				return
			msg_type = obj.pop("type")
			if msg_type == "pong":
				return
			messageType = RemoteMessageType(msg_type)
		except (ValueError, TypeError, KeyError, AttributeError):
			return
		if allowed_types is not None and messageType not in allowed_types:
			return
		if default_origin is not None and "origin" not in obj:
			obj["origin"] = default_origin
		if (handler := self.inboundHandlers.get(messageType)) is not None:
			wx.CallAfter(self._dispatch, ws, handler, obj)

	def feed_p2p_control(self, text: str, origin: int | None = None) -> None:
		with self.stateLock:
			ws = self.ws
			connected = self.connected
		if ws is not None and connected:
			self.parse(text.encode("utf-8"), ws, default_origin=origin, allowed_types=_P2P_CONTROL_TYPES)

	def _dispatch(self, ws: WebSocketClient, handler: Action, obj: dict[str, Any]) -> None:
		if ws is self.ws and self.connected:
			handler.notify(**obj)

	def sendQueue(self, ws: WebSocketClient) -> None:
		while (item := self.queue.get()) is not None:
			if self.closed or not self.connected:
				return
			try:
				ws.send_text(item)
			except (OSError, WebSocketClosed):
				ws.close()
				return

	def send(self, type: RemoteMessageType, **kwargs: Any) -> None:
		with self.stateLock:
			if not self.connected:
				return
			raw = self.serializer.serialize(type=type, **kwargs)
			text = raw.rstrip(b"\n").decode("utf-8")
			p2p_sender = self.p2pControlSender if type in _P2P_CONTROL_TYPES else None
		if p2p_sender is not None:
			try:
				if p2p_sender(text):
					return
			except Exception:
				log.warning("TH Toon Remote P2P control send failed; falling back to WSS", exc_info=True)
		with self.stateLock:
			if self.connected:
				self.queue.put(text)

	def close(self) -> None:
		with self.stateLock:
			if self.closed:
				return
			self.closed = True
			self.connected = False
			self.connectedEvent.clear()
			self.reconnectorThread.stopEvent.set()
			if self.ws is not None:
				self.ws.close(nonblocking=True)
		self.transportClosing.notify()
