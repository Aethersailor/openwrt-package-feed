"""Keep serving the frozen Bluetooth r2 package set and retain its build inputs."""

import json
import re

from build_releases import REPOSITORY, require_release, tagged_release
from feed_sources import release_apks


FROZEN_TAG = "bluetooth-af349573a06e4c87"
PATCH_COMMIT = "45d5d88d49694ca51d80739818aa2271df8f2c12"
PATCH_PATH = "patches/luci-app-bluetooth.patch"
PATCH_SHA256 = "83ea1ca71b7bf6fa85f487587a75c9df5b16a4a9f02b572add8acea2d5d9a678"
SOURCES = {
    "luci-app-bluetooth": ("sbwml/luci-app-bluetooth", "75c09ba33a6544304cb3119e7d18ad5c239cbad0"),
    "bluez-alsa": ("sbwml/package_new_bluez-alsa", "bcbd8aec17c5823a6afeba86267fb23f94e7f979"),
    "expect": ("sbwml/package_new_expect", "afe85e918f5054b6b325f01c94a750170d7027cf"),
}
TARGETS = {
    "aarch64_generic": "rockchip/armv8",
    "aarch64_cortex-a53": "mediatek/filogic",
    "x86_64": "x86/64",
}
PACKAGES = (*SOURCES, "bluez-alsa-utils", "luci-i18n-bluetooth-zh-cn")


def resolve_build():
    build = require_release(FROZEN_TAG)
    checksums, assets = release_apks({"repository": REPOSITORY}, build, preserve_names=True)
    by_architecture = {arch: set() for arch in TARGETS}
    for name in checksums:
        arch, _, filename = name.partition("--")
        package = next((pkg for pkg in PACKAGES if re.match(rf"{re.escape(pkg)}-[0-9]", filename)), None)
        if arch not in TARGETS or package is None or package in by_architecture[arch]:
            raise ValueError(f"Unexpected Bluetooth build asset: {name}")
        by_architecture[arch].add(package)
    if any(names != set(PACKAGES) for names in by_architecture.values()):
        raise ValueError("Bluetooth build is missing packages for a configured architecture")
    release = {
        "repository": REPOSITORY,
        "tag": build["tag_name"],
        "packages": list(PACKAGES),
        "assets": checksums,
        "build_architectures": sorted(TARGETS),
    }
    return release, assets


def main():
    if tagged_release(FROZEN_TAG):
        return
    print(json.dumps({
        "tag": FROZEN_TAG,
        "version": "0.20260503.94414",
        "release": 2,
        "sources": {
            name: {"repository": repo, "commit": commit}
            for name, (repo, commit) in SOURCES.items()
        },
        "patch": {
            "url": f"https://raw.githubusercontent.com/{REPOSITORY}/{PATCH_COMMIT}/{PATCH_PATH}",
            "sha256": PATCH_SHA256,
        },
        "targets": [{"arch": arch, "target": target} for arch, target in TARGETS.items()],
        "packages": PACKAGES,
    }))


if __name__ == "__main__":
    main()
