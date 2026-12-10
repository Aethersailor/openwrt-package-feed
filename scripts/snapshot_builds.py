"""Plan and consume the private feed's own OpenWrt Snapshot builds."""

import argparse
from collections import defaultdict
from functools import cache
from hashlib import sha256
from http.client import HTTPException
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote

import smartdns
from build_releases import REPOSITORY, ROOT, packaging_digest, tagged_release
from feed_sources import OPENWRT_DOWNLOADS, download, github_json, resolve_release, uploaded_assets, verified_asset
from feed_state import read_state
from fm350 import UPSTREAM as FM350_UPSTREAM, build_input, source_commit
from bark_crypto import UPSTREAM as BARK_UPSTREAM
from immortalwrt_feed import SOURCE_TREES
from snapshot_sdk import fullcone_targets, profile


FEED = "https://aethersailor.github.io/openwrt-package-feed"
PUBLIC_KEY = ROOT / "keys/aethersailor-feed.pem"
IMMORTAL = "immortalwrt/immortalwrt"
OPENWRT = "openwrt/openwrt"
MODULE = "package/network/utils/fullconenat-nft"
NFT = ("package/libs/libnftnl", "package/network/utils/nftables")
DISCOVERY_ERRORS = (OSError, ValueError, LookupError, HTTPException, RuntimeError, subprocess.SubprocessError)


def catalog():
    return json.loads((ROOT / "builds.json").read_text(encoding="utf-8"))


def slot(name, arch):
    return f"{name}:{arch}"


def latest_path(repo, path, branch=None):
    selector = f"&sha={quote(branch, safe='')}" if branch else ""
    return github_json(repo, f"commits?path={quote(path)}&per_page=1{selector}")[0]["sha"]


def tree(repo, path, commit):
    rows = github_json(repo, f"contents/{path}?ref={commit}")
    return {row["name"]: row["sha"] for row in rows}


def makefile(repo, path, commit):
    return download(f"https://raw.githubusercontent.com/{repo}/{commit}/{path}/Makefile").decode()


@cache
def runtime_abi_changes(commit, name):
    # The current APKs link against libopenssl3, libmnl0 and jansson4.
    if name in ("smartdns-core", "bark"):
        version = smartdns.make_value(makefile(OPENWRT, "package/libs/openssl", commit), "PKG_VERSION")
        major = version.split(".", 1)[0]
        return [] if major == "3" else [f"libopenssl{major}"]
    if name == "fullcone-nft":
        changes = []
        for library, previous in (("libmnl", "0"), ("jansson", "4")):
            recipe = makefile(OPENWRT, f"package/libs/{library}", commit)
            abi = re.search(r"^\s+ABI_VERSION\s*:?=\s*(\d+)", recipe, re.MULTILINE)
            if abi and abi[1] != previous:
                changes.append(f"{library}{abi[1]}")
        return changes
    return []


def fingerprint(inputs):
    return sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def previous_version(state, package, arch, base, minimum):
    for packages in state.get("packages", {}).values():
        for item in packages:
            if item["name"] == package and item["arch"] in (arch, "noarch"):
                match = re.fullmatch(re.escape(base) + r"-r([0-9]+)", item["version"])
                if match:
                    minimum = max(minimum, int(match[1]) + 1)
    return minimum


def fullcone_inputs(profiles):
    upstream = github_json(IMMORTAL, "commits/master")["sha"]
    module = tree(IMMORTAL, MODULE, upstream)
    module_files = {"Makefile": module["Makefile"]}
    module_files.update({f"patches/{name}": digest for name, digest in
                         tree(IMMORTAL, f"{MODULE}/patches", upstream).items() if name.endswith(".patch")})
    patches = [{name: digest for name, digest in tree(IMMORTAL, f"{path}/patches", upstream).items()
                if re.fullmatch(r".*fullcone.*\.patch", name)} for path in NFT]
    inputs = {}
    for arch, row in profiles.items():
        inputs[slot("fullcone-module", arch)] = {
            "identity": [row["kernel"], module], "source": {"immortal": upstream, "module_files": module_files},
        }
        inputs[slot("fullcone-nft", arch)] = {
            "identity": [patches, [tree(OPENWRT, path, row["commit"]) for path in NFT]],
            "source": {"immortal": upstream},
        }
    inputs[slot("fullcone-luci", "x86_64")] = {"identity": [], "source": {}}
    return inputs


def smartdns_inputs():
    sources = smartdns.sources(*smartdns.upstream_core(), previous={})
    return {f"smartdns-{component}": {"identity": sources[component]["identity"], "source": sources}
            for component in ("core", "ui", "luci")}


def tools_inputs():
    return {
        name: {"identity": commit, "source": {"repository": repo, "path": path, "commit": commit}}
        for name, (repo, path) in SOURCE_TREES.items() if (commit := latest_path(repo, path))
    }


def fm350_inputs(state):
    catalog_releases = json.loads((ROOT / "releases.json").read_text(encoding="utf-8"))["releases"]
    fm350 = next(row for row in catalog_releases if row["repository"] == FM350_UPSTREAM)
    release, assets = resolve_release(fm350)
    native = next((row for row in state.get("releases", []) if row["source_id"] == FM350_UPSTREAM), {})
    if native.get("tag") == release["tag"] and any(
        row["arch"] == "aarch64_generic" for row in state.get("packages", {}).get(FM350_UPSTREAM, [])
    ):
        return {"fm350": {"use_upstream": True}}
    name, digest, base, revision, _ = build_input(release)
    asset = next(row for row in assets if row["name"] == name)
    commit, _ = source_commit(asset, f"{base}-r{revision}")

    return {"fm350": {"identity": digest, "source": {"source_commit": commit, "base": base, "revision": revision},
                     "use_upstream": any(re.search(r"aarch64_generic|aarch64-generic", x["name"]) for x in assets)}}


def bark_inputs():
    bark = github_json(BARK_UPSTREAM, "releases/latest")
    version = bark["tag_name"].removeprefix("pushbot-bark-crypto-v")
    if not re.fullmatch(r"\d+(?:\.\d+)+-r\d+", version):
        raise ValueError(f"Unexpected Bark version {version}")
    return {"bark": {"identity": bark["tag_name"], "source": {"source_commit": github_json(
        BARK_UPSTREAM, f"commits/{quote(bark['tag_name'], safe='')}")["sha"],
        "base": version.rsplit("-r", 1)[0], "revision": int(version.rsplit("-r", 1)[1])},
        "use_upstream": any("aarch64_generic" in x["name"] and x["name"].endswith(".apk")
                            for x in bark["assets"])}}


def owut_inputs():
    commit = latest_path("openwrt/packages", "utils/owut", "master")
    recipe = makefile("openwrt/packages", "utils/owut", commit)
    source = smartdns.make_value(recipe, "PKG_SOURCE_VERSION")
    date = smartdns.make_value(recipe, "PKG_SOURCE_DATE").replace("-", ".")
    return {"owut": {"identity": commit, "source": {"recipe_commit": commit, "source_commit": source,
                     "base": f"{date}~{source[:8]}", "revision": int(smartdns.make_value(recipe, "PKG_RELEASE")) + 3}}}


def fingerprints_for(name, recipe, item, current):
    paths = {
        "fullcone": ["scripts/build-fullcone.sh"],
        "smartdns": ["scripts/build-smartdns.sh"],
        "owut": ["scripts/build-owut.sh", "patches/owut/*.patch", "patches/owut-package/*.patch"],
    }.get(recipe["builder"], [f"scripts/build-{recipe['builder']}.sh"])
    if recipe["builder"] in ("smartdns", "immortalwrt-tools", "owut", "fm350", "pushbot-bark-crypto"):
        paths.append("scripts/sdk-feeds.sh")
    if name == "smartdns-ui":
        paths.append("patches/smartdns-ui/*.patch")
    if name == "fullcone-module":
        paths += ["scripts/build-fullcone-module.sh", "packages/fullcone/fullconenat-nft/Makefile",
                  "packages/fullcone/fullconenat-nft/patches/*.patch"]
    if name == "fullcone-luci":
        paths.append("scripts/build-fullcone-luci.sh")
        paths.extend(sorted(path.relative_to(ROOT).as_posix()
                            for path in ROOT.glob("packages/fullcone/luci-app-fullcone/**/*") if path.is_file()))
    inputs = [item["identity"], current["target"], recipe, packaging_digest(*paths)]
    if changes := runtime_abi_changes(current["commit"], name):
        inputs.append(changes)
    return fingerprint(inputs)


def make_plan(regular, state):
    config = catalog()
    profiles = {}
    targets = config["targets"] if regular else fullcone_targets(config)
    for arch, target in targets.items():
        try:
            profiles[arch] = profile(target, arch)
        except DISCOVERY_ERRORS as error:
            print(f"Deferred {target}: {error}", file=sys.stderr)
    previous = state.get("snapshot_builds", {})
    discovered = {}
    if regular:
        for resolver in (smartdns_inputs, tools_inputs, bark_inputs, owut_inputs):
            try:
                discovered.update(resolver())
            except DISCOVERY_ERRORS as error:
                print(f"Deferred {resolver.__name__}: {error}", file=sys.stderr)
        try:
            discovered.update(fm350_inputs(state))
        except DISCOVERY_ERRORS as error:
            print(f"Deferred FM350 inputs: {error}", file=sys.stderr)
    else:
        discovered.update(fullcone_inputs(profiles))

    wanted, tasks = {}, defaultdict(list)
    upstream = set(state.get("snapshot_upstream", []))
    for name, recipe in config["recipes"].items():
        for arch in recipe["arches"]:
            candidate = discovered.get(slot(name, arch), discovered.get(name))
            if candidate is None or arch not in profiles:
                continue
            identity = slot(name, arch)
            if candidate.get("use_upstream"):
                upstream.add(identity)
                continue
            upstream.discard(identity)
            current = profiles[arch]
            try:
                key = fingerprints_for(name, recipe, candidate, current)
            except DISCOVERY_ERRORS as error:
                print(f"Deferred {identity}: {error}", file=sys.stderr)
                continue
            tag = f"snapshot-build-{name}-{arch}-{key[:20]}"
            if previous.get(identity, {}).get("tag") == tag:
                continue
            wanted[identity] = tag
            try:
                if not tagged_release(tag):
                    tasks[arch].append({**recipe, "name": name, "slot": identity, "key": key,
                                        "tag": tag, "source": candidate["source"]})
            except DISCOVERY_ERRORS as error:
                print(f"Deferred {tag}: {error}", file=sys.stderr)

    live_modules = [r["fullcone"] for r in state.get("releases", []) if r.get("fullcone", {}).get("channel") == "main"]
    stale = any(abi["arch"] in profiles and abi["kernel"] != profiles[abi["arch"]]["kernel"] for abi in live_modules)
    matrix = [{"arch": arch, "profile": profiles[arch], "tasks": rows,
               "module_only": [row["name"] for row in rows] == ["fullcone-module"]} for arch, rows in tasks.items()]
    return {"regular": regular, "wanted": wanted, "upstream": sorted(upstream), "matrix": matrix,
            "kernels": {arch: row["kernel"] for arch, row in profiles.items()},
            "version_floor": state.get("packages", {}),
            "publish": bool(wanted or regular or stale)}


def verified_build(tag):
    release = tagged_release(tag)
    if not release:
        return None
    assets = uploaded_assets(release)
    record = json.loads(verified_asset(assets["build-info.json"], {"repository": REPOSITORY}))
    if record["tag"] != tag:
        raise ValueError(f"Unexpected build tag {tag}")
    for package in record["packages"]:
        if assets[package["file"]]["digest"] != package["digest"]:
            raise ValueError(f"Unexpected APK digest in {tag}")
    record["assets"] = {package["file"]: assets[package["file"]] for package in record["packages"]}
    return record


def update_records(previous, requested, upstream):
    records = dict(previous)
    for identity in upstream:
        records.pop(identity, None)
    for identity, tag in requested.items():
        try:
            fresh = verified_build(tag)
            if fresh and fresh["slot"] == identity:
                records[identity] = fresh
        except DISCOVERY_ERRORS as error:
            print(f"Deferred {tag}: {error}", file=sys.stderr)
    # Keep a new module out of the live set while its changed userspace companion is missing.
    for arch in fullcone_targets(catalog()):
        nft, module = slot("fullcone-nft", arch), slot("fullcone-module", arch)
        if nft in requested and records.get(nft, {}).get("tag") != requested[nft] and module in requested:
            if module in previous:
                records[module] = previous[module]
            else:
                records.pop(module, None)
    return records


def assemble(records, upstream, active_kernels):
    config = catalog()
    recipes = config["recipes"]
    candidates = defaultdict(list)
    for recipe in recipes.values():
        candidates.setdefault(recipe["family"], [])
    for name, recipe in recipes.items():
        for arch in recipe["arches"]:
            identity = slot(name, arch)
            if identity not in upstream:
                candidates[recipe["family"]].append((identity, recipe))

    for family, members in candidates.items():
        if family == "fullcone":
            for arch, target in fullcone_targets(config).items():
                selected = [(identity, recipe) for identity, recipe in members
                            if identity.endswith(f":{arch}") or arch in recipe.get("shared", [])]
                if any(identity not in records for identity, _ in selected):
                    continue
                module = records[slot("fullcone-module", arch)]
                try:
                    kernel = profile(target, arch)["kernel"]
                except DISCOVERY_ERRORS as error:
                    print(f"Deferred FullCone selection for {target}: {error}", file=sys.stderr)
                    kernel = active_kernels.get(arch)
                if module["kernel"] == kernel:
                    yield family, arch, selected
        elif members and all(identity in records for identity, _ in members):
            if family == "smartdns":
                tags = {records[identity]["source"]["tag"] for identity, _ in members
                        if "smartdns-luci:" not in identity}
                if len(tags) != 1:
                    continue
            yield family, None, members


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--regular", action="store_true")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as temporary:
        state = read_state(FEED, PUBLIC_KEY, Path(temporary))
    plan = make_plan(args.regular, state)
    args.output.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    print(f"{sum(len(row['tasks']) for row in plan['matrix'])} Snapshot package builds planned", flush=True)


if __name__ == "__main__":
    main()
