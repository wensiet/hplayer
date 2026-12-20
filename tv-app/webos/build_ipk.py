#!/usr/bin/env python3
"""Build the hplayer LG webOS app (an .ipk), Python standard library only: no ares-cli, no node.

    python3 tv-app/webos/build_ipk.py http://<mac-ip>:8080/ [out.ipk]

An IPK is an `ar` archive of three members: debian-binary ("2.0\\n"), control.tar.gz (the package's
control file) and data.tar.gz (the app under usr/palm/applications/<id>/ and its packageinfo.json
under usr/palm/packages/<id>/), the layout ares-package makes.
"""

import io
import json
import os
import sys
import tarfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ("appinfo.json", "index.html", "icon.png", "largeIcon.png")


def appinfo():
    with open(os.path.join(HERE, "appinfo.json"), encoding="utf-8") as f:
        return json.load(f)


def _tar_gz(entries):
    """entries: [(path, bytes or None for a directory)] -> a .tar.gz owned by root, like ares makes."""
    buf = io.BytesIO()
    now = int(time.time())
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        for path, data in entries:
            ti = tarfile.TarInfo(path)
            ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = now, 0, 0, "root", "root"
            if data is None:
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(ti)
            else:
                ti.size, ti.mode = len(data), 0o644
                tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _ar(members):
    """members: [(name, bytes)] -> a common ar archive (what opkg on the TV reads)."""
    out = [b"!<arch>\n"]
    now = int(time.time())
    for name, data in members:
        out.append(("%-16s%-12d%-6d%-6d%-8o%-10d`\n" % (name, now, 0, 0, 0o100644, len(data))).encode())
        out.append(data + (b"\n" if len(data) % 2 else b""))
    return b"".join(out)


def build(url, out=None):
    """The .ipk bytes with `url` baked in as the page to open; written to `out` when given."""
    info = appinfo()
    app_id, version = info["id"], info["version"]
    files = {}
    for name in FILES:
        with open(os.path.join(HERE, name), "rb") as f:
            files[name] = f.read()
    files["index.html"] = files["index.html"].replace(b"HPLAYER_URL", url.replace("&", "&amp;").replace('"', "&quot;").encode())
    pkginfo = json.dumps({"app": app_id, "id": app_id, "loc_name": info["title"], "package_format_version": 2,
                          "vendor": info["vendor"], "version": version}, indent=2).encode()
    app_dir = "./usr/palm/applications/%s/" % app_id
    pkg_dir = "./usr/palm/packages/%s/" % app_id
    data = [("./", None), ("./usr/", None), ("./usr/palm/", None), ("./usr/palm/applications/", None),
            (app_dir, None)] + [(app_dir + n, files[n]) for n in FILES] + [
            ("./usr/palm/packages/", None), (pkg_dir, None), (pkg_dir + "packageinfo.json", pkginfo)]
    size = sum(len(b) for _, b in data if b)
    control = ("Package: %s\nVersion: %s\nSection: misc\nPriority: optional\nArchitecture: all\n"
               "Installed-Size: %d\nMaintainer: hplayer\nDescription: %s\n"
               "webOS-Package-Format-Version: 2\nwebOS-Packager-Version: x.y.x\n"
               % (app_id, version, (size + 1023) // 1024, info["title"])).encode()
    ipk = _ar([("debian-binary", b"2.0\n"),
               ("control.tar.gz", _tar_gz([("./", None), ("./control", control)])),
               ("data.tar.gz", _tar_gz(data))])
    if out:
        with open(out, "wb") as f:
            f.write(ipk)
    return ipk


def default_out():
    info = appinfo()
    return os.path.join(HERE, "%s_%s_all.ipk" % (info["id"], info["version"]))


if __name__ == "__main__":
    if len(sys.argv) < 2 or not sys.argv[1].startswith(("http://", "https://")):
        print(__doc__.strip())
        sys.exit(1)
    path = sys.argv[2] if len(sys.argv) > 2 else default_out()
    build(sys.argv[1], path)
    print("built", path)
