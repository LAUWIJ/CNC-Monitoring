"""Minimal zero-dependency MQTT 3.1.1 client (Python standard library only).

Supports plain TCP and TLS (verified by default, optional insecure mode for self-signed certs),
anonymous or username/password auth, Last Will & Testament (LWT), retained and QoS 0/1 PUBLISH,
SUBSCRIBE (used for Home Assistant's birth topic), keepalive PINGREQ/PINGRESP, and clean DISCONNECT.
"""
from __future__ import annotations

import logging
import socket
import ssl
import struct
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

KEEPALIVE_S = 60
MAX_REMAINING_LEN = 4 * 1024 * 1024

CONNACK_ERRORS = {
    1: "unacceptable protocol version",
    2: "client identifier rejected",
    3: "broker unavailable",
    4: "bad username or password",
    5: "not authorized",
}

PKT_PINGREQ = b"\xC0\x00"
PKT_DISCONNECT = b"\xE0\x00"


class MqttError(Exception):
    """Raised on MQTT protocol, connection, or authentication errors."""


# -------------------------------------------------------------------- wire codec
def encode_remaining_length(n: int) -> bytes:
    """Encode MQTT variable-length integer (1-4 bytes)."""
    if n < 0 or n > 268_435_455:
        raise ValueError(f"MQTT remaining length out of range: {n}")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def encode_bytes(b: bytes) -> bytes:
    """Encode a length-prefixed binary field (2-byte big-endian length)."""
    if len(b) > 65535:
        raise ValueError(f"MQTT binary field too long: {len(b)}")
    return struct.pack("!H", len(b)) + b


def encode_string(s: str) -> bytes:
    """Encode a UTF-8 MQTT string (2-byte big-endian length)."""
    return encode_bytes(s.encode("utf-8"))


def pkt_connect(
    client_id: str,
    username: str = "",
    password: str = "",
    keepalive: int = KEEPALIVE_S,
    clean_session: bool = True,
    will_topic: str = "",
    will_payload: bytes = b"",
    will_qos: int = 0,
    will_retain: bool = False,
) -> bytes:
    """Build an MQTT 3.1.1 CONNECT packet."""
    flags = 0
    if clean_session:
        flags |= 0x02
    if will_topic:
        flags |= 0x04 | ((will_qos & 0x03) << 3)
        if will_retain:
            flags |= 0x20
    if username:
        flags |= 0x80
        if password:
            # MQTT 3.1.1 §3.1.2.9 forbids password flag when username flag is 0
            flags |= 0x40
    vh = encode_string("MQTT") + bytes([0x04, flags]) + struct.pack("!H", keepalive)
    # MQTT 3.1.1 §3.1.3 payload order: Client ID, Will Topic, Will Message, Username, Password
    pl = encode_string(client_id)
    if will_topic:
        pl += encode_string(will_topic) + encode_bytes(will_payload)
    if username:
        pl += encode_string(username)
        if password:
            pl += encode_string(password)
    body = vh + pl
    return bytes([0x10]) + encode_remaining_length(len(body)) + body


def pkt_publish(
    topic: str,
    payload: bytes,
    qos: int = 0,
    retain: bool = False,
    pkt_id: Optional[int] = None,
) -> bytes:
    """Build an MQTT 3.1.1 PUBLISH packet."""
    header = 0x30 | ((qos & 0x03) << 1) | (0x01 if retain else 0)
    body = encode_string(topic)
    if qos > 0:
        body += struct.pack("!H", pkt_id if pkt_id is not None else 1)
    body += payload
    return bytes([header]) + encode_remaining_length(len(body)) + body


def pkt_subscribe(pkt_id: int, topic: str, qos: int = 0) -> bytes:
    """Build an MQTT 3.1.1 SUBSCRIBE packet for a single topic filter."""
    body = struct.pack("!H", pkt_id) + encode_string(topic) + bytes([qos & 0x03])
    return bytes([0x82]) + encode_remaining_length(len(body)) + body


def pkt_puback(pkt_id: int) -> bytes:
    """Build an MQTT 3.1.1 PUBACK packet."""
    return struct.pack("!BBH", 0x40, 2, pkt_id)


def parse_publish(flags: int, body: bytes) -> tuple[str, bytes, Optional[int]]:
    """Decode a PUBLISH packet body -> (topic, payload, pkt_id_or_None)."""
    if len(body) < 2:
        raise MqttError("truncated PUBLISH packet")
    qos = (flags >> 1) & 0x03
    tlen = struct.unpack("!H", body[:2])[0]
    pos = 2 + tlen
    if pos > len(body):
        raise MqttError("truncated PUBLISH topic")
    topic = body[2:pos].decode("utf-8", "replace")
    pkt_id = None
    if qos > 0:
        if pos + 2 > len(body):
            raise MqttError("truncated PUBLISH packet id")
        pkt_id = struct.unpack("!H", body[pos:pos + 2])[0]
        pos += 2
    return topic, body[pos:], pkt_id


def explain_error(exc: Exception, host: str, port: int) -> str:
    """Return a plain-English explanation of common MQTT connection failures."""
    raw = f"{type(exc).__name__}: {exc}"
    msg = str(exc).lower()
    if isinstance(exc, socket.gaierror):
        return f"broker {host} not found - check the hostname or IP address ({raw})"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"TLS certificate verification failed for {host} - disable 'Verify TLS certificate' for a self-signed certificate ({raw})"
    if isinstance(exc, ssl.SSLError):
        return f"TLS error connecting to {host}:{port} - check whether the broker uses TLS on port {port} ({raw})"
    if isinstance(exc, (ConnectionRefusedError, TimeoutError)) or "timed out" in msg:
        return f"cannot reach MQTT broker {host}:{port} - is Mosquitto running and port {port} open? ({raw})"
    if "bad username or password" in msg:
        return f"MQTT login refused - check username and password ({exc})"
    if "not authorized" in msg:
        return f"MQTT broker denied access - check user permissions for this topic ({exc})"
    return str(exc) if isinstance(exc, MqttError) else raw


# -------------------------------------------------------------------- client
class MqttClient:
    """Synchronous MQTT 3.1.1 client with safe keepalive and optional TLS."""

    def __init__(
        self,
        host: str,
        port: int = 1883,
        username: str = "",
        password: str = "",
        client_id: str = "",
        keepalive: int = KEEPALIVE_S,
        use_tls: bool = False,
        tls_verify: bool = True,
        will_topic: str = "",
        will_payload: bytes | str = b"",
        will_qos: int = 0,
        will_retain: bool = True,
        timeout: float = 10.0,
        on_message: Optional[Callable[[str, bytes], None]] = None,
    ):
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.client_id = client_id or f"cnc-monitor-{int(time.time())}"
        self.keepalive = max(10, int(keepalive))
        self.use_tls = bool(use_tls)
        self.tls_verify = bool(tls_verify)
        self.will_topic = will_topic
        self.will_payload = will_payload.encode("utf-8") if isinstance(will_payload, str) else bytes(will_payload)
        self.will_qos = will_qos
        self.will_retain = bool(will_retain)
        self.timeout = float(timeout)
        self.on_message = on_message

        self._sock: Optional[socket.socket] = None
        self._tx_lock = threading.Lock()
        self._pkt_id = 0
        self._last_tx = 0.0
        self._last_rx = 0.0
        self._ping_pending = False

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def _next_pkt_id(self) -> int:
        self._pkt_id = (self._pkt_id % 65535) + 1
        return self._pkt_id

    def _send_raw(self, data: bytes) -> None:
        with self._tx_lock:
            sock = self._sock
            if sock is None:
                raise MqttError("not connected")
            sock.sendall(data)
            self._last_tx = time.monotonic()

    def _recv_exact(self, n: int) -> bytes:
        sock = self._sock
        if sock is None:
            raise MqttError("not connected")
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise MqttError("connection closed by broker")
            buf.extend(chunk)
        self._last_rx = time.monotonic()
        return bytes(buf)

    def _read_packet(self) -> tuple[int, int, bytes]:
        first = self._recv_exact(1)[0]
        ptype = (first >> 4) & 0x0F
        flags = first & 0x0F
        mult = 1
        length = 0
        for _ in range(4):
            b = self._recv_exact(1)[0]
            length += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
        else:
            raise MqttError("malformed MQTT remaining length")
        if length > MAX_REMAINING_LEN:
            raise MqttError(f"MQTT packet too large: {length}")
        body = self._recv_exact(length) if length else b""
        return ptype, flags, body

    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock: socket.socket = raw
        try:
            if self.use_tls:
                if self.tls_verify:
                    ctx = ssl.create_default_context()
                else:
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                sock = ctx.wrap_socket(raw, server_hostname=self.host)
            sock.settimeout(self.timeout)
            self._sock = sock
            now = time.monotonic()
            self._last_tx = now
            self._last_rx = now
            self._ping_pending = False
            self._send_raw(
                pkt_connect(
                    client_id=self.client_id,
                    username=self.username,
                    password=self.password,
                    keepalive=self.keepalive,
                    clean_session=True,
                    will_topic=self.will_topic,
                    will_payload=self.will_payload,
                    will_qos=self.will_qos,
                    will_retain=self.will_retain,
                )
            )
            ptype, _flags, body = self._read_packet()
            if ptype != 2 or len(body) < 2:
                raise MqttError(f"expected CONNACK, got packet type {ptype}")
            rc = body[1]
            if rc != 0:
                raise MqttError(CONNACK_ERRORS.get(rc, f"CONNACK error code {rc}"))
        except Exception:
            self.disconnect(graceful=False)
            raise

    def publish(self, topic: str, payload: bytes | str, retain: bool = False, qos: int = 0) -> None:
        data = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        pkt_id = self._next_pkt_id() if qos > 0 else None
        self._send_raw(pkt_publish(topic, data, qos=qos, retain=retain, pkt_id=pkt_id))

    def subscribe(self, topic: str, qos: int = 0) -> int:
        pid = self._next_pkt_id()
        self._send_raw(pkt_subscribe(pid, topic, qos=qos))
        return pid

    def _check_keepalive(self) -> None:
        now = time.monotonic()
        if self._ping_pending and now - self._last_rx > self.keepalive * 1.5 + 5:
            raise MqttError("keepalive timeout")
        if now - self._last_tx >= self.keepalive * 0.5:
            self._send_raw(PKT_PINGREQ)
            self._ping_pending = True

    def poll(self, timeout: float = 0.5) -> bool:
        """Read and handle at most one incoming packet, servicing keepalive pings.

        Returns True if a packet was received, False on timeout.
        """
        sock = self._sock
        if sock is None:
            raise MqttError("not connected")
        sock.settimeout(timeout)
        try:
            ptype, flags, body = self._read_packet()
        except (socket.timeout, TimeoutError):
            self._check_keepalive()
            return False
        except ssl.SSLWantReadError:
            self._check_keepalive()
            return False

        self._ping_pending = False
        if ptype == 3:  # PUBLISH
            topic, payload, pkt_id = parse_publish(flags, body)
            if pkt_id is not None:
                self._send_raw(pkt_puback(pkt_id))
            if self.on_message is not None:
                try:
                    self.on_message(topic, payload)
                except Exception as e:
                    log.warning("MQTT message handler error on %s: %s", topic, e)
        elif ptype == 13:  # PINGRESP
            pass
        elif ptype == 9:  # SUBACK
            pass
        elif ptype == 4:  # PUBACK
            pass
        elif ptype == 14:  # DISCONNECT
            raise MqttError("broker closed connection")
        self._check_keepalive()
        return True

    def disconnect(self, graceful: bool = True) -> None:
        with self._tx_lock:
            sock = self._sock
            self._sock = None
            if sock is not None:
                if graceful:
                    try:
                        sock.settimeout(2.0)
                        sock.sendall(PKT_DISCONNECT)
                    except OSError:
                        pass
                try:
                    sock.close()
                except OSError:
                    pass
