"""Resolve kernel-specific APK batches from openwrt-fullcone Releases."""

import json
import re

from feed_sources import OPENWRT_DOWNLOADS, download, github_json, release_apks, uploaded_assets, verified_asset


PACKAGES = (
    "kmod-nft-fullcone", "libnftnl11", "nftables-json",
    "luci-app-fullcone", "luci-i18n-fullcone-zh-cn",
)
REVISION = r"r[0-9]+-[a-f0-9]{10,40}"
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
KERNEL = r"[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:_rc[0-9]+)?~[a-f0-9]{32}-r[0-9]+"


def source_id(batch):
    target = batch["target"].replace("/", "-")
    return f"fullcone:{batch['version']}-{target}-{batch['revision']}-{batch['kernel']}"


def target_kernel(version, target):
    tree = "snapshots" if version == "SNAPSHOT" else f"releases/{version}"
    profiles = json.loads(download(f"{OPENWRT_DOWNLOADS}/{tree}/targets/{target}/profiles.json"))
    kernel = profiles["linux_kernel"]
    return f"{kernel['version']}~{kernel['vermagic']}-r{kernel['release']}"


def discover_batches(source, release_version):
    slugs = {target.replace("/", "-"): target for target in source["targets"]}
    suffix = rf"-(?P<target>{'|'.join(slugs)})-[a-f0-9]{{12}}"
    patterns = {
        "release": re.compile(rf"openwrt-(?P<firmware>{VERSION})" + suffix),
        "main": re.compile(rf"snapshot-(?P<firmware>{REVISION})" + suffix),
    }
    groups = {(channel, target): [] for channel in patterns for target in source["targets"]}
    page = 1
    while True:
        releases = github_json(source["repository"], f"releases?per_page=100&page={page}")
        for data in releases:
            if data["draft"]:
                continue
            channel = "main" if data["prerelease"] else "release"
            if match := patterns[channel].fullmatch(data["tag_name"]):
                if channel == "release" and match["firmware"] != release_version:
                    continue
                target = slugs[match["target"]]
                groups[channel, target].append((data, match["firmware"]))
        if len(releases) < 100 or all(groups.values()):
            break
        page += 1
    for (channel, target), items in groups.items():
        items.sort(key=lambda item: (item[0]["published_at"], item[0]["id"]), reverse=True)
        yield (channel, target), items


def resolve_batch(source, data, channel, target, firmware, expected_kernel):
    tag = data["tag_name"]
    manifest = json.loads(verified_asset(uploaded_assets(data)["manifest.json"], source))
    version, revision, kernel = (manifest[key] for key in ("version", "revision", "kernel"))
    arch = source["targets"][target]
    expected_version = "SNAPSHOT" if channel == "main" else firmware
    if (
        (manifest["tag"], manifest["channel"], manifest["target"], manifest["arch"]) != (tag, channel, target, arch)
        or version != expected_version
        or (channel == "main" and revision != firmware)
        or not re.fullmatch(REVISION, revision)
        or not re.fullmatch(KERNEL, kernel)
    ):
        raise ValueError(f"Invalid FullCone batch identity: {tag}")
    if kernel != expected_kernel:
        return None

    checksums, assets = release_apks(source, data, preserve_names=True)
    packages = {package["file"]: package for package in manifest["packages"]}
    if (
        sorted(package["name"] for package in manifest["packages"]) != sorted(PACKAGES)
        or len(packages) != len(PACKAGES)
        or packages.keys() != checksums.keys()
    ):
        raise ValueError(f"Unexpected FullCone APK set: {tag}")
    for asset in assets:
        package = packages[asset["name"]]
        name = package["name"]
        expected_arch = "noarch" if name.startswith("luci-") else arch
        if package["arch"] != expected_arch:
            raise ValueError(f"Unexpected FullCone APK architecture: {asset['name']}")
        info = {key: package[key] for key in ("name", "version", "arch")}
        if name == "kmod-nft-fullcone":
            if [dep for dep in package["depends"] if re.match(r"kernel\b", dep)] != [f"kernel={kernel}"]:
                raise ValueError(f"Unexpected FullCone kernel dependency: {tag}")
            info["depends"] = package["depends"]
        asset.update(apk_arch=arch, apk_info=info)

    batch = dict(channel=channel, target=target, arch=arch, version=version, revision=revision, kernel=kernel)
    return dict(repository=source["repository"], tag=tag, packages=list(PACKAGES),
                assets=checksums, fullcone=batch), assets
