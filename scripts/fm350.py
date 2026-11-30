"""Check for a new FM350 build and resolve the last published generic APK."""

import argparse
import json
from pathlib import Path
import re
from urllib.parse import urlencode

from build_releases import REPOSITORY, next_revision, packaging_digest, require_release, tagged_release
from feed_sources import VERSION_TAG, download, github_json, resolve_release, verified_asset


UPSTREAM = "LianXia233/luci-app-fm350"
PACKAGE = "luci-app-fm350"
ARCH = "aarch64_generic"
TAG_PREFIX = "fm350-generic-"
MANIFEST = "build-info.json"
# Existing FM350 Release tags encoded just the upstream APK digest.
LEGACY_RECIPE = "46e51828fbf53dea1eb1744ced653dc32637e99c7a1b148b4001583a953f8134"


def build_input(upstream):
    for name, digest in upstream["assets"].items():
        if match := re.fullmatch(r"luci-app-fm350-([0-9.]+)-r([0-9]+)\.apk", name):
            recipe = packaging_digest("scripts/build-fm350.sh")
            tag = TAG_PREFIX + digest.removeprefix("sha256:")
            if recipe != LEGACY_RECIPE:
                tag += "-" + recipe[:16]
            return name, digest, match[1], int(match[2]), tag
    raise ValueError(f"No {PACKAGE} APK in upstream release {upstream['tag']}")


def resolve_build(upstream):
    _, digest, _, _, tag = build_input(upstream)
    build = require_release(tag)
    source = {"repository": REPOSITORY}
    assets = {asset["name"]: asset for asset in build["assets"] if asset["state"] == "uploaded"}
    info = json.loads(verified_asset(assets[MANIFEST], source))
    version = info["version"]
    tag = f"v{version}"
    if not VERSION_TAG.fullmatch(tag) or info["architecture"] != ARCH:
        raise ValueError(f"Invalid FM350 build identity in {build['tag_name']}")
    name = f"{PACKAGE}-{version}.apk"
    asset = assets[name]
    if info["apk_digest"] != asset["digest"] or digest != info["upstream_digest"]:
        raise ValueError(f"FM350 build manifest differs from {build['tag_name']}")
    if not re.fullmatch(r"[a-f0-9]{40}", info["source_commit"]):
        raise ValueError("Invalid FM350 source commit")

    release = {
        "repository": REPOSITORY,
        "package": PACKAGE,
        "tag": tag,
        "assets": {name: asset["digest"]},
        "build_tag": build["tag_name"],
        "build_source": f"https://github.com/{UPSTREAM}/tree/{info['source_commit']}",
        "architecture": ARCH,
    }
    return release, [asset]


def source_commit(asset, version):
    # A workflow_dispatch can replace APKs without moving the release tag.
    # Find the successful upstream release run active when the bot uploaded this APK.
    uploaded = asset["created_at"]
    query = urlencode({"status": "success", "created": f"<={uploaded}", "per_page": 30})
    runs = github_json(UPSTREAM, f"actions/workflows/release.yml/runs?{query}")["workflow_runs"]
    matches = [
        run for run in runs
        if run["run_started_at"] <= uploaded <= run["updated_at"]
    ]
    if asset["uploader"]["login"] != "github-actions[bot]" or len(matches) != 1:
        raise ValueError(f"Cannot identify the upstream release run for {asset['name']} uploaded at {uploaded}")
    run = matches[0]

    commit = run["head_sha"]
    makefile = download(f"https://raw.githubusercontent.com/{UPSTREAM}/{commit}/Makefile").decode("utf-8")
    fields = dict(re.findall(r"^(PKG_VERSION|PKG_RELEASE):=([^\r\n]+)", makefile, re.MULTILINE))
    if f"{fields['PKG_VERSION']}-r{fields['PKG_RELEASE']}" != version:
        raise ValueError(f"FM350 build run {run['id']} does not match package version {version}")
    return commit, run["html_url"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_plan", type=Path)
    args = parser.parse_args()
    catalog = json.loads((Path(__file__).resolve().parents[1] / "releases.json").read_text(encoding="utf-8"))
    source = next(source for source in catalog["releases"] if source["repository"] == UPSTREAM)
    release, assets = resolve_release(source)
    name, digest, base, upstream_revision, build_tag = build_input(release)
    if tagged_release(build_tag):
        print(f"Upstream {name} is already built for {ARCH}.")
        return

    asset = next(item for item in assets if item["name"] == name)
    commit, run_url = source_commit(asset, f"{base}-r{upstream_revision}")
    revision = next_revision(PACKAGE, base, upstream_revision)
    version = f"{base}-r{revision}"
    info = {
        "version": version,
        "architecture": ARCH,
        "upstream_tag": release["tag"],
        "upstream_apk": asset["name"],
        "upstream_digest": digest,
        "upstream_run": run_url,
        "source_commit": commit,
        "build_tag": build_tag,
    }
    args.build_plan.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(f"Build {PACKAGE} {version} for {ARCH} from {commit}.")


if __name__ == "__main__":
    main()
