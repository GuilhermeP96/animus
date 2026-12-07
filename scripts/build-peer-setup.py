"""Compile the Windows x64 peer setup from verified, redistributable inputs."""

import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_SHA256 = "cf57a88854708ab4db73fbc025cad94bc690edf199302e64c6dcad5723417382"
KIT = ROOT / "animus/server/installer_kit"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(runtime, bundle, bundle_digest, destination):
    if sha256(runtime) != RUNTIME_SHA256:
        raise ValueError("Unexpected CPython 3.13.18 (Astral 20261201) bytes")
    if not re.fullmatch(r"[a-f0-9]{64}", bundle_digest) or sha256(bundle) != bundle_digest:
        raise ValueError("The Windows bundle did not match the Hub's SHA-256")
    compiler_dir = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319"
    compiler = compiler_dir / "csc.exe"
    destination.mkdir(parents=True, exist_ok=True)
    exe = destination / "AnimusPeerSetup.exe"
    receipt = destination / "AnimusPeerSetup.sha256"
    if exe.exists() or receipt.exists():
        raise ValueError("Choose an empty output directory for a new setup release")
    with tempfile.TemporaryDirectory(prefix="Animus EXE build ") as temporary:
        stage = Path(temporary)
        with tarfile.open(runtime, "r:gz") as archive:
            for member in archive.getmembers():
                path = PurePosixPath(member.name)
                if (not path.parts or path.parts[0] != "python" or ".." in path.parts
                        or "\\" in member.name or ":" in member.name
                        or not (member.isreg() or member.isdir())):
                    raise ValueError("Unexpected entry in the pinned runtime archive")
            archive.extractall(stage, filter="data")
        tree = stage / "python"
        if not (tree / "python.exe").is_file() or not (tree / "LICENSE.txt").is_file():
            raise ValueError("The runtime or its redistribution license is missing")
        runtime_zip = stage / "python.zip"
        with ZipFile(runtime_zip, "w", compression=ZIP_DEFLATED, compresslevel=4) as archive:
            for file in sorted(tree.rglob("*")):
                if file.is_file():
                    archive.write(file, file.relative_to(tree).as_posix())
        installer = stage / "install-peer.ps1"
        installer.write_text((ROOT / "scripts/install-peer.ps1").read_text(encoding="utf-8-sig"),
                             encoding="utf-8-sig")
        resources = ((runtime_zip, "python.zip"), (bundle, "bundle.zip"),
                     (KIT / "bootstrap.py", "bootstrap.py"), (installer, "install-peer.ps1"))
        compiled = stage / exe.name
        subprocess.run([
            compiler, "/nologo", "/platform:x64", "/target:exe", "/optimize+",
            "/r:" + str(compiler_dir / "System.IO.Compression.dll"),
            "/out:" + str(compiled), *(f"/resource:{file},{name}" for file, name in resources),
            ROOT / "desktop/windows/AnimusPeerSetup.cs",
        ], check=True)
        with exe.open("xb") as stream, compiled.open("rb") as source:
            while data := source.read(1024 * 1024):
                stream.write(data)
        with receipt.open("x", encoding="ascii") as stream:
            stream.write(sha256(exe) + "\n")
    print(exe)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("bundle_sha256")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    build(args.runtime, args.bundle, args.bundle_sha256, args.destination)
