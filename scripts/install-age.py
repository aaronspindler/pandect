"""Install the same verified Linux age binaries in CI and the runtime image."""

import argparse
import hashlib
import io
import platform
import tarfile
from pathlib import Path
from urllib.request import urlopen

VERSION = "1.3.2"
SHA256 = {
    "amd64": "cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10",
    "arm64": "6b8dc4333c53a5a57c9e5834e3a48f92605d7154014cd07269ff3327db5d37f4",
}
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024


def install(destination, architecture):
    release = f"age-v{VERSION}-linux-{architecture}.tar.gz"
    url = f"https://github.com/FiloSottile/age/releases/download/v{VERSION}/{release}"
    with urlopen(url, timeout=20) as response:
        archive = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(archive) > MAX_ARCHIVE_BYTES or (
        hashlib.sha256(archive).hexdigest() != SHA256[architecture]
    ):
        raise ValueError("The age release archive failed SHA-256 verification.")

    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as release_tar:
        for name, mode in (("age", 0o755), ("age-keygen", 0o755), ("LICENSE", 0o644)):
            member = release_tar.getmember(f"age/{name}")
            if not member.isfile() or not 0 < member.size <= MAX_ARCHIVE_BYTES:
                raise ValueError(f"Invalid verified age archive member: {name}.")
            with release_tar.extractfile(member) as source:
                target = destination / name
                target.write_bytes(source.read())
                target.chmod(mode)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--architecture", choices=SHA256)
    args = parser.parse_args()
    native = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
    architecture = args.architecture or native
    if architecture is None or platform.system() != "Linux":
        parser.error("A supported Linux architecture is required.")
    install(args.destination, architecture)
