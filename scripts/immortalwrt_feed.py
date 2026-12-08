"""Build the feed's ImmortalWrt utilities from their upstream source trees."""

import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
import re
from pathlib import Path
from urllib.parse import urlencode

from build_releases import REPOSITORY, next_revision, packaging_digest, require_release, tagged_release
from feed_sources import download, github_json, stable_version, uploaded_assets, verified_asset


DOWNLOADS = "https://downloads.openwrt.org"
TITLE = "ImmortalWrt tools"
SOURCE_TREES = {
    "autocore": ("immortalwrt/immortalwrt", "package/emortal/autocore"),
    "cpufreq": ("immortalwrt/immortalwrt", "package/emortal/cpufreq"),
    "luci-app-cpufreq": ("immortalwrt/luci", "applications/luci-app-cpufreq"),
    "luci-app-ramfree": ("immortalwrt/luci", "applications/luci-app-ramfree"),
}
TRANSLATIONS = {
    "luci-app-cpufreq": "luci-i18n-cpufreq-zh-cn",
    "luci-app-ramfree": "luci-i18n-ramfree-zh-cn",
}
TARGETS = {
    "aarch64_generic": ("rockchip/armv8", tuple(SOURCE_TREES)),
    # Upstream cpufreq is restricted to ARM, including its LuCI frontend.
    "x86_64": ("x86/64", ("autocore", "luci-app-ramfree")),
}
MANIFEST = "build-info.json"


def build_inputs():
    sources = {}
    for name, (repo, path) in SOURCE_TREES.items():
        query = urlencode({"path": path, "per_page": 1})
        commit = github_json(repo, f"commits?{query}")[0]["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"Invalid upstream commit for {repo}/{path}")
        sources[name] = {"repository": repo, "path": path, "commit": commit}
    return {
        "openwrt_version": stable_version(DOWNLOADS),
        "targets": {
            arch: {
                "target": target,
                "sources": list(names),
                "translations": [TRANSLATIONS[name] for name in names if name in TRANSLATIONS],
            }
            for arch, (target, names) in TARGETS.items()
        },
        "sources": sources,
        "packaging": packaging_digest(
            "scripts/immortalwrt_feed.py", "scripts/build-immortalwrt-tools.sh", "scripts/download_openwrt.py",
        ),
    }


def build_tag(inputs):
    fingerprint = sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return f"immortalwrt-tools-{fingerprint}"


def package_versions(sources, revision):
    now = datetime.now(UTC)
    build_stamp = f"{now:%y.%j}.{int(now.timestamp()) % 86400:05d}"
    versions = {}
    for name, source in sources.items():
        if name in TRANSLATIONS:
            base = f"{build_stamp}~{source['commit'][:7]}"
            versions[TRANSLATIONS[name]] = f"{base}-r{revision}"
        else:
            url = "https://raw.githubusercontent.com/{repository}/{commit}/{path}/Makefile".format(**source)
            fields = dict(re.findall(
                r"^PKG_(VERSION|RELEASE)\s*:?=\s*(\S+)\s*$",
                download(url).decode(), re.MULTILINE,
            ))
            # These recipes currently put the upstream version in PKG_RELEASE.
            base = fields.get("VERSION") or fields["RELEASE"]
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", base):
                raise ValueError(f"Unrecognized upstream version for {name}: {base}")
        versions[name] = f"{base}-r{revision}"
    return versions


def resolve_immortalwrt_build():
    inputs = build_inputs()
    tag = build_tag(inputs)
    release = require_release(tag)
    source = {"repository": REPOSITORY}
    assets = uploaded_assets(release)
    info = json.loads(verified_asset(assets[MANIFEST], source))
    expected = set(SOURCE_TREES) | set(TRANSLATIONS.values())
    targets = inputs["targets"]
    builds = info["builds"]
    if (
        info["inputs"] != inputs or info["build_tag"] != tag
        or set(info["versions"]) != expected or set(builds) != set(targets)
        or any(
            set(builds[arch]["packages"]) != set(target["sources"] + target["translations"])
            for arch, target in targets.items()
        )
    ):
        raise ValueError(f"Incorrect build identity in {tag}")

    groups = {}
    for package, tree in inputs["sources"].items():
        names = [package]
        if package in TRANSLATIONS:
            names.append(TRANSLATIONS[package])
        architectures = [arch for arch, target in targets.items() if package in target["sources"]]
        selected = []
        for arch in architectures:
            for name in names:
                meta = builds[arch]["packages"][name]
                asset = assets[f"{name}-{arch}.apk"]
                if (
                    meta["version"] != info["versions"][name]
                    or meta["arch"] not in ("noarch", arch)
                    or meta["digest"] != asset["digest"]
                ):
                    raise ValueError(f"Unexpected APK identity for {asset['name']} in {tag}")
                selected.append({
                    **asset,
                    "apk_name": name,
                    "apk_arch": arch,
                    "apk_info": {"name": name, "version": meta["version"], "arch": meta["arch"]},
                })
        groups[package] = ({
            **source,
            "packages": names,
            "tag": f"v{info['versions'][package]}",
            "build_tag": tag,
            "build_source": "https://github.com/{repository}/tree/{commit}/{path}".format(**tree),
            "build_architectures": architectures,
            "openwrt_version": inputs["openwrt_version"],
            "assets": {asset["name"]: asset["digest"] for asset in selected},
        }, selected)
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args()
    inputs = build_inputs()
    tag = build_tag(inputs)
    if tagged_release(tag):
        print(f"{tag} is already published.")
        return
    revision = next_revision(TITLE, "1", 1)
    plan = {
        "inputs": inputs,
        "build_tag": tag,
        "build_revision": revision,
        "versions": package_versions(inputs["sources"], revision),
    }
    args.plan.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
