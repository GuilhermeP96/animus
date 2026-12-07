"""Install an Animus peer using only an authenticated Hub bundle."""

import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import platform
import re
import secrets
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


def download_bundle(env, directory):
    hub = env["ANIMUS_HUB_URL"].rstrip("/")
    origin = urlsplit(hub)
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.path or origin.query or origin.fragment):
        raise ValueError("Enter the HTTPS origin of your Animus Hub.")
    url = f"{hub}/api/peers/bootstrap-bundles/{bundle_target()}.zip"
    archive = directory / "peer-bundle.zip"
    opener = build_opener(NoRedirect)
    try:
        token = approve_installation(opener, hub, env)
        headers = peer_headers(env)
        if token:
            headers["X-Animus-Bootstrap-Token"] = token
        with opener.open(Request(url, headers=headers), timeout=90) as response:
            expected = response.headers.get("X-Animus-Package-SHA256", "")
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise ValueError("The Hub did not return a verified Animus bundle.")
            actual, size = hashlib.sha256(), 0
            with archive.open("wb") as stream:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_BUNDLE_BYTES:
                        raise ValueError("The Animus bundle exceeded the size limit.")
                    actual.update(chunk)
                    stream.write(chunk)
    except HTTPError as exc:
        if exc.code == 503 and exc.url == url:
            raise ValueError(f"The Hub does not have an installer bundle for {bundle_target()}.") from None
        raise ValueError(f"The Hub returned HTTP {exc.code}. Check the peer key and Datano authorization.") from None
    if not hmac.compare_digest(actual.hexdigest(), expected):
        raise ValueError("The Animus bundle checksum did not match.")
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


def run(kit_config):
    env = dict(os.environ)
    if kit_config:
        for line in Path(kit_config).read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key in ENV_KEYS:
                env[key] = value
    env["ANIMUS_HUB_URL"] = env.get("ANIMUS_HUB_URL") or input("Animus Hub HTTPS URL: ").strip()
    env["ANIMUS_NODE_ID"] = env.get("ANIMUS_NODE_ID") or secrets.token_hex(6)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", env["ANIMUS_NODE_ID"]):
        raise ValueError("Enter the exact Node ID from the Hub.")
    env["ANIMUS_SERVER_SECRET"] = env.get("ANIMUS_SERVER_SECRET") or getpass.getpass("Peer key from the Hub: ")
    if not env["ANIMUS_SERVER_SECRET"]:
        raise ValueError("The peer key is required.")
    env["ANIMUS_NODE_NAME"] = env.get("ANIMUS_NODE_NAME") or platform.node() or env["ANIMUS_NODE_ID"]
    env["PIP_CONFIG_FILE"] = os.devnull
    with tempfile.TemporaryDirectory(prefix="animus-bootstrap-") as temporary:
        root = Path(temporary)
        download_bundle(env, root)
        wheels = list((root / "wheels").glob("animus-*.whl"))
        if len(wheels) != 1:
            raise ValueError("The Hub bundle must contain exactly one Animus wheel.")
        env["ANIMUS_WHEELHOUSE"] = str(root / "wheels")
        env["ANIMUS_BOOTSTRAP_WHEEL"] = str(wheels[0])
        env["ANIMUS_PYTHON"] = sys.executable
        if os.name == "nt":
            args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", root / "install-peer.ps1"]
        else:
            args = ["bash", root / "install-peer.sh"]
        return subprocess.run(args, env=env, check=False).returncode


if __name__ == "__main__":
    try:
        sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else None))
    except (OSError, ValueError, EOFError, BadZipFile) as exc:
        print(f"Animus installation stopped: {exc}", file=sys.stderr)
        sys.exit(1)
