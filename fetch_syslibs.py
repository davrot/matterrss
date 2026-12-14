#!/usr/bin/env python3
"""Fetch Chromium runtime .so files into a local sysroot without root.

Used by install.sh when we cannot run `playwright install-deps` (no root).
Works on any Ubuntu/Debian host (container or bare metal): the host's suite
(codename) and archive mirror are resolved from /etc/os-release and the
system's apt sources — override with the RSS2MM_SUITE / RSS2MM_MIRROR
environment variables. Finds the .deb providing each missing library and
extracts it into .sysroot/ (consumed via LD_LIBRARY_PATH).
"""
from __future__ import annotations

import gzip
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SYSROOT = ROOT / ".sysroot"
DEBDIR = ROOT / ".debs"


# --- host detection -------------------------------------------------------

def _os_release() -> dict[str, str]:
    try:
        txt = Path("/etc/os-release").read_text(errors="ignore")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in txt.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _dpkg_arch() -> str:
    """Debian architecture of this host (amd64, arm64, ...)."""
    try:
        r = subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True, check=True)
        return r.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        import platform
        return {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())


ARCH = _dpkg_arch()
_MULTIARCH = {
    "amd64": "x86_64-linux-gnu",
    "arm64": "aarch64-linux-gnu",
    "i386": "i386-linux-gnu",
    "armhf": "arm-linux-gnueabihf",
    "armel": "arm-linux-gnueabi",
    "ppc64el": "powerpc64le-linux-gnu",
    "ppc64": "ppc64-linux-gnu",
    "s390x": "s390x-linux-gnu",
}
# multiarch tuple of this host's libraries, e.g. x86_64-linux-gnu
LIBDIR = _MULTIARCH.get(ARCH, f"{ARCH}-linux-gnu")
SYSROOT_LIB = SYSROOT / "usr" / "lib" / LIBDIR


def _source_texts() -> list[str]:
    import glob as _glob
    files = ["/etc/apt/sources.list",
             *sorted(_glob.glob("/etc/apt/sources.list.d/*.sources")),
             *sorted(_glob.glob("/etc/apt/sources.list.d/*.list"))]
    out = []
    for f in files:
        p = Path(f)
        if p.is_file():
            out.append(p.read_text(errors="ignore"))
    return out


def _apt_uris() -> list[str]:
    """URIs declared by the system's apt sources (deb822 and legacy format)."""
    uris: list[str] = []
    for text in _source_texts():
        uris += re.findall(r"^URIs:\s*(\S+)", text, re.M)
        uris += re.findall(r"^(?:deb|deb-src)\s+(?:\[[^\]]*\]\s+)?(https?://\S+)", text, re.M)
    return uris


_OFFICIAL_ARCHIVES = ("archive.ubuntu.com", "security.ubuntu.com", "deb.debian.org", "ftp.debian.org")


def archive() -> str:
    """Base URL of the .deb archive: $RSS2MM_MIRROR, else the system's own
    official mirror if configured, else a distro default."""
    env = os.environ.get("RSS2MM_MIRROR")
    if env:
        return env.rstrip("/")
    uris = _apt_uris()
    for host in _OFFICIAL_ARCHIVES:
        for u in uris:
            if host in u:
                return u.rstrip("/")
    rel = _os_release()
    ids = f"{rel.get('ID', '')} {rel.get('ID_LIKE', '')}"
    if "ubuntu" in ids:  # before debian: ubuntu's ID_LIKE contains debian
        return "http://archive.ubuntu.com/ubuntu"
    if "debian" in ids:
        return "http://deb.debian.org/debian"
    raise SystemExit("could not determine the package archive; set RSS2MM_MIRROR=<url>")


# missing .so -> candidate package names (newest naming first)
SO_TO_PKGS = {
    "libX11.so.6": ["libx11-6"],
    "libXcomposite.so.1": ["libxcomposite1"],
    "libXdamage.so.1": ["libxdamage1"],
    "libXext.so.6": ["libxext6"],
    "libXfixes.so.3": ["libxfixes3"],
    "libXrandr.so.2": ["libxrandr2"],
    "libasound.so.2": ["libasound2t64", "libasound2"],
    "libatk-1.0.so.0": ["libatk1.0-0t64", "libatk1.0-0"],
    "libatk-bridge-2.0.so.0": ["libatk-bridge2.0-0t64", "libatk-bridge2.0-0"],
    "libatspi.so.0": ["libatspi2.0-0t64", "libatspi2.0-0"],
    "libdbus-1.so.3": ["libdbus-1-3"],
    "libgbm.so.1": ["libgbm1"],
    "libgio-2.0.so.0": ["libglib2.0-0t64", "libglib2.0-0"],
    "libglib-2.0.so.0": ["libglib2.0-0t64", "libglib2.0-0"],
    "libgobject-2.0.so.0": ["libglib2.0-0t64", "libglib2.0-0"],
    "libnspr4.so": ["libnspr4"],
    "libnss3.so": ["libnss3"],
    "libnssutil3.so": ["libnss3"],
    "libsmime3.so": ["libnss3"],
    "libssl3.so": ["libnss3"],
    "libplc4.so": ["libnspr4"],
    "libplds4.so": ["libnspr4"],
    "libxcb.so.1": ["libxcb1"],
    "libxcb-render.so.0": ["libxcb-render0"],
    "libxcb-shm.so.0": ["libxcb-shm0"],
    "libxkbcommon.so.0": ["libxkbcommon0"],
    "libpango-1.0.so.0": ["libpango-1.0-0"],
    "libpangocairo-1.0.so.0": ["libpangocairo-1.0-0"],
    "libcairo.so.2": ["libcairo2"],
    "libcups.so.2": ["libcups2t64", "libcups2"],
    "libexpat.so.1": ["libexpat1"],
    "libXRes.so.1": ["libxres1"],
    "libXau.so.6": ["libxau6"],
    "libXdmcp.so.6": ["libxdmcp6"],
    "libXi.so.6": ["libxi6"],
    "libXrender.so.1": ["libxrender1"],
    "libdrm.so.2": ["libdrm2"],
    "libXfixes.so.3": ["libxfixes3"],
}


def suite() -> str:
    """Ubuntu/Debian suite (codename) of the host, e.g. resolute/jammy/trixie.
    Override with $RSS2MM_SUITE."""
    env = os.environ.get("RSS2MM_SUITE")
    if env:
        return env
    rel = _os_release()
    for k in ("UBUNTU_CODENAME", "VERSION_CODENAME", "CODENAME"):
        if rel.get(k):
            return rel[k]
    raise SystemExit("could not determine the suite (codename); set RSS2MM_SUITE=<codename>")


def index_packages(suite: str) -> dict[str, str]:
    """package name -> filename (relative under /pool/) from main+universe."""
    base = archive()
    pkgs: dict[str, str] = {}
    for comp in ("main", "universe"):
        url = f"{base}/dists/{suite}/{comp}/binary-{ARCH}/Packages.gz"
        print(f"  index: {url}")
        try:
            data = urllib.request.urlopen(url, timeout=60).read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue  # e.g. Debian has no 'universe'
            raise
        text = gzip.decompress(data).decode("utf-8", "replace")
        for entry in re.split(r"\n\n", text):
            m = re.search(r"^Package: (\S+)", entry, re.M)
            f = re.search(r"^Filename: (\S+)", entry, re.M)
            if m and f:
                pkgs.setdefault(m.group(1), f.group(1))
    return pkgs


def chromium_bins() -> list[Path]:
    """ELF executables under .pwbrowsers (playwright's layout varies by
    version: chrome-linux vs chrome-linux64, plus the headless shell)."""
    broot = ROOT / ".pwbrowsers"
    bins = []
    for p in sorted(broot.glob("*/*/*")):
        if not p.is_file() or p.name.endswith(".so"):
            continue
        try:
            with p.open("rb") as fh:
                if fh.read(4) == b"\x7fELF":
                    bins.append(p)
        except OSError:
            pass
    return bins


def missing_sos(extra_libs: str | None) -> set[str]:
    out: set[str] = set()
    env = dict(os.environ)
    libpath = ":".join(filter(None, [str(SYSROOT_LIB), str(SYSROOT / "lib" / LIBDIR), extra_libs]))
    if libpath:
        env["LD_LIBRARY_PATH"] = libpath
    for b in chromium_bins():
        r = subprocess.run(["ldd", str(b)], capture_output=True, text=True, env=env)
        for line in r.stdout.splitlines():
            m = re.match(r"\s+(\S+\.so[^ ]*)\s+=>\s+not found", line)
            if m:
                out.add(m.group(1))
    return out


def extract_deb(deb: Path) -> None:
    subprocess.run(["dpkg-deb", "-x", str(deb), str(SYSROOT)], check=True)


def setup_fonts(idx: dict[str, str]) -> None:
    """fontconfig + one font family; write a sysroot-local fonts.conf and cache."""
    import shutil
    base = archive()
    for pkg in ("libfontconfig1", "fontconfig", "fonts-dejavu-core"):
        if pkg not in idx:
            print(f"  !! package {pkg} not in index — fonts may not work")
            return
        fn = idx[pkg]
        deb = DEBDIR / fn.rsplit("/", 1)[-1]
        if not deb.exists():
            print(f"  download: {base}/{fn}")
            deb.write_bytes(urllib.request.urlopen(f"{base}/{fn}", timeout=120).read())
        extract_deb(deb)
    # minimal fonts.conf pointing at the sysroot
    conf = SYSROOT / "etc" / "fonts" / "fonts.conf"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(f"""<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir>{SYSROOT}/usr/share/fonts</dir>
  <dir>{SYSROOT}/usr/local/share/fonts</dir>
  <cachedir>{SYSROOT}/var/cache/fontconfig</cachedir>
  <config>
    <include ignore_missing="yes">{SYSROOT}/etc/fonts/conf.d</include>
  </config>
</fontconfig>
""")
    (SYSROOT / "var" / "cache" / "fontconfig").mkdir(parents=True, exist_ok=True)
    fccache = next(SYSROOT.glob("usr/bin/fc-cache"), None)
    env = dict(os.environ, LD_LIBRARY_PATH=str(SYSROOT_LIB),
               FONTCONFIG_FILE=str(conf))
    if fccache:
        subprocess.run([str(fccache), "-f"], env=env, capture_output=True)
        print("  fontconfig cache built")


def deb_contains(deb: Path, so: str) -> bool:
    r = subprocess.run(["dpkg-deb", "-c", str(deb)], capture_output=True, text=True)
    # path or symlink target appearing as a path element, e.g. .../libX11.so.6
    return any(("/" + so) in line for line in r.stdout.splitlines())


def system_has_fonts() -> bool:
    """True if the host already provides fontconfig + at least one font."""
    import shutil
    if not shutil.which("fc-list"):
        return False
    try:
        r = subprocess.run(["fc-list", ":"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and bool(r.stdout.strip())


def main() -> int:
    need = missing_sos(None)
    fonts_ok = system_has_fonts()
    if not need and fonts_ok:
        print("host already provides all chromium libraries and fonts — nothing to fetch")
        return 0
    SYSROOT.mkdir(exist_ok=True)
    DEBDIR.mkdir(exist_ok=True)
    base = archive()
    idx = index_packages(suite())
    if fonts_ok:
        print("host already provides fontconfig + fonts — no font staging needed")
    else:
        setup_fonts(idx)  # idempotent: ensures fontconfig+fonts are present
    need = missing_sos(None)
    if not need:
        print("no missing libraries")
        return 0
    print("missing:", ", ".join(sorted(need)))

    done: set[str] = set()
    for so in sorted(need):
        cands = SO_TO_PKGS.get(so, [])
        pkg = next((c for c in cands if c in idx), None)
        if pkg is None:
            print(f"  !! no known package in index for {so} (tried {cands})")
            continue
        if pkg in done:
            continue
        fn = idx[pkg]
        url = f"{base}/{fn}"
        deb = DEBDIR / fn.rsplit("/", 1)[-1]
        if not deb.exists():
            print(f"  download: {url}")
            deb.write_bytes(urllib.request.urlopen(url, timeout=120).read())
        if not deb_contains(deb, so):
            print(f"  !! {pkg} does not ship {so}")
            continue
        extract_deb(deb)
        done.add(pkg)
        print(f"  extracted: {pkg}  (ships {so})")

    still = missing_sos(None)
    if still:
        print("STILL MISSING:", ", ".join(sorted(still)))
        return 1
    print("all chromium libraries satisfied via", SYSROOT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
