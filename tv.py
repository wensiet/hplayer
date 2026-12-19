#!/usr/bin/env python3
"""Minimal LG webOS TV control (SSAP over WebSocket), stdlib only.

    python3 tv.py discover          find the TV on the LAN (SSDP)
    python3 tv.py pair              pair (accept the prompt on the TV); key saved to state/tv.json
    python3 tv.py open <url>        open a URL in the TV browser
    python3 tv.py toast <text>      show a notification on the TV
    python3 tv.py button <NAME>...  press remote buttons (HOME, BACK, ENTER, UP, INFO, ...)
    python3 tv.py info              software / system info
    python3 tv.py screenshot [file] capture the TV screen (default state/tv.jpg)
"""

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.parse

ROOT = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(ROOT, "state", "tv.json")

PERMISSIONS = [
    "LAUNCH", "LAUNCH_WEBAPP", "APP_TO_APP", "CLOSE", "TEST_OPEN", "TEST_PROTECTED",
    "CONTROL_AUDIO", "CONTROL_DISPLAY", "CONTROL_INPUT_JOYSTICK", "CONTROL_INPUT_MEDIA_RECORDING",
    "CONTROL_INPUT_MEDIA_PLAYBACK", "CONTROL_INPUT_TV", "CONTROL_POWER", "READ_APP_STATUS",
    "READ_CURRENT_CHANNEL", "READ_INPUT_DEVICE_LIST", "READ_NETWORK_STATE", "READ_RUNNING_APPS",
    "READ_TV_CHANNEL_LIST", "WRITE_NOTIFICATION_TOAST", "READ_POWER_STATE", "READ_COUNTRY_INFO",
    "READ_INSTALLED_APPS", "CONTROL_MOUSE_AND_KEYBOARD", "CONTROL_INPUT_TEXT",
]


def load_conf():
    try:
        with open(CONF, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_conf(conf):
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    with open(CONF, "w", encoding="utf-8") as f:
        json.dump(conf, f, indent=2)


def discover(timeout=3.0):
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\n"
           "ST: urn:lge-com:service:webos-second-screen:1\r\n\r\n").encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.settimeout(0.5)
    found = []
    try:
        for _ in range(2):
            s.sendto(msg, ("239.255.255.250", 1900))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            if b"webos-second-screen" in data and addr[0] not in found:
                found.append(addr[0])
    finally:
        s.close()
    return found


class WS:
    """Just enough of a WebSocket client for SSAP (text frames, client masking)."""

    def __init__(self, host, secure=True, timeout=10, port=None, path="/"):
        port = port or (3001 if secure else 3000)
        raw = socket.create_connection((host, port), timeout=timeout)
        if secure:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            # The TV only has a self-signed cert, so CA verification is impossible.
            # Instead we pin its certificate fingerprint on first use (see TV.connect).
            ctx.verify_mode = ssl.CERT_NONE
            raw = ctx.wrap_socket(raw, server_hostname=host)
            self.fingerprint = hashlib.sha256(raw.getpeercert(binary_form=True) or b"").hexdigest()
        else:
            self.fingerprint = None
        self.sock = raw
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n") % (path, host, port, key)
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise ConnectionError("handshake: connection closed")
            resp += chunk
        head, self.buf = resp.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError("handshake failed: " + head.split(b"\r\n")[0].decode(errors="replace"))

    def _recv_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text):
        data = text.encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126); hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127); hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        self.sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        msg = b""
        while True:
            b1, b2 = self._recv_exact(2)
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if b2 & 0x80 else None
            payload = self._recv_exact(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if op == 0x8:
                raise ConnectionError("closed by TV")
            if op == 0x9:  # ping -> pong
                self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                continue
            msg += payload
            if b1 & 0x80:
                return msg.decode(errors="replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class TV:
    def __init__(self, host=None, timeout=10):
        self.conf = load_conf()
        self.host = host or self.conf.get("ip")
        if not self.host:
            ips = discover()
            if not ips:
                raise RuntimeError("TV not found on the network")
            self.host = ips[0]
        self.timeout = timeout
        self.ws = None
        self.n = 0

    def connect(self, pair_wait=60):
        self.ws = WS(self.host, secure=True, timeout=self.timeout)
        pinned = self.conf.get("cert_sha256") if self.conf.get("ip") == self.host else None
        if pinned and pinned != self.ws.fingerprint:
            self.ws.close()
            raise RuntimeError("TV certificate changed (pinned %s..., got %s...). If the TV was reset, "
                               "delete state/tv.json and pair again." % (pinned[:12], self.ws.fingerprint[:12]))
        payload = {"forcePairing": False, "pairingType": "PROMPT",
                   "manifest": {"manifestVersion": 1, "appVersion": "1.0", "permissions": PERMISSIONS}}
        key = self.conf.get("client_key") if self.conf.get("ip") == self.host else None
        if key:
            payload["client-key"] = key
        self.ws.send(json.dumps({"type": "register", "id": "reg0", "payload": payload}))
        self.ws.sock.settimeout(pair_wait)
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("type") == "registered":
                new_key = msg.get("payload", {}).get("client-key")
                if new_key and (new_key != key or self.conf.get("ip") != self.host):
                    self.conf.update(ip=self.host, client_key=new_key, cert_sha256=self.ws.fingerprint)
                    save_conf(self.conf)
                self.ws.sock.settimeout(self.timeout)
                return self
            if msg.get("type") == "error":
                raise RuntimeError("register: %s" % msg.get("error"))
            # "response" with pairingType PROMPT -> waiting for the user to accept on the TV

    def request(self, uri, payload=None):
        self.n += 1
        rid = "r%d" % self.n
        self.ws.send(json.dumps({"type": "request", "id": rid, "uri": uri, "payload": payload or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") != rid:
                continue
            if msg.get("type") == "error":
                raise RuntimeError("%s: %s" % (uri, msg.get("error")))
            return msg.get("payload", {})

    def open_url(self, url):
        return self.request("ssap://system.launcher/open", {"target": url})

    def button(self, *names):
        """Press remote buttons (HOME, BACK, ENTER, UP, INFO, RED, ...) through the pointer input socket.
        To a web page these are real key presses, i.e. user actions (fullscreen is allowed)."""
        u = urllib.parse.urlparse(self.request("ssap://com.webos.service.networkinput/getPointerInputSocket")["socketPath"])
        ws = WS(u.hostname, secure=u.scheme == "wss", timeout=self.timeout, port=u.port, path=u.path)
        try:
            if ws.fingerprint and self.conf.get("cert_sha256") and ws.fingerprint != self.conf["cert_sha256"]:
                raise RuntimeError("TV certificate changed on the input socket")
            for n in names:
                ws.send("type:button\nname:%s\n\n" % n)
                time.sleep(0.15)
        finally:
            ws.close()

    def toast(self, text):
        return self.request("ssap://system.notifications/createToast", {"message": text})

    def screenshot(self, dest):
        """Capture the screen (webOS keeps the jpg on its own HTTPS server, same pinned cert)."""
        uri = self.request("ssap://tv/executeOneShot")["imageUri"]
        u = urllib.parse.urlparse(uri)
        raw = socket.create_connection((u.hostname, u.port or 443), timeout=self.timeout)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # self-signed: checked against the pinned fingerprint below
        s = ctx.wrap_socket(raw, server_hostname=u.hostname)
        fp = hashlib.sha256(s.getpeercert(binary_form=True) or b"").hexdigest()
        if self.conf.get("cert_sha256") and fp != self.conf["cert_sha256"]:
            s.close()
            raise RuntimeError("TV certificate does not match the pinned one")
        s.sendall(("GET %s HTTP/1.0\r\nHost: %s\r\nConnection: close\r\n\r\n" % (u.path, u.netloc)).encode())
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        s.close()
        head, body = data.split(b"\r\n\r\n", 1)
        with open(dest, "wb") as f:
            f.write(body)
        return dest

    def close(self):
        if self.ws:
            self.ws.close()


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    cmd = argv[0]
    if cmd == "discover":
        ips = discover()
        print("\n".join(ips) if ips else "not found")
        return 0 if ips else 1
    tv = TV()
    print("TV: %s%s" % (tv.host, "" if tv.conf.get("client_key") else "  (look at the TV and accept the prompt)"))
    tv.connect()
    try:
        if cmd == "pair":
            print("paired, key saved to", os.path.relpath(CONF, ROOT))
        elif cmd == "open":
            print(tv.open_url(argv[1]))
        elif cmd == "button":
            tv.button(*[a.upper() for a in argv[1:]])
        elif cmd == "toast":
            print(tv.toast(" ".join(argv[1:])))
        elif cmd == "screenshot":
            print(tv.screenshot(argv[1] if len(argv) > 1 else os.path.join(ROOT, "state", "tv.jpg")))
        elif cmd == "info":
            print(json.dumps(tv.request("ssap://com.webos.service.update/getCurrentSWInformation"), indent=2))
        else:
            print("unknown command"); return 1
    finally:
        tv.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
