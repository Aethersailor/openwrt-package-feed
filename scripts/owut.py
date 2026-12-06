"""Build and resolve the locally patched noarch owut package."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

from build_releases import REPOSITORY, next_revision, packaging_digest, require_release, tagged_release
from feed_sources import download, github_json, stable_version, verified_asset


OPENWRT_DOWNLOADS = "https://downloads.openwrt.org"
RECIPE_REPOSITORY = "openwrt/packages"
RECIPE_PATH = "utils/owut"
CHANNELS = ("release", "snapshot")
VERSION = re.compile(r"\d{4}\.\d{2}\.\d{2}~[0-9a-f]{8}-r[1-9]\d*")
MANIFEST = "build-info.json"


def index_path(channel):
    return Path("openwrt/apk/owut") / channel


def build_input(channel):
    if channel == "release":
        openwrt_version = stable_version(OPENWRT_DOWNLOADS)
        branch = f"openwrt-{openwrt_version.rsplit('.', 1)[0]}"
    else:
        openwrt_version = "SNAPSHOT"
        branch = "master"
    recipe_commit = github_json(
        RECIPE_REPOSITORY, f"commits?sha={branch}&path={RECIPE_PATH}&per_page=1"
    )[0]["sha"]
    local = packaging_digest("scripts/build-owut.sh", "patches/owut/*.patch", "patches/owut-package/*.patch")
    fingerprint = sha256(f"{channel}:{openwrt_version}:{recipe_commit}:{local}".encode()).hexdigest()
    return recipe_commit, openwrt_version, f"owut-{channel}-{fingerprint}"


def resolve_build(channel):
    recipe_commit, openwrt_version, tag = build_input(channel)
    build = require_release(tag)
    source = {"repository": REPOSITORY}
    assets = {asset["name"]: asset for asset in build["assets"] if asset["state"] == "uploaded"}
    info = json.loads(verified_asset(assets[MANIFEST], source))
    version = info["version"]
    if (
        not VERSION.fullmatch(version)
        or info["build_tag"] != tag or info["recipe_commit"] != recipe_commit
        or info["channel"] != channel or info["openwrt_version"] != openwrt_version
        or not re.fullmatch(r"[0-9a-f]{40}", info["source_commit"])
        or info["architecture"] != "noarch"
    ):
        raise ValueError(f"Invalid owut build identity in {build['tag_name']}")

    # GitHub normalizes characters such as "~" in uploaded asset names.
    asset = next(
        (asset for asset in assets.values()
         if asset["name"].endswith(".apk") and asset["digest"] == info["apk_digest"]),
        None,
    )
    if asset is None:
        raise ValueError(f"owut APK digest differs from {build['tag_name']}")

    release = {
        "repository": REPOSITORY,
        "package": "owut",
        "tag": f"v{version}",
        "build_version": version,
        "assets": {asset["name"]: asset["digest"]},
        "build_tag": build["tag_name"],
        "build_source": f"https://github.com/efahl/owut/tree/{info['source_commit']}",
        "architecture": "noarch",
        "owut_channel": channel,
        "openwrt_version": openwrt_version,
    }
    return release, [asset]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", choices=CHANNELS)
    parser.add_argument("build_plan", type=Path)
    args = parser.parse_args()

    channel = args.channel
    recipe_commit, openwrt_version, tag = build_input(channel)
    if tagged_release(tag):
        print(f"{tag} is already published.")
        return
    recipe_url = f"https://raw.githubusercontent.com/{RECIPE_REPOSITORY}/{recipe_commit}/{RECIPE_PATH}/Makefile"
    recipe = download(recipe_url).decode()
    fields = dict(re.findall(r"^(PKG_SOURCE_DATE|PKG_SOURCE_VERSION|PKG_RELEASE):=(\S+)$", recipe, re.MULTILINE))
    date = fields["PKG_SOURCE_DATE"].replace("-", ".")
    source_commit = fields["PKG_SOURCE_VERSION"]
    base = f"{date}~{source_commit[:8]}"
    package_release = next_revision("owut", base, int(fields["PKG_RELEASE"]) + 3)
    version = f"{base}-r{package_release}"
    if not VERSION.fullmatch(version) or not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("Unrecognized upstream owut version")

    sdk_tree = f"releases/{openwrt_version}" if channel == "release" else "snapshots"
    plan = {
        "channel": channel,
        "openwrt_version": openwrt_version,
        "sdk_url": f"{OPENWRT_DOWNLOADS}/{sdk_tree}/targets/x86/64",
        "architecture": "noarch",
        "version": version,
        "package_release": package_release,
        "source_commit": source_commit,
        "recipe_commit": recipe_commit,
        "build_tag": tag,
    }
    args.build_plan.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
