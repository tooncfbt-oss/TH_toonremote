"""Pure-Python RFC 6455 WebSocket client for TH Toon Remote (stdlib only, no external dependencies)."""

import base64
import hashlib
import os
import select
import socket
import ssl
import struct
import threading
import time
from urllib.parse import unquote, urlparse
import urllib.request

OPCODE_CONT = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DEFAULT_USER_AGENT = "NVDA-TH_toonremote"


class WebSocketError(OSError):
	"""Raised on WebSocket protocol or handshake errors."""

	def __init__(
		self,
		message: str = "",
		*,
		status_code: int | None = None,
		cf_ray: str = "",
		cf_mitigated: str = "",
	) -> None:
		super().__init__(message)
		self.status_code = status_code
		self.cf_ray = cf_ray
		self.cf_mitigated = cf_mitigated


class WebSocketClosed(WebSocketError):
	"""Raised when the WebSocket connection is closed."""


def _mask_bytes(data: bytes, mask: bytes) -> bytes:
	"""Fast RFC 6455 XOR masking using integer XOR on 4-byte aligned chunks."""
	if not data:
		return b""
	n = len(data)
	pad = (-n) % 4
	padded = data + (b"\x00" * pad)
	mask_repeated = mask * (len(padded) // 4)
	masked_int = int.from_bytes(padded, "big") ^ int.from_bytes(mask_repeated, "big")
	return masked_int.to_bytes(len(padded), "big")[:n]


def _format_host(host: str) -> str:
	return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _connect_tcp(host: str, port: int, timeout: float) -> socket.socket:
	"""Connect over TCP with a capped per-address timeout so dead IPv6 records fall back quickly to IPv4."""
	deadline = time.monotonic() + max(0.5, timeout)
	infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
	if not infos:
		raise OSError(f"No addresses found for {host}:{port}")
	last_err: OSError | None = None
	multiple = len(infos) > 1
	for family, socktype, proto, _canonname, sockaddr in infos:
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			break
		per_timeout = min(2.5, remaining) if multiple else remaining
		s = socket.socket(family, socktype, proto)
		try:
			s.settimeout(per_timeout)
			s.connect(sockaddr)
			s.settimeout(timeout)
			return s
		except OSError as err:
			last_err = err
			try:
				s.close()
			except OSError:
				pass
	if last_err is not None:
		raise last_err
	raise TimeoutError(f"Timed out connecting to {host}:{port}")


def _resolve_proxy(host: str, use_tls: bool) -> str | None:
	"""Return Windows/system HTTP proxy URL for `host`, or None if direct."""
	try:
		if urllib.request.proxy_bypass(host):
			return None
		proxies = urllib.request.getproxies()
	except Exception:
		return None
	if use_tls:
		return proxies.get("https") or proxies.get("all") or None
	return proxies.get("http") or proxies.get("all") or None


def _open_proxy_tunnel(proxy_url: str, target_host: str, target_port: int, timeout: float) -> socket.socket:
	"""Open an HTTP CONNECT tunnel through `proxy_url` to `(target_host, target_port)`."""
	raw_url = proxy_url if "://" in proxy_url else f"http://{proxy_url}"
	p = urlparse(raw_url)
	if not p.hostname:
		raise WebSocketError(f"Invalid proxy URL: {proxy_url}")
	proxy_port = p.port or (443 if p.scheme == "https" else 80)
	sock = _connect_tcp(p.hostname, proxy_port, timeout)
	try:
		sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
		if p.scheme == "https":
			pctx = ssl.create_default_context()
			pctx.minimum_version = ssl.TLSVersion.TLSv1_2
			sock = pctx.wrap_socket(sock, server_hostname=p.hostname)
		host_fmt = _format_host(target_host)
		lines = [
			f"CONNECT {host_fmt}:{target_port} HTTP/1.1",
			f"Host: {host_fmt}:{target_port}",
			f"User-Agent: {DEFAULT_USER_AGENT}",
			"Proxy-Connection: Keep-Alive",
		]
		if p.username is not None:
			creds = f"{unquote(p.username)}:{unquote(p.password or '')}".encode("utf-8")
			token = base64.b64encode(creds).decode("ascii")
			lines.append(f"Proxy-Authorization: Basic {token}")
		lines.extend(["", ""])
		sock.sendall("\r\n".join(lines).encode("ascii"))

		buf = bytearray()
		while b"\r\n\r\n" not in buf:
			chunk = sock.recv(4096)
			if not chunk:
				raise WebSocketError("Proxy closed connection during CONNECT handshake")
			buf += chunk
			if len(buf) > 16384:
				raise WebSocketError("Proxy CONNECT response too large")
		status_line = bytes(buf).partition(b"\r\n")[0].decode("latin-1")
		parts = status_line.split(" ", 2)
		code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
		if code != 200:
			raise WebSocketError(f"Proxy CONNECT failed: {status_line}", status_code=code)
		return sock
	except BaseException:
		try:
			sock.close()
		except OSError:
			pass
		raise


class WebSocketClient:
	"""Thread-safe (one reader, one writer) RFC 6455 WebSocket client over TCP/TLS."""

	def __init__(self, sock: socket.socket, *, max_frame_size: int = 2 * 1024 * 1024, initial_buffer: bytes = b"") -> None:
		self.sock = sock
		self.max_frame_size = max_frame_size
		self._recv_buf = bytearray(initial_buffer)
		self._send_lock = threading.Lock()
		self._closed = False
		self.last_rx: float = time.monotonic()

	@classmethod
	def connect(
		cls,
		url: str,
		*,
		timeout: float = 10.0,
		headers: dict[str, str] | None = None,
		insecure: bool = False,
		max_frame_size: int = 2 * 1024 * 1024,
	) -> "WebSocketClient":
		parsed = urlparse(url)
		if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
			raise ValueError(f"Invalid WebSocket URL: {url}")
		use_tls = parsed.scheme == "wss"
		host = parsed.hostname
		port = parsed.port or (443 if use_tls else 80)
		path = parsed.path or "/"
		if parsed.query:
			path = f"{path}?{parsed.query}"

		proxy_url = _resolve_proxy(host, use_tls)
		if proxy_url:
			raw_sock = _open_proxy_tunnel(proxy_url, host, port, timeout)
		else:
			raw_sock = _connect_tcp(host, port, timeout)
		try:
			raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
			if hasattr(socket, "SIO_KEEPALIVE_VALS"):
				try:
					raw_sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 20000, 2000))
				except OSError:
					pass
			if use_tls:
				ctx = ssl.create_default_context()
				ctx.minimum_version = ssl.TLSVersion.TLSv1_2
				if insecure:
					ctx.check_hostname = False
					ctx.verify_mode = ssl.CERT_NONE
				sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
			else:
				sock = raw_sock
		except BaseException:
			raw_sock.close()
			raise

		try:
			key_bytes = os.urandom(16)
			ws_key = base64.b64encode(key_bytes).decode("ascii")
			host_fmt = _format_host(host)
			host_header = host_fmt if (use_tls and port == 443) or (not use_tls and port == 80) else f"{host_fmt}:{port}"
			req_lines = [
				f"GET {path} HTTP/1.1",
				f"Host: {host_header}",
				"Upgrade: websocket",
				"Connection: Upgrade",
				f"Sec-WebSocket-Key: {ws_key}",
				"Sec-WebSocket-Version: 13",
			]
			has_ua = False
			if headers:
				for k, v in headers.items():
					if k.lower() == "user-agent":
						has_ua = True
					req_lines.append(f"{k}: {v}")
			if not has_ua:
				req_lines.append(f"User-Agent: {DEFAULT_USER_AGENT}")
			req_lines.append("")
			req_lines.append("")
			sock.sendall("\r\n".join(req_lines).encode("ascii"))

			buf = bytearray()
			while b"\r\n\r\n" not in buf:
				chunk = sock.recv(4096)
				if not chunk:
					raise WebSocketError("Connection closed during WebSocket handshake")
				buf += chunk
				if len(buf) > 16384:
					raise WebSocketError("WebSocket handshake response too large")

			header_bytes, _, leftover = bytes(buf).partition(b"\r\n\r\n")
			lines = header_bytes.decode("latin-1").split("\r\n")
			status_line = lines[0]
			parts = status_line.split(" ", 2)
			status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None

			resp_headers: dict[str, str] = {}
			for line in lines[1:]:
				if ":" in line:
					name, val = line.split(":", 1)
					resp_headers[name.strip().lower()] = val.strip()

			if status_code != 101:
				cf_ray = resp_headers.get("cf-ray", "")
				cf_mitigated = resp_headers.get("cf-mitigated", "")
				detail = f"WebSocket handshake failed: {status_line}"
				if cf_ray:
					detail += f" cf_ray={cf_ray}"
				if cf_mitigated:
					detail += f" cf_mitigated={cf_mitigated}"
				raise WebSocketError(
					detail,
					status_code=status_code,
					cf_ray=cf_ray,
					cf_mitigated=cf_mitigated,
				)

			expected_accept = base64.b64encode(
				hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
			).decode("ascii")
			if resp_headers.get("sec-websocket-accept") != expected_accept:
				raise WebSocketError("Invalid Sec-WebSocket-Accept header")

			sock.settimeout(timeout)
			return cls(sock, max_frame_size=max_frame_size, initial_buffer=leftover)
		except BaseException:
			sock.close()
			raise

	def _send_frame(self, opcode: int, payload: bytes) -> None:
		mask = os.urandom(4)
		length = len(payload)
		header = bytearray([0x80 | opcode])
		if length < 126:
			header.append(0x80 | length)
		elif length <= 0xFFFF:
			header.append(0x80 | 126)
			header.extend(struct.pack("!H", length))
		else:
			header.append(0x80 | 127)
			header.extend(struct.pack("!Q", length))
		header.extend(mask)
		frame = bytes(header) + _mask_bytes(payload, mask)
		with self._send_lock:
			if self._closed:
				raise WebSocketClosed("WebSocket is closed")
			self.sock.sendall(frame)

	def send_text(self, text: str) -> None:
		self._send_frame(OPCODE_TEXT, text.encode("utf-8"))

	def send_binary(self, data: bytes) -> None:
		self._send_frame(OPCODE_BINARY, data)

	def send_ping(self, data: bytes = b"") -> None:
		self._send_frame(OPCODE_PING, data)

	def send_pong(self, data: bytes = b"") -> None:
		self._send_frame(OPCODE_PONG, data)

	def _has_pending_ssl(self) -> bool:
		pending = getattr(self.sock, "pending", None)
		return bool(pending and pending() > 0)

	def _read_exact(self, n: int) -> bytes:
		while len(self._recv_buf) < n:
			chunk = self.sock.recv(max(4096, n - len(self._recv_buf)))
			if not chunk:
				raise WebSocketClosed("WebSocket EOF")
			self._recv_buf += chunk
		out = bytes(self._recv_buf[:n])
		del self._recv_buf[:n]
		return out

	def _read_frame(self) -> tuple[bool, int, bytes]:
		b1, b2 = self._read_exact(2)
		fin = bool(b1 & 0x80)
		opcode = b1 & 0x0F
		masked = bool(b2 & 0x80)
		length = b2 & 0x7F
		if length == 126:
			(length,) = struct.unpack("!H", self._read_exact(2))
		elif length == 127:
			(length,) = struct.unpack("!Q", self._read_exact(8))
		if length > self.max_frame_size:
			raise WebSocketError(f"Frame too large: {length}")
		mask = self._read_exact(4) if masked else None
		payload = self._read_exact(length)
		if mask is not None:
			payload = _mask_bytes(payload, mask)
		return fin, opcode, payload

	def recv(self, timeout: float | None = 0.25) -> tuple[int, bytes] | None:
		"""Wait up to `timeout` seconds for the next data message (text or binary).

		Returns `(opcode, payload)` or `None` on timeout.
		Automatically responds to PING frames and raises `WebSocketClosed` on CLOSE/EOF.
		"""
		if self._closed:
			raise WebSocketClosed("WebSocket is closed")

		if not self._recv_buf and not self._has_pending_ssl():
			readable, _, _ = select.select([self.sock], [], [], timeout)
			if not readable:
				return None

		fragments: list[bytes] = []
		msg_opcode: int | None = None
		total = 0

		while True:
			fin, opcode, payload = self._read_frame()
			self.last_rx = time.monotonic()
			if opcode == OPCODE_PING:
				try:
					self.send_pong(payload)
				except OSError:
					pass
				if msg_opcode is None and not self._recv_buf and not self._has_pending_ssl():
					return None
				continue
			if opcode == OPCODE_PONG:
				if msg_opcode is None and not self._recv_buf and not self._has_pending_ssl():
					return None
				continue
			if opcode == OPCODE_CLOSE:
				self._closed = True
				raise WebSocketClosed("Server closed WebSocket")

			if opcode != OPCODE_CONT:
				msg_opcode = opcode
			elif msg_opcode is None:
				raise WebSocketError("Unexpected continuation frame")

			total += len(payload)
			if total > self.max_frame_size:
				raise WebSocketError("Fragmented message too large")
			fragments.append(payload)

			if fin:
				return msg_opcode, b"".join(fragments)

	def close(self, *, nonblocking: bool = False) -> None:
		if nonblocking:
			if self._closed:
				return
			self._closed = True
			acquired = self._send_lock.acquire(blocking=False)
			if acquired:
				try:
					try:
						self.sock.settimeout(0.1)
						mask = os.urandom(4)
						self.sock.sendall(b"\x88\x80" + mask)
					except OSError:
						pass
					try:
						self.sock.shutdown(socket.SHUT_RDWR)
					except OSError:
						pass
					try:
						self.sock.close()
					except OSError:
						pass
				finally:
					self._send_lock.release()
			else:
				def _teardown() -> None:
					try:
						self.sock.shutdown(socket.SHUT_RDWR)
					except OSError:
						pass
					try:
						self.sock.close()
					except OSError:
						pass

				threading.Thread(target=_teardown, name="TH Toon ws close", daemon=True).start()
			return

		with self._send_lock:
			if self._closed:
				return
			self._closed = True
			try:
				mask = os.urandom(4)
				self.sock.sendall(b"\x88\x80" + mask)
			except OSError:
				pass
			try:
				self.sock.shutdown(socket.SHUT_RDWR)
			except OSError:
				pass
			try:
				self.sock.close()
			except OSError:
				pass
