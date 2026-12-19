"""Minimal client for the T3 Code server's WebSocket RPC (standard library only).

T3 serves its web UI's API as Effect RPC over a WebSocket at /ws. A scoped bearer
token (`t3 auth session issue --scope orchestration:read --scope orchestration:operate`)
buys a short-lived WebSocket ticket at POST /api/auth/websocket-ticket/rpc.

Messages are JSON, one per frame:
  client -> {"_tag": "Request", "id": "1", "tag": "<method>", "payload": {...}, "headers": []}
  server -> {"_tag": "Exit", "requestId": "1", "exit": {"_tag": "Success"|"Failure", ...}}
            {"_tag": "Chunk", "requestId": "1", "values": [...]}   (streams)
            {"_tag": "Ping"}                                        (answer with Pong)
"""
import base64
import json
import os
import re
import socket
import struct
import time
import urllib.error
import urllib.request
import uuid

PROTOCOL_VERSION = 2
SESSION_BUSY_ERROR = "The current session is still running background agents or commands"


class T3Error(RuntimeError):
    def __init__(self, message, *, code="t3_error", **details):
        super().__init__(message)
        self.details = {"error_code": code, **details}


class AuthError(T3Error):
    """The bearer token was refused (expired or revoked)."""


class _WebSocket:
    def __init__(self, host, port, path, timeout):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            f"Origin: http://{host}:{port}\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise T3Error("connection closed during the WebSocket handshake", code="handshake_closed")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status:
            match = re.match(r"HTTP/\d\.\d (\d{3})", status)
            raise T3Error("WebSocket handshake refused", code="handshake_rejected",
                          http_status=int(match[1]) if match else None)

    def close(self):
        try:
            self.send(b"", opcode=8)
        except OSError:
            pass
        self.sock.close()

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(1 << 16)
            if not chunk:
                raise T3Error("WebSocket closed by the server", code="connection_closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, data, opcode=1):
        if isinstance(data, str):
            data = data.encode()
        mask = os.urandom(4)
        n = len(data)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 1 << 16:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self.sock.sendall(head + mask + masked)

    def recv(self):
        message = b""
        while True:
            b0, b1 = self._read(2)
            fin, opcode, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 9:
                self.send(payload, opcode=10)
                continue
            if opcode == 10:
                continue
            if opcode == 8:
                raise T3Error("WebSocket closed by the server", code="connection_closed")
            message += payload
            if fin:
                return message.decode("utf-8", "replace")


class T3Client:
    # Loopback only: never let http(s)_proxy environment variables route the
    # token-bearing ticket request through a proxy.
    _opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __init__(self, token, host="127.0.0.1", port=3773, timeout=60):
        self.token, self.host, self.port, self.timeout = token, host, port, timeout
        self._ws = None
        self._next_id = 0

    # -- connection ---------------------------------------------------------------------
    def _ticket(self):
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}/api/auth/websocket-ticket/rpc", data=b"", method="POST",
            headers={"Authorization": "Bearer " + self.token})
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                ticket = json.loads(r.read()).get("ticket")
                if not isinstance(ticket, str) or not ticket:
                    raise T3Error("T3 omitted its WebSocket ticket", code="ticket_missing")
                return ticket
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AuthError("T3 refused the watchdog token", code="ticket_unauthorized", http_status=e.code) from None
            raise T3Error("T3 rejected the ticket request", code="ticket_http_error", http_status=e.code) from None
        except (urllib.error.URLError, OSError) as e:
            raise T3Error("T3 server unreachable", code="ticket_unreachable", errno=getattr(e, "errno", None)) from None
        except (ValueError, AttributeError):
            raise T3Error("T3 returned an invalid ticket response", code="ticket_invalid") from None

    def _connect(self):
        if self._ws is None:
            path = f"/ws?orchestrationProtocol={PROTOCOL_VERSION}&wsTicket={self._ticket()}"
            self._ws = _WebSocket(self.host, self.port, path, self.timeout)
        return self._ws

    def close(self):
        if self._ws is not None:
            self._ws.close()
            self._ws = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- RPC ----------------------------------------------------------------------------
    def _request(self, method, payload):
        ws = self._connect()
        self._next_id += 1
        rid = str(self._next_id)
        ws.send(json.dumps({"_tag": "Request", "id": rid, "tag": method, "payload": payload, "headers": []}))
        return ws, rid

    def _messages(self, ws, rid):
        deadline = time.monotonic() + self.timeout  # Pings arrive often, so the socket timeout alone never fires
        while True:
            if time.monotonic() > deadline:
                raise T3Error("T3 RPC response timed out", code="rpc_timeout")
            msg = json.loads(ws.recv())
            if not isinstance(msg, dict):
                raise T3Error("T3 returned an invalid RPC envelope", code="rpc_invalid_envelope")
            tag = msg.get("_tag")
            if tag == "Ping":
                ws.send(json.dumps({"_tag": "Pong"}))
                continue
            if msg.get("requestId") not in (None, rid):
                continue
            if tag in ("Defect", "ClientProtocolError"):
                raise T3Error("T3 reported an RPC protocol error", code="rpc_protocol", protocol_tag=tag)
            yield msg

    def call(self, method, payload):
        """Call an effect RPC and return its success value; raise T3Error on failure."""
        return self._response(method, payload, stream=False)

    def first_chunk(self, method, payload):
        """Open a stream RPC, return the values of its first chunk, then drop the connection."""
        return self._response(method, payload, stream=True)

    def _response(self, method, payload, *, stream):
        rid = None
        try:
            ws, rid = self._request(method, payload)
            for msg in self._messages(ws, rid):
                if stream and msg.get("_tag") == "Chunk":
                    return msg.get("values") or []
                if msg.get("_tag") == "Exit":
                    exit_ = msg.get("exit") or {}
                    if exit_.get("_tag") != "Success":
                        raise rpc_rejection(exit_.get("cause"))
                    if stream:
                        raise T3Error("T3 stream ended without data", code="stream_empty")
                    return exit_.get("value")
        except (OSError, ValueError, T3Error) as error:
            self.close()  # the socket may be half-read or dead; start clean next call
            if not isinstance(error, T3Error):
                code = ("rpc_timeout" if isinstance(error, TimeoutError) else
                        "rpc_invalid_json" if isinstance(error, ValueError) else "rpc_transport")
                error = T3Error("T3 RPC could not be completed", code=code, errno=getattr(error, "errno", None))
            error.details.update(rpc_method=method, request_id=rid, command_id=payload.get("commandId"))
            raise error from None
        finally:
            if stream:
                self.close()  # a stream keeps pushing; never reuse its socket

    # -- typed helpers ------------------------------------------------------------------
    def shell_snapshot(self):
        """Every thread's summary: status, lastErrorClass, usageLimitResetAt, modelSelection..."""
        values = self.first_chunk("orchestration.subscribeShell", {})
        for v in values:
            if isinstance(v, dict) and "snapshot" in v:
                return v["snapshot"]
        raise T3Error("T3 returned no shell snapshot", code="snapshot_missing",
                      rpc_method="orchestration.subscribeShell")

    def dispatch(self, command):
        command = dict(command)
        command.setdefault("commandId", f"t3-usage-failover:{uuid.uuid4()}")
        return self.call("orchestration.dispatchCommand", command)

    def thread_projection(self, thread_id):
        return self.call("orchestration.getThreadProjection", {"threadId": thread_id})


def rpc_rejection(cause):
    """Translate Effect causes into diagnostic codes without persisting server-supplied prose."""
    for entry in cause if isinstance(cause, list) else ():
        error = entry.get("error") if isinstance(entry, dict) else None
        if not isinstance(error, dict):
            continue
        tag = error.get("_tag")
        details = ({"t3_error_tag": tag} if isinstance(tag, str)
                   and re.fullmatch(r"OrchestrationV2[A-Za-z]{1,60}Error", tag) else {})
        messages = [error.get(field) for field in ("message", "detail")]
        if any(isinstance(msg, str) and SESSION_BUSY_ERROR in msg for msg in messages):
            return T3Error(SESSION_BUSY_ERROR, code="session_busy", **details)
        if any(isinstance(msg, str) and "does not belong" in msg for msg in messages):
            return T3Error("Provider session does not belong to the thread", code="session_not_owned", **details)
        if details:
            return T3Error("T3 rejected the RPC", code="rpc_rejected", **details)
    return T3Error("T3 rejected the RPC", code="rpc_rejected")
