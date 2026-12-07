"""Build the no-index installation bundle served to authenticated Animus peers."""

import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
PYPI = "https://pypi.org/simple"


def platform_tags(kind: str, arch: str) -> tuple[str, list[str]]:
    if kind == "windows":
        return f"{arch}-pc-windows-msvc", ["win_amd64" if arch == "x86_64" else "win_arm64"]
    if kind == "macos":
        return f"{arch}-apple-darwin", [f"macosx_11_0_{'arm64' if arch == 'aarch64' else arch}"]
    if kind == "alpine":
        return f"{arch}-unknown-linux-musl", [f"musllinux_1_{minor}_{arch}" for minor in (2, 1)]
    tags = [f"manylinux_2_{minor}_{arch}" for minor in range(28, 16, -1)]
    tags.append(f"manylinux2014_{arch}")
    return f"{arch}-manylinux_2_28", tags


def build(target: str, wheel: Path, destination: Path) -> None:
    if not re.fullmatch(r"(windows|macos|linux|alpine)-(x86_64|aarch64)-cp31[1-4]", target):
        raise ValueError("Unsupported peer bundle target")
    if not wheel.is_file() or not re.fullmatch(r"animus-[A-Za-z0-9_.+-]+\.whl", wheel.name):
        raise ValueError("Pass the Animus wheel built from the same checkout")
    kind, arch, abi = target.split("-")
    python_version = f"{abi[2]}.{abi[3:]}"
    resolution_platform, platforms = platform_tags(kind, arch)
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{target}-", dir=destination) as work:
        stage = Path(work)
        lock = stage / "requirements.txt"
        wheels = stage / "wheels"
        subprocess.run([
            "uv", "--no-config", "pip", "compile", "--quiet", "--no-build", "--generate-hashes",
            "--python-version", python_version, "--python-platform", resolution_platform,
            "--default-index", PYPI, "--constraint", str(ROOT / "scripts/docker/runtime-security.constraints.txt"),
            "--output-file", str(lock), str(ROOT / "pyproject.toml"),
        ], check=True)
        platform_args = [arg for tag in platforms for arg in ("--platform", tag)]
        subprocess.run([
            sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check", "download", "--quiet",
            "--index-url", PYPI, "--only-binary", ":all:", "--no-deps", "--require-hashes",
            "--python-version", python_version, "--implementation", "cp", "--abi", abi,
            *platform_args, "--requirement", str(lock), "--dest", str(wheels),
        ], check=True)
        candidate = stage / f"{target}.zip"
        with ZipFile(candidate, "w") as bundle:
            for name in ("install-peer.sh", "install-peer.ps1"):
                script = (ROOT / "scripts" / name).read_text(encoding="utf-8-sig")
                bundle.writestr(name, script.encode("utf-8-sig" if name.endswith(".ps1") else "utf-8"))
            for dependency in sorted((*wheels.glob("*.whl"), wheel)):
                bundle.write(dependency, f"wheels/{dependency.name}")
        with candidate.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        proof = candidate.with_suffix(".sha256")
        proof.write_text(digest + "\n", encoding="ascii")
        candidate.replace(destination / candidate.name)
        proof.replace(destination / proof.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target")
    parser.add_argument("wheel", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    build(args.target, args.wheel, args.destination)


if __name__ == "__main__":
    main()
