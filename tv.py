#!/usr/bin/env python3
"""Control the TV from the Mac, stdlib only.

One interface (class TV), one connector per brand:

    LG       webOS: SSAP over WebSocket, port 3001
    Samsung  Tizen: the "remote control" channel over WebSocket, port 8002

    python3 tv.py discover          find TVs on the LAN (SSDP)
    python3 tv.py pair [ip]         pair (accept the prompt on the TV); key saved to state/tv.json
    python3 tv.py open <url>        open a URL in the TV browser
    python3 tv.py on                turn the TV on (Wake-on-LAN) or light its screen
    python3 tv.py info              what the TV says about itself
    python3 tv.py button <NAME>...  press remote buttons (HOME, BACK, ENTER, UP, INFO, ...) (LG)
    python3 tv.py toast <text>      show a notification on the TV (LG)
    python3 tv.py screenshot [file] capture the TV screen (LG, default state/tv.jpg)
    python3 tv.py install-app <url> [passphrase]
                                    build the hplayer webOS app for <url> and install it (LG, Developer Mode;
                                    the passphrase from the Developer Mode app is needed the first time)
    python3 tv.py devmode           extend the LG Developer Mode session (it ends after 50 h otherwise)
"""

import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(ROOT, "state", "tv.json")   # {kind, ip, key, cert_sha256, macs} of the paired TV


def load_conf():
    try:
        with open(CONF, encoding="utf-8") as f:
            conf = json.load(f)
    except (OSError, ValueError):
        return {}
    if "client_key" in conf:   # a file from before there were connectors: an LG
        conf["key"] = conf.pop("client_key")
    if conf.get("ip"):
        conf.setdefault("kind", "lg")
    return conf


def save_conf(conf):
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    tmp = CONF + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(conf, f, indent=2)   # holds the pairing key: readable by the owner only
    os.replace(tmp, CONF)


def wol(macs, ip=None):
    """Wake-on-LAN magic packets (to the broadcast and to the TV's last IP, ports 9 and 7). The TV must
    have 'Turn on via Wi-Fi' / 'Mobile TV On' enabled, else it ignores them when off."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        for mac in macs:
            raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
            pkt = b"\xff" * 6 + raw * 16
            targets = ["255.255.255.255"] + ([ip.rsplit(".", 1)[0] + ".255", ip] if ip else [])
            for t in targets:
                for port in (9, 7):
                    try:
                        s.sendto(pkt, (t, port))
                    except OSError:
                        pass
    finally:
        s.close()


def reachable(host, port, timeout=1.0):
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def cert_at(host, port, timeout=3):
    """The sha256 of the TLS certificate the device at host:port shows (what is pinned on pairing)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE   # self-signed: the caller compares the fingerprint
    with socket.create_connection((host, port), timeout=timeout) as raw, ctx.wrap_socket(raw) as s:
        return hashlib.sha256(s.getpeercert(binary_form=True) or b"").hexdigest()


class WS:
    """Just enough of a WebSocket client (text frames, client masking) for both TVs."""

    def __init__(self, host, port, path="/", timeout=10, secure=True):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.fingerprint = None
        if secure:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            # TVs only have a self-signed cert, so CA verification is impossible.
            # Instead its fingerprint is pinned on first use (see TV.connect).
            ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(self.sock, server_hostname=host)
            self.fingerprint = hashlib.sha256(self.sock.getpeercert(binary_form=True) or b"").hexdigest()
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

    def send(self, obj):
        self.send_text(json.dumps(obj))

    def send_text(self, text):
        self._frame(0x1, text.encode())

    def _frame(self, op, data):
        hdr = bytearray([0x80 | op])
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

    def recv(self, deadline=None):
        """The next JSON message. socket.timeout after `deadline`: a TV that only pings never trips
        the socket's own timeout."""
        msg = b""
        while True:
            if deadline and time.time() > deadline:
                raise socket.timeout("no answer from the TV")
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
            if op == 0x9:  # ping -> pong with the same payload (a Samsung TV hangs up on any other)
                self._frame(0xA, payload)
                continue
            msg += payload
            if b1 & 0x80:
                return json.loads(msg.decode(errors="replace"))

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- the interface

class TV:
    """What hplayer needs from a TV: connect() (pairing on first use), power_on(), open_url(),
    browser_in_front(), close().

    A connector sets `kind`, `name`, `ssdp_st` and `port` and implements claims(), _register(),
    open_url() and browser_in_front(). The address, the pairing key, the pinned certificate and the
    MACs for Wake-on-LAN (state/tv.json) are handled here, the same way for every brand.
    What only some TVs can do is named in `features`: "button" (button() presses remote keys,
    click_page() clicks the pointer on the page),
    "apps" (watch_apps() yields the app in front whenever it changes, close_app() closes one).
    To add a brand: subclass and list it in KINDS."""

    kind = name = ssdp_st = ""
    port = 0
    features = ()
    wake_hint = ""   # where the TV's "wake over the network" switch is

    @staticmethod
    def claims(reply):
        """Is this (lowercased) SSDP reply from one of our TVs?"""
        raise NotImplementedError

    def __init__(self, host, timeout=10):
        self.host, self.timeout, self.ws = host, timeout, None
        conf = load_conf()
        self.conf = conf if conf.get("ip") == host and conf.get("kind") == self.kind else {}
        self.key = self.conf.get("key")

    @property
    def path(self):
        return "/"

    def reachable(self, timeout=1.0):
        return reachable(self.host, self.port, timeout)

    def relocate(self):
        """The paired TV does not answer at its saved address: look for it on the network, the router may
        have given it a new one. Only the TV with the pinned certificate counts. True: found and saved."""
        pinned = self.conf.get("cert_sha256")
        if not pinned:
            return False
        try:
            hits = discover()
        except OSError:
            return False
        for kind, ip in hits:
            if kind != self.kind or ip == self.host:
                continue
            try:
                ws = WS(ip, self.port, timeout=3)   # no key sent: we do not know yet whose TV this is
            except OSError:
                continue
            ws.close()
            if ws.fingerprint == pinned:
                print("hplayer: the TV moved from %s to %s" % (self.host, ip))
                self.host = self.conf["ip"] = ip
                save_conf(self.conf)
                return True
        return False

    def connect(self, pair_wait=60):
        try:
            self.ws = WS(self.host, self.port, self.path, timeout=self.timeout)
        except OSError:
            if not self.relocate():
                raise
            self.ws = WS(self.host, self.port, self.path, timeout=self.timeout)
        pinned = self.conf.get("cert_sha256")
        if pinned and pinned != self.ws.fingerprint:
            self.close()
            raise RuntimeError("TV certificate changed (pinned %s..., got %s...). If the TV was reset, "
                               "delete state/tv.json and pair again." % (pinned[:12], self.ws.fingerprint[:12]))
        self.ws.sock.settimeout(pair_wait)   # a new device: the user has to accept a prompt on the TV
        try:
            key = self._register() or self.key
        except socket.timeout:
            self.close()
            raise RuntimeError("no answer from the TV: accept the prompt on its screen and try again")
        self.ws.sock.settimeout(self.timeout)
        if key != self.key or not self.conf:
            self.key = key
            self.conf.update(kind=self.kind, ip=self.host, key=key, cert_sha256=self.ws.fingerprint)
            save_conf(self.conf)
        if not self.conf.get("macs"):   # for Wake-on-LAN: can only be learned while the TV is on
            try:
                macs = [m for m in self._macs() if m]
            except (RuntimeError, OSError, ValueError):
                macs = []
            if macs:
                self.conf["macs"] = macs
                save_conf(self.conf)
        return self

    def _register(self):
        """Introduce ourselves with self.key (None: not paired yet). Returns the key the TV gave us."""
        raise NotImplementedError

    def _macs(self):
        return []

    def _screen(self):
        """Called on a TV that answers: "on", "screen" (the screen was dark, lit now), "saver" (dark, and
        only a key press lights it: see wake_screen()) or "standby" (answers, but has to be woken like a TV
        that is off)."""
        return "on"

    def power_on(self, wait=30):
        """Make sure the TV is on with the screen lit: wake it over the LAN if it is off, light the
        screen if it is in 'screen off' mode. Returns what was done: "on", "woke" or "screen"."""
        if self.reachable() or self.relocate():
            self.connect(pair_wait=5)
            state = self._screen()
            if state != "standby":
                return state
            self.close()
        macs = self.conf.get("macs")
        if not macs:
            raise RuntimeError("TV is off and its MAC address is unknown: turn it on once with the remote "
                               "and run any ./hplayer tv command")
        deadline = time.time() + wait
        while time.time() < deadline:
            self._wake(macs)
            if self.reachable(timeout=2) or self.relocate():
                # An open port is not "on": a TV in standby keeps its network up (and its port open) for a
                # while. Only the TV itself saying it is on counts.
                time.sleep(3)   # the TV's service is up a moment after the port opens
                try:
                    self.connect(pair_wait=5)
                except (OSError, RuntimeError):
                    continue
                if self._screen() != "standby":
                    return "woke"
                self.close()
        raise RuntimeError("TV did not wake up in %d s. Is waking over the network enabled on the TV? %s"
                           % (wait, self.wake_hint))

    def _wake(self, macs):
        """One attempt to turn the TV on from standby or off; power_on() repeats it until the TV is on."""
        wol(macs, self.host)

    def open_url(self, url):
        """Show `url` on the TV: in our own app when it is installed (then `in_app` is set), else in
        the browser. False: the browser or app is up, but it could not be given the URL."""
        raise NotImplementedError

    in_app = False   # did the last open_url() use our app (fullscreen already, no pointer click needed)

    def browser_in_front(self):
        """Is the TV's browser, or our app, what the viewer sees right now?"""
        raise NotImplementedError

    def info(self):
        raise NotImplementedError

    def _unsupported(self, *_args):
        raise RuntimeError("a %s TV can't do this" % self.name)

    button = watch_apps = close_app = toast = screenshot = _unsupported

    def close(self):
        if self.ws:
            self.ws.close()
            self.ws = None   # "if not self.ws: connect()" must not take a closed socket for a live one


# --------------------------------------------------------------------------- LG (webOS)

LG_PERMISSIONS = [
    "LAUNCH", "LAUNCH_WEBAPP", "APP_TO_APP", "CLOSE", "TEST_OPEN", "TEST_PROTECTED",
    "CONTROL_AUDIO", "CONTROL_DISPLAY", "CONTROL_INPUT_JOYSTICK", "CONTROL_INPUT_MEDIA_RECORDING",
    "CONTROL_INPUT_MEDIA_PLAYBACK", "CONTROL_INPUT_TV", "CONTROL_POWER", "READ_APP_STATUS",
    "READ_CURRENT_CHANNEL", "READ_INPUT_DEVICE_LIST", "READ_NETWORK_STATE", "READ_RUNNING_APPS",
    "READ_TV_CHANNEL_LIST", "WRITE_NOTIFICATION_TOAST", "READ_POWER_STATE", "READ_COUNTRY_INFO",
    "READ_INSTALLED_APPS", "CONTROL_MOUSE_AND_KEYBOARD", "CONTROL_INPUT_TEXT",
]
LG_BROWSER = "com.webos.app.browser"
LG_APP = "com.hplayer.app"   # our own webOS app (tv-app/webos/), when it is installed on the TV


class LG(TV):
    kind, name, port = "lg", "LG", 3001
    ssdp_st = "urn:lge-com:service:webos-second-screen:1"
    features = ("button", "apps")
    wake_hint = ("'Turn on via Wi-Fi': Settings > General > Devices > TV Management "
                 "(older webOS: Settings > General > External Devices)")

    @staticmethod
    def claims(reply):
        return "webos-second-screen" in reply

    def _register(self):
        payload = {"forcePairing": False, "pairingType": "PROMPT",
                   "manifest": {"manifestVersion": 1, "appVersion": "1.0", "permissions": LG_PERMISSIONS}}
        if self.key:
            payload["client-key"] = self.key
        self.ws.send({"type": "register", "id": "reg0", "payload": payload})
        while True:
            msg = self.ws.recv()
            if msg.get("type") == "registered":
                return msg.get("payload", {}).get("client-key")
            if msg.get("type") == "error":
                raise RuntimeError("register: %s" % msg.get("error"))
            # "response" with pairingType PROMPT -> waiting for the user to accept on the TV

    n = 0

    def request(self, uri, payload=None):
        self.n += 1
        rid = "r%d" % self.n
        self.ws.send({"type": "request", "id": rid, "uri": uri, "payload": payload or {}})
        while True:
            msg = self.ws.recv()
            if msg.get("id") != rid:
                continue
            if msg.get("type") == "error":
                raise RuntimeError("%s: %s" % (uri, msg.get("error")))
            return msg.get("payload", {})

    def subscribe(self, uri, payload=None):
        """Yield every payload the TV pushes for a subscription (e.g. foreground app changes). Blocks
        between events with no traffic at all; ends with ConnectionError when the TV goes away."""
        self.n += 1
        rid = "s%d" % self.n
        self.ws.send({"type": "subscribe", "id": rid, "uri": uri, "payload": payload or {}})
        sock = self.ws.sock
        sock.settimeout(None)
        # a TV switched off just vanishes: let the OS probe the idle connection (one tiny packet per
        # 30 s, no wakeups for us) so recv() fails within ~1 min instead of hanging forever
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for opt, val in (("TCP_KEEPALIVE", 30), ("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, opt):
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
                except OSError:
                    pass
        while True:
            msg = self.ws.recv()
            if msg.get("id") != rid:
                continue
            if msg.get("type") == "error":
                raise RuntimeError("%s: %s" % (uri, msg.get("error")))
            yield msg.get("payload", {})

    def _macs(self):
        info = self.request("ssap://com.webos.service.connectionmanager/getinfo")
        return [(info.get(k) or {}).get("macAddress") for k in ("wifiInfo", "wiredInfo")]

    def _screen(self):
        try:
            state = self.request("ssap://com.webos.service.tvpower/power/getPowerState").get("state")
        except RuntimeError:
            state = "Active"
        if state in ("Screen Off", "Screen Saver"):
            try:
                self.request("ssap://com.webos.service.tvpower/power/turnOnScreen", {"standbyMode": "active"})
                return "screen"
            except RuntimeError:   # 401 on a screensaver turned power saving ("press any button"): a key wakes it
                return "saver"
        return "on" if state == "Active" else "standby"   # "Active Standby" etc.

    def app_installed(self, app=LG_APP):
        points = self.request("ssap://com.webos.applicationManager/listLaunchPoints").get("launchPoints") or []
        return any(p.get("id") == app for p in points)

    def launch_app(self, app, params=None):
        return self.request("ssap://system.launcher/launch", {"id": app, "params": params or {}})

    def open_url(self, url):
        """Our app when it is installed: in the browser the remote's arrows move the pointer and never
        reach the page, in an app they arrive as keys (see docs/architecture.md). Else the browser."""
        self.in_app = self.app_installed()
        if self.in_app:
            self.launch_app(LG_APP, {"url": url})
        else:
            self.request("ssap://system.launcher/open", {"target": url})
        return True

    def foreground_app(self):
        return self.request("ssap://com.webos.applicationManager/getForegroundAppInfo").get("appId")

    def browser_in_front(self):
        return self.foreground_app() in (LG_BROWSER, LG_APP)

    def watch_apps(self):
        for event in self.subscribe("ssap://com.webos.applicationManager/getForegroundAppInfo"):
            yield event.get("appId")

    def close_app(self, app):
        return self.request("ssap://system.launcher/close", {"id": app})

    def button(self, *names):
        """Press remote buttons (HOME, BACK, ENTER, UP, INFO, RED, ...) through the pointer input socket.
        To a web page these are real key presses, i.e. user actions (fullscreen is allowed).
        Careful: they go to whatever is on screen. On webOS's own screens ENTER accepts dialogs
        (a firmware update prompt, for one), so check browser_in_front() (the browser or our app) first."""
        u = urllib.parse.urlparse(self.request("ssap://com.webos.service.networkinput/getPointerInputSocket")["socketPath"])
        ws = WS(u.hostname, u.port or (3001 if u.scheme == "wss" else 3000), u.path,
                timeout=self.timeout, secure=u.scheme == "wss")
        try:
            if ws.fingerprint and self.conf.get("cert_sha256") and ws.fingerprint != self.conf["cert_sha256"]:
                raise RuntimeError("TV certificate changed on the input socket")
            for n in names:
                ws.send_text("type:button\nname:%s\n\n" % n)
                time.sleep(0.15)
        finally:
            ws.close()

    def click_page(self):
        """Click the Magic Remote pointer on the page (near the bottom-right corner).
        Unlike OK this always reaches the page: when the browser reloads a tab that is already open,
        keyboard focus stays on the browser's own bar and OK goes there (seen live), but a click lands
        on the page, gives it focus and counts as a user action. Same caution as button()."""
        u = urllib.parse.urlparse(self.request("ssap://com.webos.service.networkinput/getPointerInputSocket")["socketPath"])
        ws = WS(u.hostname, u.port or (3001 if u.scheme == "wss" else 3000), u.path,
                timeout=self.timeout, secure=u.scheme == "wss")
        try:
            if ws.fingerprint and self.conf.get("cert_sha256") and ws.fingerprint != self.conf["cert_sha256"]:
                raise RuntimeError("TV certificate changed on the input socket")
            # Moves are relative and the pointer stays where it was, so first pin it into the
            # bottom-right corner (it stops at the edges), then step back onto the page. Just moving
            # "up-right" piled up over several calls and parked it on the browser's top bar.
            for _ in range(10):
                ws.send_text("type:move\ndx:400\ndy:400\ndown:0\n\n")
                time.sleep(0.03)
            ws.send_text("type:move\ndx:-160\ndy:-160\ndown:0\n\n")
            time.sleep(0.3)
            ws.send_text("type:click\n\n")
            time.sleep(0.2)
        finally:
            ws.close()

    def info(self):
        return self.request("ssap://com.webos.service.update/getCurrentSWInformation")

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


# --------------------------------------------------------------------------- LG Developer Mode

# Installing our own app needs the TV's Developer Mode (the LG app of that name, signed in with a free LG
# developer account). It runs an SSH server (port 9922, user "prisoner") and, while "Key Server" is
# on, hands out its private key at :9991/webos_rsa, encrypted with the passphrase the app shows.
DEV_KEY = os.path.join(ROOT, "state", "webos_rsa")            # that key, decrypted (owner-only)
DEV_HOSTS = os.path.join(ROOT, "state", "webos_known_hosts")
DEV_PORT = 9922


def dev_key(ip, passphrase=None):
    """The Developer Mode key: fetched from the TV and decrypted the first time (needs the passphrase)."""
    if os.path.exists(DEV_KEY):
        return DEV_KEY
    if not passphrase:
        raise RuntimeError("first time: turn on Key Server in the TV's Developer Mode app and give the "
                           "passphrase it shows (./hplayer tv install-app <passphrase>)")
    try:
        with urllib.request.urlopen("http://%s:9991/webos_rsa" % ip, timeout=10) as r:
            pem = r.read()
    except OSError as e:
        raise RuntimeError("could not get the key from the TV (is Key Server on in Developer Mode?): %s" % e)
    os.makedirs(os.path.dirname(DEV_KEY), exist_ok=True)
    tmp = DEV_KEY + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(pem)
    # ssh cannot be given a passphrase non-interactively: store the key decrypted, readable by us only
    r = subprocess.run(["ssh-keygen", "-p", "-P", passphrase, "-N", "", "-f", tmp], capture_output=True, text=True)
    if r.returncode != 0:
        os.remove(tmp)
        raise RuntimeError("wrong passphrase? ssh-keygen: %s" % (r.stderr or r.stdout).strip())
    os.replace(tmp, DEV_KEY)
    return DEV_KEY


def dev_ssh_args(ip):
    # the TV's dropbear knows only ssh-rsa, which today's OpenSSH turns off by default
    return ["ssh", "-i", DEV_KEY, "-p", str(DEV_PORT), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + DEV_HOSTS,
            "-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa", "prisoner@" + ip]


def dev_ssh(ip, cmd, data=None, timeout=60):
    r = subprocess.run(dev_ssh_args(ip) + [cmd], input=data, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("ssh to the TV: %s" % (r.stderr or r.stdout).decode(errors="replace").strip())
    return r.stdout.decode(errors="replace")


def dev_check(ip):
    if not reachable(ip, DEV_PORT, timeout=3):
        raise RuntimeError("Developer Mode is off on the TV (port %d closed): open the Developer Mode app, "
                           "sign in, turn Dev Mode Status on (the TV restarts)" % DEV_PORT)


def install_app(ip, ipk, passphrase=None, wait=120):
    """Install the .ipk bytes on the TV through Developer Mode, as ares-install does."""
    dev_check(ip)
    dev_key(ip, passphrase)
    dest = "/media/developer/temp/hplayer.ipk"
    dev_ssh(ip, "mkdir -p /media/developer/temp && cat > " + dest, data=ipk)
    p = subprocess.Popen(dev_ssh_args(ip) + [
        "luna-send-pub -i -f luna://com.webos.appInstallService/dev/install "
        "'{\"id\":\"com.ares.defaultName\",\"ipkUrl\":\"%s\",\"subscribe\":true}'" % dest],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)   # -i ends when its stdin does:
                                                                                     # keep it open until the answer
    out, result, deadline = b"", None, time.time() + wait
    try:
        os.set_blocking(p.stdout.fileno(), False)
        while result is None and time.time() < deadline:
            time.sleep(0.5)
            done = p.poll() is not None   # read once more after it ended: its last words are the answer
            out += p.stdout.read() or b""
            # the service streams its progress; it ends with "installed" or a failure
            for m in re.finditer(rb'"(?:state|statusValue)"\s*:\s*"?([^",}]+)', out):
                v = m.group(1).decode().lower()
                if v == "installed":
                    result = True
                elif "fail" in v or "error" in v:
                    result = False
            if re.search(rb'"returnValue"\s*:\s*false', out):
                result = False
            if done:
                break
    finally:
        p.kill()
        try:
            dev_ssh(ip, "rm -f " + dest)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            pass
    if not result:
        raise RuntimeError("install failed or timed out; the TV said:\n" + out.decode(errors="replace")[-2000:])
    return True


DEVMODE_RESET = "https://developer.lge.com/secure/ResetDevModeSession.dev?sessionToken="


def extend_devmode(ip):
    """Developer Mode turns itself off (and our app goes) 50 h after the last extension; this extends it
    with the session token the TV keeps. Returns LG's answer."""
    dev_check(ip)
    if not os.path.exists(DEV_KEY):
        raise RuntimeError("no Developer Mode key yet: run ./hplayer tv install-app <passphrase> once")
    token = dev_ssh(ip, "cat /var/luna/preferences/devmode_enabled").strip()
    if not re.match(r"^[A-Za-z0-9._-]+$", token):
        raise RuntimeError("unexpected session token on the TV: %r" % token[:40])
    with urllib.request.urlopen(DEVMODE_RESET + token, timeout=20) as r:
        return r.read().decode(errors="replace").strip()


# --------------------------------------------------------------------------- Samsung (Tizen)

SAMSUNG_APP = "htPlayerHm.hplayer"   # our own wrapper app (tv-app/), when it is installed on the TV
SAMSUNG_BROWSERS = ("org.tizen.browser", "3202010022079")   # built into older TVs / the "Browser" app of newer ones


class Samsung(TV):
    kind, name, port = "samsung", "Samsung", 8002
    ssdp_st = "urn:dial-multiscreen-org:service:dial:1"   # DIAL: other brands answer it too, see claims()
    wake_hint = "'Power On with Mobile' in the TV's network settings"

    @staticmethod
    def claims(reply):
        return "dial-multiscreen" in reply and bool(re.search(r"^server:.*samsung", reply, re.M))

    @property
    def path(self):
        # the token goes into the URL; without one the TV asks the user to allow "hplayer"
        q = {"name": base64.b64encode(b"hplayer").decode()}
        if self.key:
            q["token"] = self.key
        return "/api/v2/channels/samsung.remote.control?" + urllib.parse.urlencode(q)

    def _register(self):
        while True:   # the TV speaks first
            msg = self.ws.recv()
            event = msg.get("event")
            if event == "ms.channel.connect":
                return (msg.get("data") or {}).get("token")
            if event in ("ms.channel.unauthorized", "ms.channel.timeOut"):
                raise RuntimeError("the TV refused the connection (%s): allow \"hplayer\" in its "
                                   "Device Connection Manager and try again" % event)

    def _rest(self, path, method="GET"):
        """The TV's plain-HTTP API (no pairing needed): parsed JSON, or None on 404."""
        req = urllib.request.Request("http://%s:8001/api/v2/%s" % (self.host, path),
                                     data=b"" if method == "POST" else None, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def _macs(self):
        return [self.info().get("wifiMac")]

    def _screen(self):
        # In standby the TV still answers for a while (and stays reachable with "Power On with Mobile"),
        # and says so; the base class would take any answer for "on".
        return "on" if (self.info().get("PowerState") or "on") == "on" else "standby"

    def _wake(self, macs):
        """Wake-on-LAN, and, while the TV still answers in standby, its remote's power key: the one way
        a dozing Samsung takes. Pressed once per power_on(): a second press would turn it off again."""
        wol(macs, self.host)
        if self._pressed or not self.reachable(timeout=1):
            return
        self._pressed = True
        try:
            if not self.ws:
                self.connect(pair_wait=5)
            self.ws.send({"method": "ms.remote.control", "params": {
                "Cmd": "Click", "DataOfCmd": "KEY_POWER", "Option": "false", "TypeOfRemote": "SendRemoteKey"}})
        except (OSError, RuntimeError) as e:
            print("hplayer: could not press the TV's power key:", e)
        finally:
            self.close()

    _pressed = False

    def open_url(self, url):
        """Older TVs take the URL with the launch message. Newer ones (seen on a 2023 CU7 series) ignore
        that message and can only bring their browser up, on its home page or the page it was left
        on: returns False then, and the hplayer page has to be the browser's home page.
        The wrapper app from tv-app/, when installed, is started instead of the browser: it opens
        the player page by itself (False as well: it takes no URL either)."""
        self.in_app = self._rest("applications/" + SAMSUNG_APP, "POST") is not None
        if self.in_app:
            return False
        self.ws.send({"method": "ms.channel.emit", "params": {"event": "ed.apps.launch", "to": "host", "data": {
            "appId": SAMSUNG_BROWSERS[0], "action_type": "NATIVE_LAUNCH", "metaTag": url}}})
        try:
            deadline = time.time() + 3
            while True:
                msg = self.ws.recv(deadline)
                if msg.get("event") == "ed.apps.launch":
                    return True
                if msg.get("event") == "ms.error":
                    break
        except socket.timeout:
            pass
        for app in SAMSUNG_BROWSERS:
            if self._rest("applications/" + app, "POST") is not None:
                return False
        raise RuntimeError("no browser app on the TV")

    def browser_in_front(self):
        return any((self._rest("applications/" + app) or {}).get("visible") for app in (SAMSUNG_APP,) + SAMSUNG_BROWSERS)

    def info(self):
        return (self._rest("") or {}).get("device", {})


# --------------------------------------------------------------------------- finding the TV

KINDS = {c.kind: c for c in (LG, Samsung)}


def paired_at(addr, ask=True):
    """Is it the paired TV that has this address? Not the address alone: the router may have given the TV's old
    one to a phone. So the device there has to show, now, the certificate pinned when the TV was paired.
    Anything unclear is a no. ask=False: by the address only, for what is merely shown."""
    conf = load_conf()
    if not (conf.get("key") and conf.get("cert_sha256") and conf.get("kind") in KINDS) or addr != conf.get("ip"):
        return False
    if not ask:
        return True
    try:
        same = cert_at(addr, KINDS[conf["kind"]].port) == conf["cert_sha256"]
    except OSError as e:
        print("hplayer: %s has the TV's address but does not answer like it (%s)" % (addr, e))
        return False
    if not same:
        print("hplayer: %s has the TV's address but not its certificate. If the TV was reset, pair it again" % addr)
    return same


def discover(timeout=3.0):
    """[(kind, ip)] of the TVs on the LAN: an SSDP search for every connector's service."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.settimeout(0.5)
    found = []
    try:
        for cls in list(KINDS.values()) * 2:
            s.sendto(("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\n"
                      "ST: %s\r\n\r\n" % cls.ssdp_st).encode(), ("239.255.255.250", 1900))
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            reply = data.decode("latin-1").lower()
            for cls in KINDS.values():
                if cls.claims(reply) and (cls.kind, addr[0]) not in found:
                    found.append((cls.kind, addr[0]))
    finally:
        s.close()
    return found


def find(host=None, timeout=10):
    """The TV to talk to: the paired one, else the first one on the network (or the one at `host`)."""
    conf = load_conf()
    if conf.get("ip") and host in (None, conf["ip"]):
        return KINDS[conf["kind"]](conf["ip"], timeout)
    hit = next(((kind, ip) for kind, ip in discover() if host in (None, ip)), None)
    if not hit:
        raise RuntimeError("TV not found on the network")
    return KINDS[hit[0]](hit[1], timeout)


def dev_main(cmd, args):
    conf = load_conf()
    if conf.get("kind") != "lg" or not conf.get("ip"):
        print("error: no paired LG TV (python3 tv.py pair)")
        return 1
    ip = conf["ip"]
    try:
        if cmd == "devmode":
            print(extend_devmode(ip))
            return 0
        if not args or not args[0].startswith(("http://", "https://")):
            print("usage: tv.py install-app <server url> [passphrase]")
            return 1
        sys.path.insert(0, os.path.join(ROOT, "tv-app", "webos"))
        import build_ipk
        ipk = build_ipk.build(args[0])
        print("built the app for %s, installing on %s ..." % (args[0], ip))
        install_app(ip, ipk, args[1] if len(args) > 1 else None)
        print("installed: \"hplayer\" is in the TV's apps; ./hplayer tv and \"On TV\" open it from now on")
        try:
            print("Developer Mode session extended:", extend_devmode(ip))
        except Exception as e:   # not fatal: the server extends it daily
            print("could not extend the Developer Mode session:", e)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print("error:", e)
        return 1
    return 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    cmd = argv[0]
    if cmd == "discover":
        tvs = discover()
        print("\n".join("%s %s" % (KINDS[kind].name, ip) for kind, ip in tvs) if tvs else "not found")
        return 0 if tvs else 1
    if cmd not in ("pair", "open", "on", "info", "button", "toast", "screenshot", "install-app", "devmode"):
        print("unknown command")
        return 1
    if cmd in ("install-app", "devmode"):
        return dev_main(cmd, argv[1:])
    try:
        tv = find(argv[1] if cmd == "pair" and len(argv) > 1 else None)
        if cmd == "on":
            try:
                state = tv.power_on()
                if state == "saver" and "button" in tv.features:
                    tv.button("BLUE")   # by hand, the user asked for it: the screen only lights on a key
                print({"on": "already on", "woke": "woke up", "screen": "screen turned on",
                       "saver": "screen turned on (a key press)" if "button" in tv.features else
                       "the screen is dark and lights on a key press only"}[state])
            finally:
                tv.close()
            return 0
        print("TV: %s %s%s" % (tv.name, tv.host, "" if tv.key else "  (look at the TV and accept the prompt)"))
        if cmd == "open":
            tv.power_on()          # off: wake it first
        else:
            tv.connect()
        try:
            if cmd == "pair":
                print("paired, key saved to", os.path.relpath(CONF, ROOT))
            elif cmd == "open":
                print("opened" if tv.open_url(argv[1]) else "the TV browser is up, but this TV does not take a URL: "
                      "make %s its home page (once, with the TV remote)" % argv[1])
            elif cmd == "info":
                print(json.dumps(tv.info(), indent=2, ensure_ascii=False))
            elif cmd == "button":
                tv.button(*[a.upper() for a in argv[1:]])
            elif cmd == "toast":
                print(tv.toast(" ".join(argv[1:])))
            elif cmd == "screenshot":
                print(tv.screenshot(argv[1] if len(argv) > 1 else os.path.join(ROOT, "state", "tv.jpg")))
        finally:
            tv.close()
    except (OSError, RuntimeError) as e:
        print("error:", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
