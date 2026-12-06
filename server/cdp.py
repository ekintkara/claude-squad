#!/usr/bin/env python3
"""Minimal Chrome DevTools Protocol client over a stdlib WebSocket (text frames only, loopback only)."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import urllib.request
from urllib.parse import urlparse


class CDPError(RuntimeError):
    pass


def list_targets(port: int, timeout: float = 3.0) -> list[dict]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=timeout) as r:
        return json.loads(r.read())


class CDP:
    def __init__(self, ws_url: str, timeout: float = 15.0):
        u = urlparse(ws_url)
        if u.hostname not in ("127.0.0.1", "localhost"):
            raise CDPError("CDP is only allowed on loopback")
        try:
            self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        except OSError as e:
            raise CDPError(f"cannot connect to DevTools: {e}") from e
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CDPError("websocket handshake failed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise CDPError("websocket upgrade refused")
        self._buf = head.split(b"\r\n\r\n", 1)[1]
        self._id = 0

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise CDPError("connection closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send(self, text: str):
        self._send_frame(0x1, text.encode())

    def _send_frame(self, opcode: int, data: bytes):
        hdr = bytearray([0x80 | opcode])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(bytes(hdr) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _recv(self) -> str:
        msg = b""
        while True:
            b1, b2 = self._recv_exact(2)
            op, ln = b1 & 0x0F, b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_exact(8))[0]
            payload = self._recv_exact(ln)
            if op == 0x8:
                raise CDPError("connection closed by peer")
            if op == 0x9:  # ping: answer with pong
                self._send_frame(0xA, payload)
                continue
            if op == 0xA:  # pong: ignore
                continue
            msg += payload
            if b1 & 0x80:
                return msg.decode()

    def call(self, method: str, params: dict | None = None) -> dict:
        try:
            return self._call(method, params)
        except OSError as e:  # timeouts / resets surface as CDPError so callers have one exception to handle
            raise CDPError(f"{method}: {e}") from e

    def _call(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        mid = self._id
        self._send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            m = json.loads(self._recv())
            if m.get("id") == mid:
                if "error" in m:
                    raise CDPError(f"{method}: {m['error']}")
                return m.get("result", {})

    def evaluate(self, expression: str, await_promise: bool = True):
        r = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": await_promise})
        if "exceptionDetails" in r:
            raise CDPError(str(r["exceptionDetails"].get("exception", {}).get("description") or r["exceptionDetails"]))
        return r.get("result", {}).get("value")

    def click(self, selector: str) -> None:
        """Real mouse click at the element centre (Radix tabs/menus ignore synthetic element.click())."""
        pos = self.evaluate(
            "(()=>{const e=document.querySelector(%s);if(!e)return null;e.scrollIntoView({block:'center'});"
            "const r=e.getBoundingClientRect();return [r.left+r.width/2,r.top+r.height/2]})()" % json.dumps(selector))
        if not pos:
            raise CDPError(f"element not found: {selector}")
        x, y = pos
        for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1,
                                                    **({"buttons": 1} if typ == "mousePressed" else {})})

    def key(self, key: str) -> None:
        for typ in ("keyDown", "keyUp"):
            self.call("Input.dispatchKeyEvent", {"type": typ, "key": key})

    def click_text(self, selector: str, text: str) -> None:
        """Real mouse click on the first element matching `selector` whose trimmed text equals `text`."""
        pos = self.evaluate(
            "((sel,txt)=>{const e=[...document.querySelectorAll(sel)].find(x=>x.innerText.trim()===txt);if(!e)return null;"
            "const r=e.getBoundingClientRect();return [r.left+r.width/2,r.top+r.height/2]})(%s,%s)" % (json.dumps(selector), json.dumps(text)))
        if not pos:
            raise CDPError(f"no element matching {selector} with text {text!r}")
        x, y = pos
        for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1,
                                                    **({"buttons": 1} if typ == "mousePressed" else {})})
