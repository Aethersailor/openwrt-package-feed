"""Resolve the generic Bark crypto APK for the selected upstream version."""

import re

from build_releases import REPOSITORY, require_release
from feed_sources import uploaded_assets


UPSTREAM = "zzsj0928/pushbot-bark-crypto"
PACKAGE = "pushbot-bark-crypto"
ARCH = "aarch64_generic"


def resolve_build(upstream):
    if not upstream:
        raise ValueError("No upstream Bark crypto release is available")
    match = re.fullmatch(r"pushbot-bark-crypto-v([0-9]+\.[0-9]+(?:\.[0-9]+)?-r[0-9]+)", upstream["tag"])
    if not match:
        raise ValueError(f"Unexpected Bark crypto release tag: {upstream['tag']}")

    version = match[1]
    tag = f"{PACKAGE}-generic-v{version}"
    name = f"{PACKAGE}-{version}.apk"
    asset = uploaded_assets(require_release(tag))[name]

    release = {
        "repository": REPOSITORY,
        "package": PACKAGE,
        "tag": tag,
        "build_version": version,
        "assets": {name: asset["digest"]},
        "architecture": ARCH,
    }
    return release, [asset]
