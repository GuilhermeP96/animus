"""Install an Animus peer using only an authenticated Hub bundle."""

import argparse
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import webbrowser
from zipfile import BadZipFile, ZipFile


MAX_BUNDLE_BYTES = 256 * 1024**2
ENV_KEYS = {
    "ANIMUS_HUB_URL", "ANIMUS_SERVER_SECRET", "ANIMUS_NODE_ID", "ANIMUS_NODE_NAME",
    "ANIMUS_CF_ACCESS_CLIENT_ID", "ANIMUS_CF_ACCESS_CLIENT_SECRET",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bundle_target():
    machine = platform.machine().lower()
    if os.name == "nt":
        machine = sysconfig.get_platform().lower().removeprefix("win-")
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    if arch not in {"x86_64", "aarch64"} or sys.implementation.name != "cpython" or sys.maxsize <= 2**32:
        raise ValueError("Animus bundles require 64-bit CPython on x86-64 or ARM64.")
    if not (3, 11) <= sys.version_info[:2] <= (3, 14):
        raise ValueError("Animus bundles require CPython 3.11 through 3.14.")
    kind = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}.get(platform.system())
    if not kind:
        raise ValueError("Animus bundles support Windows, macOS and Linux.")
    if kind == "linux" and Path("/etc/alpine-release").is_file():
        kind = "alpine"
    return f"{kind}-{arch}-cp{sys.version_info.major}{sys.version_info.minor}"


def peer_headers(env):
    node = env["ANIMUS_NODE_ID"]
    timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
    key = hashlib.sha256(f'{env["ANIMUS_SERVER_SECRET"]}:{node}'.encode()).hexdigest()
    signature = hmac.new(key.encode(), f"{node}:{timestamp}:{nonce}:".encode(), hashlib.sha256)
    headers = {
        "X-Animus-Node": node, "X-Animus-Timestamp": timestamp, "X-Animus-Nonce": nonce,
        "X-Animus-Signature": signature.hexdigest(), "X-Animus-Body-SHA256": "",
    }
    for name in ("ID", "SECRET"):
        value = env.get(f"ANIMUS_CF_ACCESS_CLIENT_{name}")
        if value:
            headers[f"CF-Access-Client-{name.title()}"] = value
    return headers


def approve_installation(opener, hub, env):
    def request(path, *, token="", data=None):
        headers = peer_headers(env)
        if token:
            headers["X-Animus-Bootstrap-Token"] = token
        with opener.open(Request(hub + path, data=data, headers=headers), timeout=20) as response:
            return json.load(response)

    started = request("/api/peers/bootstrap-authorize", data=b"")
    if started.get("required") is False:
        return ""
    link = urlsplit(started.get("verification_uri", ""))
    if (link.scheme != "https" or link.netloc != urlsplit(hub).netloc
            or link.path != "/admin/peers/authorize"):
        raise ValueError("The Hub returned an invalid Datano approval URL.")
    token = started.get("poll_token", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ValueError("The Hub did not return a valid installer approval.")
    print(f"Approve this Node ID in the browser. If it does not open, visit:\n{link.geturl()}", flush=True)
    webbrowser.open(link.geturl())
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        if request("/api/peers/bootstrap-approval", token=token).get("approved") is True:
            return token
        time.sleep(3)
    raise ValueError("Datano approval expired. Run the installer again.")


def download_bundle(env, directory, embedded=None):
    hub = env["ANIMUS_HUB_URL"].rstrip("/")
    origin = urlsplit(hub)
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path or origin.query or origin.fragment):
        raise ValueError("Enter the HTTPS origin of your Animus Hub.")
    url = f"{hub}/api/peers/bootstrap-bundles/{bundle_target()}.zip"
    archive = embedded or directory / "peer-bundle.zip"
    opener = build_opener(NoRedirect)
    try:
        token = approve_installation(opener, hub, env)
        headers = peer_headers(env)
        if token:
            headers["X-Animus-Bootstrap-Token"] = token
        with opener.open(Request(url, headers=headers, method="HEAD" if embedded else "GET"), timeout=90) as response:
            expected = response.headers.get("X-Animus-Package-SHA256", "")
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise ValueError("The Hub did not return a verified Animus bundle.")
            if not embedded:
                size = 0
                with archive.open("wb") as stream:
                    while chunk := response.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_BUNDLE_BYTES:
                            raise ValueError("The Animus bundle exceeded the size limit.")
                        stream.write(chunk)
    except HTTPError as exc:
        if exc.code == 503 and exc.url == url:
            raise ValueError(f"The Hub does not have an installer bundle for {bundle_target()}.") from None
        raise ValueError(f"The Hub returned HTTP {exc.code}. Check the peer key and Datano authorization.") from None
    with archive.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise ValueError("The Animus bundle checksum differs from the Hub. Download a new installer.")
    extract_bundle(archive, directory)


def extract_bundle(archive, directory):
    with ZipFile(archive) as package:
        entries = package.infolist()
        if (sum(entry.file_size for entry in entries) > MAX_BUNDLE_BYTES * 2
                or len({entry.filename.lower() for entry in entries}) != len(entries)):
            raise ValueError("Invalid Animus bundle contents.")
        for entry in entries:
            if entry.filename not in {"install-peer.ps1", "install-peer.sh"} and not re.fullmatch(
                r"wheels/[A-Za-z0-9_.+-]+\.whl", entry.filename,
            ):
                raise ValueError("Invalid path in the Animus bundle.")
        package.extractall(directory)


def install_managed_venv(env, bundle_dir):
    install_dir = Path(env["ANIMUS_INSTALL_DIR"]).absolute()
    managed = install_dir / "managed"
    for path in (install_dir, managed):
        path.mkdir(parents=True, exist_ok=True)
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Animus installation directory cannot be a junction or link.")
    slot = Path(tempfile.mkdtemp(prefix="peer-", dir=managed))
    runtime = slot / "python"
    venv = slot / "venv"
    shutil.copytree(Path(sys.executable).parent, runtime)
    python = runtime / "python.exe"
    print("Preparing the embedded Animus environment...", flush=True)
    subprocess.run([python, "-I", "-m", "venv", venv], env=env, check=True)
    venv_python = venv / "Scripts" / "python.exe"
    subprocess.run([
        venv_python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
        "install", "--quiet", "--no-index", "--only-binary", ":all:", "--find-links", bundle_dir / "wheels",
        env["ANIMUS_BOOTSTRAP_WHEEL"],
    ], env=env, check=True)
    subprocess.run([venv_python, "-I", "-m", "pip", "check"], env=env, check=True)
    subprocess.run([
        venv_python, "-I", "-c",
        "import animus, cryptography, sqlite3; print('Animus', animus.__version__)",
    ], env=env, check=True)
    env["ANIMUS_MANAGED_VENV"] = str(venv)
    env["ANIMUS_PYTHON"] = str(python)


def prepare_wheels(env, root):
    wheels = list((root / "wheels").glob("animus-*.whl"))
    if len(wheels) != 1:
        raise ValueError("The installer must contain exactly one Animus wheel.")
    env["ANIMUS_WHEELHOUSE"] = str(root / "wheels")
    env["ANIMUS_BOOTSTRAP_WHEEL"] = str(wheels[0])
    env["PIP_CONFIG_FILE"] = os.devnull


def run(kit_config, embedded=None, native_script=None, smoke=False):
    env = dict(os.environ)
    if smoke:
        with tempfile.TemporaryDirectory(prefix="Animus isolated test ") as temporary:
            root = Path(temporary)
            extract_bundle(embedded, root)
            prepare_wheels(env, root)
            env["ANIMUS_INSTALL_DIR"] = str(root / "Install root")
            install_managed_venv(env, root)
        return 0
    if kit_config:
        for line in Path(kit_config).read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key in ENV_KEYS:
                env[key] = value
    env["ANIMUS_HUB_URL"] = env.get("ANIMUS_HUB_URL") or input("Animus Hub HTTPS URL: ").strip()
    env["ANIMUS_NODE_ID"] = env.get("ANIMUS_NODE_ID") or (
        input("Node ID from the Hub: ").strip() if embedded else secrets.token_hex(6)
    )
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", env["ANIMUS_NODE_ID"]):
        raise ValueError("Enter the exact Node ID from the Hub.")
    env["ANIMUS_SERVER_SECRET"] = env.get("ANIMUS_SERVER_SECRET") or getpass.getpass("Peer key from the Hub: ")
    if not env["ANIMUS_SERVER_SECRET"]:
        raise ValueError("The peer key is required.")
    env["ANIMUS_NODE_NAME"] = env.get("ANIMUS_NODE_NAME") or platform.node() or env["ANIMUS_NODE_ID"]
    with tempfile.TemporaryDirectory(prefix="animus-bootstrap-") as temporary:
        root = Path(temporary)
        download_bundle(env, root, embedded)
        prepare_wheels(env, root)
        env["ANIMUS_PYTHON"] = sys.executable
        if embedded:
            env["ANIMUS_INSTALL_DIR"] = env.get("ANIMUS_INSTALL_DIR") or str(Path(env["LOCALAPPDATA"]) / "animus")
            install_managed_venv(env, root)
        if os.name == "nt":
            powershell = Path(env["SYSTEMROOT"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            args = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    native_script or root / "install-peer.ps1"]
        else:
            args = ["bash", root / "install-peer.sh"]
        return subprocess.run(args, env=env, check=False).returncode


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("kit_config", nargs="?")
    parser.add_argument("--embedded-bundle", type=Path)
    parser.add_argument("--native-script", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if (args.self_test or args.native_script) and not args.embedded_bundle:
        parser.error("The managed setup requires an embedded bundle.")
    try:
        sys.exit(run(args.kit_config, args.embedded_bundle, args.native_script, args.self_test))
    except (OSError, ValueError, EOFError, BadZipFile, subprocess.CalledProcessError) as exc:
        print(f"Animus installation stopped: {exc}", file=sys.stderr)
        sys.exit(1)
