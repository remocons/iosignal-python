"""Builds the board package for the web setup page: web/pkg/*.mpy + web/pkg/manifest.json (not in git).

    python3 tools/build_web_pkg.py          # needs mpy-cross (brew micropython)

Plain bytecode (no -march): the same files load on ESP32, ESP32-C3, ESP32-S3 and others with the same .mpy
version, since no module uses native code. tools/deploy_web.sh runs this before copying web/.

ESP8266 (2026-12-03): also web/pkg/esp8266.romfs, a ROMFS image of lib/iosignal/ (the same .mpy files, __init__
compiled too, without ascon_fast and x25519, which that chip cannot run) and lib/iosignal/pkg.json. The setup page
writes it to the ROMFS partition of the official ESP8266_GENERIC-FLASH_2M_ROMFS firmware; the code then runs from
flash and leaves the heap free (a /lib install does not fit). Built with mpremote's ROMFS writer (.venv).
"""

import hashlib
import json
import re
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SRC = os.path.join(ROOT, "src", "iosignal")
OUT = os.path.join(ROOT, "web", "pkg")
MODULES = ["mbp", "protocol", "ascon", "ascon_fast", "boho", "cong", "replproto", "replpoll", "board", "mdevice", "x25519"]
# Board helpers only the web package carries (not in the public package.json / mip list). Empty since the
# Remocon8266 apps moved back into their examples (2026-12-03: the ESP8266 firmware has room for them in main.py).
WEB_MODULES = []

# Shipped as .py: ascon_fast holds viper code, which a plain-bytecode .mpy cannot carry for every board CPU.
SOURCE_MODULES = ["ascon_fast"]
# Not in the ESP8266 image: no room for viper code there (ascon falls back to Python) and no 3-arg pow (stage 1).
ROMFS_SKIP = ["ascon_fast", "x25519"]
ROMFS_INIT = '"""IOSignal for MicroPython boards: import iosignal.board (it loads the rest)."""\n'
ROMFS_NAME = "esp8266.romfs"


def make_romfs(src_dir: str) -> bytes:
    """mpremote's ROMFS writer, from this Python or the repository's .venv."""
    try:
        from mpremote.romfs import make_romfs as make
    except ImportError:
        venv = os.path.join(ROOT, ".venv", "bin", "python")
        if not os.path.exists(venv):
            raise SystemExit("mpremote is needed for the ESP8266 image: .venv/bin/pip install mpremote")
        code = ("import sys, contextlib, io\nfrom mpremote.romfs import make_romfs\n"
                "with contextlib.redirect_stdout(io.StringIO()):\n    img = make_romfs(sys.argv[1], mpy_cross=False)\n"
                "sys.stdout.buffer.write(img)")
        return subprocess.run([venv, "-c", code, src_dir], capture_output=True, check=True).stdout
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        return make(src_dir, mpy_cross=False)


def build_romfs(manifest, names) -> dict:
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        lib = os.path.join(tmp, "lib", "iosignal")
        os.makedirs(lib)
        # A bare __init__: every name a module uses takes a place in MicroPython's interned-name table, and on an
        # ESP8266 the relay app comes near the 620 its first pools hold (the next pool needs ~4 kB in one piece,
        # which the heap lacks with the link up, 2026-12-03). Board code imports the modules it uses.
        init = os.path.join(tmp, "__init__.py")
        with open(init, "w") as f:
            f.write(ROMFS_INIT)
        subprocess.run(["mpy-cross", "-o", os.path.join(lib, "__init__.mpy"), init], check=True)
        count = 1
        for name in names:
            if name.endswith(".mpy") and name[:-4] not in ROMFS_SKIP:
                shutil.copy(os.path.join(OUT, name), os.path.join(lib, name))
                count += 1
        with open(os.path.join(lib, "pkg.json"), "w") as f:
            json.dump({"id": manifest["id"], "built": manifest["built"], "romfs": True}, f)
        image = make_romfs(tmp)
    with open(os.path.join(OUT, ROMFS_NAME), "wb") as f:
        f.write(image)
    return {"name": ROMFS_NAME, "size": len(image), "sha256": hashlib.sha256(image).hexdigest(), "modules": count}


def main() -> int:
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT)
    version = subprocess.run(["mpy-cross", "--version"], capture_output=True, text=True, check=True).stdout.strip()
    with open(os.path.join(ROOT, "pyproject.toml")) as f:
        package = re.search(r'^version = "([^"]+)"', f.read(), re.M).group(1)
    files = []
    shutil.copy(os.path.join(SRC, "__init__.py"), os.path.join(OUT, "__init__.py"))
    names = ["__init__.py"]
    for m in MODULES + WEB_MODULES:
        if m in SOURCE_MODULES:  # viper code: compiled on the board for its own CPU, so shipped as source
            shutil.copy(os.path.join(SRC, m + ".py"), os.path.join(OUT, m + ".py"))
            names.append(m + ".py")
            continue
        subprocess.run(["mpy-cross", "-s", "iosignal/%s.py" % m, "-o", os.path.join(OUT, m + ".mpy"),
                        os.path.join(SRC, m + ".py")], check=True)
        names.append(m + ".mpy")
    whole = hashlib.sha256()
    for name in names:
        with open(os.path.join(OUT, name), "rb") as f:
            data = f.read()
        if name.endswith(".mpy") and (data[0:1] != b"M" or data[2] & 0xFC):
            raise SystemExit("%s: not a plain bytecode .mpy" % name)
        files.append({"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        whole.update(name.encode() + b"\0" + data)
    whole.update(b"romfs __init__\0" + ROMFS_INIT.encode())
    with open(os.path.join(OUT, names[1]), "rb") as f:
        mpy = f.read()[1]
    manifest = {
        "id": whole.hexdigest()[:16],
        "package": package,
        # Boho 3 (Ascon): a login works only with IOSignal servers of this version or newer.
        "server": "10.0.0",
        "built": time.strftime("%Y-%m-%d"),
        "mpy": mpy,
        "firmware": "1.23",
        "compiler": version,
        "files": files,
    }
    manifest["romfs"] = build_romfs(manifest, names)
    with open(os.path.join(OUT, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    print("web/pkg: %d files, %d bytes, id %s, .mpy v%d; %s %d bytes" % (
        len(files), sum(x["size"] for x in files), manifest["id"], mpy, ROMFS_NAME, manifest["romfs"]["size"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
