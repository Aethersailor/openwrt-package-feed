"""Resolve a consistent official Snapshot SDK and verify its signed inputs."""

from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from download_openwrt import download as download_ranges
from feed_sources import OPENWRT_DOWNLOADS, download


ROOT = Path(__file__).resolve().parents[1]
MIRROR = "https://mirror-03.infra.openwrt.org"


def fullcone_targets(catalog):
    return {arch: catalog["targets"][arch] for arch in catalog["recipes"]["fullcone-module"]["arches"]}


def profile(target, arch, payload=None):
    if payload is None:
        payload = download(f"{OPENWRT_DOWNLOADS}/snapshots/targets/{target}/profiles.json")
    data = json.loads(payload)
    if data["target"] != target or data["arch_packages"] != arch or data["version_number"] != "SNAPSHOT":
        raise ValueError(f"Unexpected OpenWrt profile for {target}/{arch}")
    linux = data["linux_kernel"]
    kernel = f"{linux['version'].replace('-rc', '_rc')}~{linux['vermagic']}-r{linux['release']}"
    return {"target": target, "arch": arch, "revision": data["version_code"], "commit": data["git_commit"],
            "kernel": kernel, "linux": linux["version"], "vermagic": linux["vermagic"]}


def prepare_sdk(expected, work):
    target = expected["target"]
    key = work / "openwrt.gpg"
    subprocess.run(["gpg", "--batch", "--dearmor", "-o", key, ROOT / "keys/openwrt-build.asc"], check=True)
    for host in (OPENWRT_DOWNLOADS, MIRROR):
        url = f"{host}/snapshots/targets/{target}"
        try:
            with TemporaryDirectory(dir=work) as temporary:
                stage = Path(temporary)
                sums = stage / "sha256sums"
                download_ranges(f"{url}/sha256sums", sums)
                signature = stage / "sha256sums.asc"
                signature.write_bytes(download(f"{url}/sha256sums.asc"))
                subprocess.run(["gpgv", "--keyring", key, signature, sums], check=True)
                checksums = dict((name.lstrip("*"), digest) for digest, name in
                                 (line.split() for line in sums.read_text().splitlines()))
                metadata = {}
                for name in ("profiles.json", "feeds.buildinfo", "version.buildinfo"):
                    payload = download(f"{url}/{name}")
                    if sha256(payload).hexdigest() != checksums[name]:
                        raise ValueError(f"Snapshot metadata changed at {url}: {name}")
                    metadata[name] = payload
                actual = profile(target, expected["arch"], metadata["profiles.json"])
                if actual != expected or metadata["version.buildinfo"].decode().strip() != expected["revision"]:
                    raise ValueError(f"Snapshot changed since planning {target} {expected['revision']}")
                pattern = rf"openwrt-sdk-{re.escape(target.replace('/', '-'))}_.+\.Linux-x86_64\.tar\.zst"
                archive, = [name for name in checksums if re.fullmatch(pattern, name)]
                path = work / archive
                download_ranges(f"{url}/{archive}", path)
                with path.open("rb") as stream:
                    if file_digest(stream, "sha256").hexdigest() != checksums[archive]:
                        raise ValueError(f"SDK SHA-256 differs for {archive}")
                return {**actual, "archive": str(path), "sha256": checksums[archive],
                        "url": f"{url}/{archive}", "feeds": metadata["feeds.buildinfo"].decode()}
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"Cannot use {url}: {error}", flush=True)
            if host == MIRROR:
                raise
