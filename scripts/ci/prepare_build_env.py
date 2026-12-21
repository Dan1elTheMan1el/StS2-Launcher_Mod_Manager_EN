#!/usr/bin/env python3
"""
prepare_build_env.py — populate every build-time binary the repo doesn't track.

Replaces the manual `req_files/` + scripts/setup-deps.sh dance so the build can
run on a clean GitHub Actions runner (or a fresh local clone).

Where each piece comes from
---------------------------
PUBLIC (downloaded automatically):
  * Upstream release APK (iunius612/StS2-Launcher_Mod_Manager, same version tag
    as android/gradle.properties, falling back to the latest release):
      - lib/arm64-v8a/*.so      custom Godot engine, FMOD 2.03 runtime, patched
                                libGodotFmod, Spine, Mono runtime, stubs
      - assets/dotnet_bcl/*.dll BCL + 0Harmony + GodotSharp + MonoMod
  * Godot 4.5.1 mono export templates (.tpz). Only android_source.zip is pulled
    out of the 1.2 GB archive with HTTP range requests (~tens of MB):
      - godot-lib.template_{release,debug}.aar
      - gradle wrapper jar, default res/ (icons, strings)
  * Mono Android crypto JAR from the godotengine/godot repo at the same tag.
  * bootstrap.pck is regenerated from scripts/make-bootstrap-pck.py.

PRIVATE (must be supplied in --private-dir; never committed to this repo):
  * sts2.dll   — the game's main assembly (compile-time reference only; it is
                 NOT packaged into the APK, the phone downloads the game itself)
  * fmod.jar   — FMOD Studio API Java glue (proprietary FMOD SDK file; its
                 org.fmod.* classes are required at runtime by libfmod.so)
  Optional overrides in the same dir (used instead of the upstream APK copies):
  * libfmod.so, libfmodstudio.so, libGodotFmod.android.template_release.arm64.so
  * sts2.pdb, sts2.deps.json

Usage:
  python3 scripts/ci/prepare_build_env.py --private-dir ../sts2-build-private
  python3 scripts/ci/prepare_build_env.py --private-dir P --upstream-apk path/or/url.apk
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ANDROID = ROOT / "android"
UPSTREAM_REPO = os.environ.get("UPSTREAM_REPO", "iunius612/StS2-Launcher_Mod_Manager")
GODOT_VERSION = os.environ.get("GODOT_VERSION", "4.5.1")
GODOT_TPZ_URL = (
    "https://github.com/godotengine/godot/releases/download/"
    "{v}-stable/Godot_v{v}-stable_mono_export_templates.tpz"
)
CRYPTO_JAR_URL = (
    "https://raw.githubusercontent.com/godotengine/godot/{v}-stable/"
    "modules/mono/thirdparty/libSystem.Security.Cryptography.Native.Android.jar"
)
# Engine .so goes inside the AAR; libc++_shared ships inside the AAR too.
SKIP_SO = {"libgodot_android.so", "libc++_shared.so"}
# Known-good FMOD 2.03.13 runtime (see android/libs/README.md, issue #78).
FMOD_2_03_13_MD5 = "678ca6c0f92d956c3b62e08b34634a0a"

UA = {"User-Agent": "sts2-ci-prepare/1.0"}


def log(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def gh_headers() -> dict:
    h = dict(UA)
    h["Accept"] = "application/vnd.github+json"
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def http_get(url: str, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def download(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    log(f"Downloading {url}")
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, length=1 << 20)
    tmp.replace(dest)
    return dest


class HttpRangeFile(io.RawIOBase):
    """Seekable read-only file over HTTP Range requests (enough for zipfile)."""

    def __init__(self, url: str):
        # Resolve redirects once so every range hits the final CDN URL.
        req = urllib.request.Request(url, method="HEAD", headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r:
            self.url = r.geturl()
            self.size = int(r.headers["Content-Length"])
        self.pos = 0

    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.pos

    def seek(self, off, whence=0):
        self.pos = {0: off, 1: self.pos + off, 2: self.size + off}[whence]
        return self.pos

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        if n == 0 or self.pos >= self.size:
            return b""
        end = min(self.pos + n, self.size) - 1
        req = urllib.request.Request(
            self.url, headers={**UA, "Range": f"bytes={self.pos}-{end}"}
        )
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    data = r.read()
                break
            except Exception as e:  # transient CDN hiccups
                if attempt == 4:
                    raise
                log(f"  range retry ({e})")
        self.pos += len(data)
        return data

    def readinto(self, b):
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)


# ---------------------------------------------------------------- inputs
def read_version() -> str:
    for line in (ANDROID / "gradle.properties").read_text().splitlines():
        if line.startswith("export_version_name="):
            return line.split("=", 1)[1].strip()
    fail("export_version_name not found in android/gradle.properties")


def resolve_upstream_apk(arg: str | None, version: str, cache: Path) -> Path:
    if arg and Path(arg).is_file():
        return Path(arg)
    if arg and arg.startswith("http"):
        return download(arg, cache / Path(arg).name)

    def asset_from(release: dict) -> tuple[str, str] | None:
        for a in release.get("assets", []):
            if a["name"].endswith(".apk") and "debug" not in a["name"].lower():
                return a["name"], a["browser_download_url"]
        return None

    # Fast path: upstream names assets StS2Launcher-v<ver>.apk under tag v<ver>.
    name = f"StS2Launcher-v{version}.apk"
    dest = cache / f"upstream-{name}"
    if dest.is_file():
        log(f"Using cached {dest.name}")
        return dest
    try:
        download(
            f"https://github.com/{UPSTREAM_REPO}/releases/download/v{version}/{name}",
            dest,
        )
        log(f"Upstream release v{version} matches this source version")
        return dest
    except Exception as e:
        log(f"  direct download failed ({e}); asking the releases API")

    api = f"https://api.github.com/repos/{UPSTREAM_REPO}/releases"
    found = None
    for tag in (f"v{version}", version):
        try:
            rel = json.loads(http_get(f"{api}/tags/{tag}", gh_headers()))
            found = asset_from(rel)
            if found:
                log(f"Upstream release {tag} matches this source version")
                break
        except Exception:
            pass
    if not found:
        rel = json.loads(http_get(f"{api}/latest", gh_headers()))
        found = asset_from(rel)
        if not found:
            fail(f"No APK asset found on {UPSTREAM_REPO} releases")
        print(
            f"::warning::No upstream release for v{version}; harvesting natives "
            f"from latest upstream {rel['tag_name']} instead."
        )
    name, url = found
    dest = cache / f"upstream-{name}"
    if dest.is_file():
        log(f"Using cached {dest.name}")
        return dest
    return download(url, dest)


def get_android_source_zip(cache: Path) -> Path:
    dest = cache / f"godot-{GODOT_VERSION}-mono-android_source.zip"
    if dest.is_file():
        log(f"Using cached {dest.name}")
        return dest
    url = GODOT_TPZ_URL.format(v=GODOT_VERSION)
    log(f"Range-fetching templates/android_source.zip out of {url}")
    with zipfile.ZipFile(io.BufferedReader(HttpRangeFile(url), 1 << 20)) as tpz:
        info = tpz.getinfo("templates/android_source.zip")
        log(f"  {info.file_size / 1e6:.1f} MB")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tpz.open(info) as src, open(dest.with_suffix(".part"), "wb") as f:
            shutil.copyfileobj(src, f, length=1 << 20)
    dest.with_suffix(".part").replace(dest)
    return dest


# ---------------------------------------------------------------- steps
def overlay_template(src_zip: Path) -> None:
    """Fill in Godot template files the repo doesn't track (icons, gradle
    wrapper jar, etc.) without touching anything the repo does track."""
    added = 0
    with zipfile.ZipFile(src_zip) as z:
        for info in z.infolist():
            name = info.filename
            if info.is_dir():
                continue
            top = name.split("/", 1)[0]
            # Our own Java sources and native libs replace the template's.
            if top in ("src", "libs"):
                continue
            dest = ANDROID / name
            if dest.exists():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(z.read(info))
            if name in ("gradlew",) or name.endswith(".sh"):
                dest.chmod(0o755)
            added += 1
    (ANDROID / "gradlew").chmod(0o755)
    log(f"Template overlay: added {added} untracked template files")


def patch_aar(aar_bytes: bytes, engine_so: bytes) -> bytes:
    out = io.BytesIO()
    entry = "jni/arm64-v8a/libgodot_android.so"
    with zipfile.ZipFile(io.BytesIO(aar_bytes)) as src, zipfile.ZipFile(
        out, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.infolist():
            if item.filename == entry:
                continue
            dst.writestr(item, src.read(item.filename))
        dst.writestr(entry, engine_so)
    return out.getvalue()


ADAPTIVE_ICON_XML = """<?xml version="1.0" encoding="utf-8"?>
<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">
    <background android:drawable="@mipmap/icon_background"/>
    <foreground android:drawable="@mipmap/icon_foreground"/>
</adaptive-icon>
"""


def install_icons(apk: Path) -> None:
    """The Godot editor generates res/mipmap*/icon*.png at export time, so
    they're neither in the repo nor in android_source.zip. Pull the same
    icons back out of the upstream APK (needs androguard for the resource
    table). Skipped for any file that already exists locally."""
    if (ANDROID / "res/mipmap/icon.png").exists():
        log("Icons already present, leaving them alone")
        return
    try:
        from loguru import logger  # androguard's logger is very chatty

        logger.remove()
    except ImportError:
        pass
    try:
        from androguard.core.apk import APK
    except ImportError:
        fail("androguard is required to extract icons: pip install androguard")

    a = APK(str(apk))
    res = a.get_android_resources()
    pkg = res.get_packages_names()[0]
    n = 0
    for name in ("icon", "icon_background", "icon_foreground", "icon_monochrome"):
        try:
            rid = res.get_res_id_by_key(pkg, "mipmap", name)
        except Exception:
            continue
        for cfg, path in res.get_resolved_res_configs(rid):
            if not str(path).endswith(".png"):
                continue
            q = cfg.get_qualifier()
            folder = "mipmap" + (f"-{q}" if q else "")
            dest = ANDROID / "res" / folder / f"{name}.png"
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(a.get_file(path))
                n += 1
    xml = ANDROID / "res/mipmap-anydpi-v26/icon.xml"
    if not xml.exists():
        xml.parent.mkdir(parents=True, exist_ok=True)
        xml.write_text(ADAPTIVE_ICON_XML)
    log(f"Icons: extracted {n} mipmap PNGs from upstream APK")


def install_from_apk(apk: Path, src_zip: Path) -> None:
    bcl = ANDROID / "assets" / "dotnet_bcl"
    bcl.mkdir(parents=True, exist_ok=True)
    libs = {v: ANDROID / "libs" / v / "arm64-v8a" for v in ("release", "debug")}
    for d in libs.values():
        d.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(apk) as z:
        names = z.namelist()
        n_dll = n_so = 0
        for n in names:
            if n.startswith("assets/dotnet_bcl/") and n.endswith(".dll"):
                (bcl / Path(n).name).write_bytes(z.read(n))
                n_dll += 1
            elif n.startswith("lib/arm64-v8a/") and n.endswith(".so"):
                base = Path(n).name
                if base in SKIP_SO:
                    continue
                data = z.read(n)
                for d in libs.values():
                    (d / base).write_bytes(data)
                n_so += 1
        if "lib/arm64-v8a/libgodot_android.so" not in names:
            fail("upstream APK has no libgodot_android.so")
        engine_so = z.read("lib/arm64-v8a/libgodot_android.so")
    log(f"From upstream APK: {n_dll} BCL dlls, {n_so} native libs")

    with zipfile.ZipFile(src_zip) as z:
        for variant in ("release", "debug"):
            entry = f"libs/{variant}/godot-lib.template_{variant}.aar"
            try:
                aar = z.read(entry)
            except KeyError:
                if variant == "release":
                    fail(f"{entry} missing from android_source.zip")
                continue
            out = ANDROID / "libs" / variant / Path(entry).name
            out.write_bytes(patch_aar(aar, engine_so))
            log(f"AAR {out.name}: patched with custom libgodot_android.so")

    # Compile-time references for src/STS2Mobile/STS2Mobile.csproj
    pub = ROOT / "upstream/godot-export/.godot/mono/publish/arm64"
    pub.mkdir(parents=True, exist_ok=True)
    for dll in ("0Harmony.dll", "GodotSharp.dll"):
        shutil.copy2(bcl / dll, pub / dll)


def install_private(private: Path) -> None:
    if not private or not private.is_dir():
        fail(
            f"Private deps dir not found: {private}\n"
            "It must contain sts2.dll and fmod.jar — see docs/CI_BUILD.md."
        )
    pub = ROOT / "upstream/godot-export/.godot/mono/publish/arm64"
    sts2 = private / "sts2.dll"
    if not sts2.is_file():
        fail(f"{sts2} missing (game assembly, compile-time reference)")
    shutil.copy2(sts2, pub / "sts2.dll")
    for extra in ("sts2.pdb", "sts2.deps.json"):
        if (private / extra).is_file():
            shutil.copy2(private / extra, pub / extra)

    jar = private / "fmod.jar"
    if not jar.is_file():
        fail(f"{jar} missing (FMOD SDK: api/core/lib/fmod.jar)")
    for v in ("release", "debug"):
        shutil.copy2(jar, ANDROID / "libs" / v / "fmod.jar")

    overrides = {
        "libfmod.so": ["libfmod.so"],
        "libfmodstudio.so": ["libfmodstudio.so"],
        "libGodotFmod.android.template_release.arm64.so": [
            "libGodotFmod.android.template_release.arm64.so",
            "libGodotFmod.android.template_debug.arm64.so",
        ],
    }
    for src_name, targets in overrides.items():
        src = private / src_name
        if src.is_file():
            for v in ("release", "debug"):
                for t in targets:
                    shutil.copy2(src, ANDROID / "libs" / v / "arm64-v8a" / t)
            log(f"Private override: {src_name}")
    log("Private deps installed (sts2.dll, fmod.jar)")


def install_crypto_jar(cache: Path) -> None:
    dest = ROOT / "vendor/godot/modules/mono/thirdparty"
    dest = dest / "libSystem.Security.Cryptography.Native.Android.jar"
    if dest.is_file():
        return
    cached = cache / f"crypto-{GODOT_VERSION}.jar"
    if not cached.is_file():
        download(CRYPTO_JAR_URL.format(v=GODOT_VERSION), cached)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cached, dest)


# The tracked android/gradlew launches the wrapper with `java -jar`, which needs
# a wrapper jar that has a Main-Class (Gradle >= 8.13). Godot's template ships
# an older one, so pin a known-good jar (sha256 = Gradle's published checksum).
WRAPPER_JAR_URL = "https://raw.githubusercontent.com/gradle/gradle/v8.14.3/gradle/wrapper/gradle-wrapper.jar"
WRAPPER_JAR_SHA256 = "7d3a4ac4de1c32b59bc6a4eb8ecb8e612ccd0cf1ae1e99f66902da64df296172"


def ensure_wrapper_jar(cache: Path) -> None:
    import hashlib

    jar = ANDROID / "gradle/wrapper/gradle-wrapper.jar"
    if jar.is_file():
        with zipfile.ZipFile(jar) as z:
            if b"Main-Class" in z.read("META-INF/MANIFEST.MF"):
                return
    cached = cache / "gradle-8.14.3-wrapper.jar"
    if not cached.is_file():
        download(WRAPPER_JAR_URL, cached)
    if hashlib.sha256(cached.read_bytes()).hexdigest() != WRAPPER_JAR_SHA256:
        cached.unlink()
        fail("gradle-wrapper.jar checksum mismatch")
    jar.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cached, jar)
    log("Installed gradle-wrapper.jar (8.14.3, checksum verified)")


def write_local_properties() -> None:
    sdk = os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME")
    lp = ANDROID / "local.properties"
    if sdk and not lp.exists():
        lp.write_text(f"sdk.dir={sdk}\n")
        log(f"Wrote local.properties (sdk.dir={sdk})")


def verify() -> None:
    import hashlib

    so = ANDROID / "libs/release/arm64-v8a/libfmod.so"
    md5 = hashlib.md5(so.read_bytes()).hexdigest()
    if md5 == FMOD_2_03_13_MD5:
        log("FMOD runtime: 2.03.13 (OK)")
    else:
        print(
            f"::warning::libfmod.so md5 {md5} is not FMOD 2.03.13 "
            f"({FMOD_2_03_13_MD5}). Mod sound banks may crash (issue #78)."
        )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--private-dir", type=Path,
                    default=Path(os.environ.get("PRIVATE_DEPS_DIR", ROOT / "_private")))
    ap.add_argument("--upstream-apk", default=os.environ.get("UPSTREAM_APK"),
                    help="Path or URL to an upstream APK to harvest natives from")
    ap.add_argument("--cache-dir", type=Path,
                    default=Path(os.environ.get("DEPS_CACHE_DIR", ROOT / ".deps-cache")))
    ap.add_argument("--public-only", action="store_true",
                    help="Skip private deps (for testing the public half)")
    args = ap.parse_args()

    version = read_version()
    log(f"Source version {version}, Godot {GODOT_VERSION}, upstream {UPSTREAM_REPO}")
    args.cache_dir.mkdir(parents=True, exist_ok=True)

    src_zip = get_android_source_zip(args.cache_dir)
    apk = resolve_upstream_apk(args.upstream_apk, version, args.cache_dir)

    overlay_template(src_zip)
    install_from_apk(apk, src_zip)
    install_icons(apk)
    install_crypto_jar(args.cache_dir)
    ensure_wrapper_jar(args.cache_dir)
    if not args.public_only:
        install_private(args.private_dir)

    # bootstrap.pck (gitignored) — deterministic, regenerate it.
    import subprocess
    subprocess.run([sys.executable, str(ROOT / "scripts/make-bootstrap-pck.py")], check=True)

    write_local_properties()
    verify()
    log("Build environment ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
