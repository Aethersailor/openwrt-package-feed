#!/usr/bin/env python3
"""Publish upstream APKs as a signed OpenWrt feed."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from html import escape
from http.client import HTTPException
import json
import os
from pathlib import Path
from posixpath import relpath
import re
from shutil import copyfile, rmtree
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import quote

from bark_crypto import UPSTREAM as BARK_CRYPTO_UPSTREAM, resolve_build as resolve_bark_crypto_build
from bluetooth import resolve_build as resolve_bluetooth_build
from build_releases import REPOSITORY
from feed_sources import OPENWRT_DOWNLOADS, VERSION_TAG, download_to, resolve_release, stable_version, verified_asset_to
from feed_state import file_info, generator_digest, read_state, restore_file, retain_previous, write_state
from fm350 import resolve_build as resolve_fm350_build
from fullcone import discover_batches, resolve_batch, source_id as fullcone_source_id, target_kernel
from immortalwrt_feed import SOURCE_TREES as IMMORTALWRT_SOURCES, resolve_immortalwrt_build
from owut import resolve_build as resolve_owut_build
from snapshot_builds import assemble as assemble_snapshots, update_records


APK_IMAGE = "mirror.gcr.io/library/alpine@sha256:28bd5fe8b56d1bd048e5babf5b10710ebe0bae67db86916198a6eec434943f8b"
ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "releases.json"
PUBLISHED_FEED = "https://aethersailor.github.io/openwrt-package-feed"
PACKAGE_ROOT = Path("openwrt/apk")
PACKAGE_FILES = PACKAGE_ROOT / "files"
PACKAGE_NAME_SPEC = '${name}-${hash}.apk'
CHANNELS = ("release", "snapshot")
SOURCE_ERRORS = (ValueError, LookupError, TypeError, OSError, EOFError, HTTPException,
                 tarfile.TarError, subprocess.CalledProcessError)
SUPPLEMENTS = {
    "build:fm350": "LianXia233/luci-app-fm350",
    "snapshot:build:fm350": "LianXia233/luci-app-fm350",
    REPOSITORY: BARK_CRYPTO_UPSTREAM,
    f"snapshot:{REPOSITORY}": BARK_CRYPTO_UPSTREAM,
}


def package_names(release):
    return [release["package"]] if "package" in release else release.get("packages", [])


def package_index_path(channel, arch):
    tree = "release" if channel == "release" else "snapshots"
    return PACKAGE_ROOT / tree / "packages" / arch


def source_channels(source, release_version):
    release = source.release
    if not release:
        return ()
    if "channels" in source.config:
        return tuple(source.config["channels"])
    if batch := release.get("fullcone"):
        version = batch["version"]
    elif "owut_channel" in release:
        version = release["openwrt_version"]
    elif "openwrt_version" in source.config:
        version = source.config["openwrt_version"]
    elif any("{openwrt_stable_" in source.config.get(key, "")
             for key in ("apk_asset_pattern", "apk_archive_pattern")):
        version = release.get("openwrt_version")
    else:
        return CHANNELS

    if version == "SNAPSHOT":
        return ("snapshot",)
    if version in (release_version, release_version.rsplit(".", 1)[0]):
        return CHANNELS if source.config.get("include_snapshot") else ("release",)
    if version and source.config.get("include_snapshot"):
        return ("snapshot",)
    return ()


@cache
def ensure_apk_image():
    if subprocess.run(["docker", "image", "inspect", APK_IMAGE], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode:
        subprocess.run(["docker", "pull", APK_IMAGE], check=True)


def apk(site, *args, key=None, network=False):
    ensure_apk_image()
    command = [
        "docker", "run", "--rm", "--network", "bridge" if network else "none",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--mount", f"type=bind,source={site},target=/feed",
    ]
    if key:
        command += ["--mount", f"type=bind,source={key},target=/signing-key.pem,readonly"]
    command += [APK_IMAGE, "apk", *args]
    result = subprocess.run(command, text=True, capture_output=True)
    if result.stderr:
        spec = args[args.index("--pkgname-spec") + 1] if args[0] == "mkndx" else None
        warning = f"not matching package name specification '{spec}'"
        for line in result.stderr.splitlines():
            if spec and not result.returncode and line.startswith("WARNING: ") and line.endswith(warning):
                continue
            print(line, file=sys.stderr)
    result.check_returncode()
    return result.stdout


def stage_package(site, release, asset, source, raw):
    with tempfile.NamedTemporaryFile(dir=raw, suffix=".apk", delete=False) as staged:
        temporary = Path(staged.name)
    verified_asset_to(asset, source, temporary)
    package = json.loads(apk(site, "adbdump", "--format", "json", f"/feed/{temporary.relative_to(site)}"))["info"]
    name, version, arch = package["name"], package["version"], package["arch"]
    expected_names = package_names(release)
    if name != asset.get("apk_name", name) or (expected_names and name not in expected_names):
        raise ValueError(f"Unexpected package identity in {asset['name']}: {name} {version}")
    filename = Path(f"{name}-{version}.apk").name
    target_arch = asset.get("apk_arch") or source.get("apk_arch", arch)
    if "apk_info" in asset:
        if any(package.get(key) != value for key, value in asset["apk_info"].items()):
            raise ValueError(f"APK metadata differs from its batch manifest: {asset['name']}")
    elif "build_architectures" in release:
        target_arch, _, asset_filename = asset["name"].partition("--")
        if target_arch not in release["build_architectures"] or asset_filename != filename:
            raise ValueError(f"Unexpected build identity in {asset['name']}: {name} {version} {arch}")
    elif "build_version" in release:
        if version != release["build_version"]:
            raise ValueError(f"Unexpected package version in {asset['name']}: {version}")
    elif expected_names:
        tag_version = VERSION_TAG.fullmatch(release["tag"])[1]
        version_pattern = re.escape(tag_version)
        if "-r" not in tag_version and "package_commit" not in release:
            version_pattern += r"-r\d+"
        if not re.fullmatch(version_pattern, version):
            raise ValueError(f"Unexpected package version in {asset['name']}: {version}")
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9_.-]+", target_arch)
        or arch not in ("noarch", target_arch)
        or release.get("architecture", target_arch) != target_arch
    ):
        raise ValueError(f"Invalid architecture in {asset['name']}: {arch}")
    arch = target_arch

    temporary.chmod(0o644)
    return arch, name, version, filename, temporary


def place_package(incoming, release, asset, staged, published):
    arch, name, version, filename, temporary = staged
    directory = incoming / arch
    destination = directory / filename
    if owner := published.get(destination):
        if owner is not release or package_names(release) or "archive_key" in asset:
            raise ValueError(f"Duplicate package {name} for {arch}")
        # A Release may contain two builds that declare the same APK architecture.
        if asset["name"].endswith((f"_{arch}.apk", f"-{arch}.apk")):
            temporary.replace(destination)
        else:
            temporary.unlink()
        return None

    directory.mkdir(parents=True, exist_ok=True)
    temporary.rename(destination)
    published[destination] = release
    print(f"{arch}: {name} {version}", flush=True)
    return destination


def add_shared_packages(architectures):
    shared = architectures.pop("noarch", [])
    if not shared:
        return

    for arch, entries in architectures.items():
        names = {name for name, _, _ in entries}
        for name, version, path in shared:
            if name in names:
                raise ValueError(f"Duplicate package {name} for {arch}")
            entries.append((name, version, path))


def write_index(site, key, index_path, files):
    # Staged filenames use versions. Published filenames use index digests.
    package_name_spec = f"{relpath(PACKAGE_FILES.as_posix(), index_path.parent.as_posix())}/{PACKAGE_NAME_SPEC}"
    apk(site, "mkndx", "--allow-untrusted", "--sign-key", "/signing-key.pem",
        "--pkgname-spec", package_name_spec, "--output", f"/feed/{index_path.as_posix()}",
        *(f"/feed/{package.relative_to(site).as_posix()}" for package in files), key=key)


def index_packages(site, key, path, arch, entries, published_files):
    directory = site / path
    directory.mkdir(parents=True)
    index_path = path / "packages.adb"
    write_index(site, key, index_path, (package for _, _, package in entries))
    packages = json.loads(apk(site, "adbdump", "--format", "json", f"/feed/{index_path.as_posix()}"))["packages"]
    versions = {package["name"]: package["version"] for package in packages}
    # The ImageBuilder manifest uses libnftnl without the ABI suffix.
    if "libnftnl11" in versions:
        versions.setdefault("libnftnl", versions["libnftnl11"])

    staged_paths = {(name, version): path for name, version, path in entries}
    files = []
    sizes_match = True
    for package in packages:
        name = package["name"]
        staged = staged_paths[name, package["version"]]
        filename = Path(f"{name}-{package['hashes']}.apk").name
        relative = PACKAGE_FILES / filename
        destination = site / relative
        if not destination.exists():
            copyfile(staged, destination)
        published_files[staged] = relative
        files.append(destination)
        sizes_match = sizes_match and destination.stat().st_size == package["file-size"]

    if not sizes_match:
        # APKs with the same identity can have different signature bytes.
        write_index(site, key, index_path, files)

    index = {"version": 2, "architecture": arch, "packages": dict(sorted(versions.items()))}
    (directory / "index.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")


def source_archive_path(release):
    name = release["repository"].split("/")[-1]
    tag = quote(release["tag"], safe="")
    return f"sources/{name}-{tag}.tar.gz"


def stage_source_archive(site, release, source):
    url = f"https://api.github.com/repos/{release['repository']}/tarball/{release['source_commit']}"
    headers = {"Authorization": f"Bearer {os.environ[source['read_token_env']]}"}
    destination = site / source_archive_path(release)
    destination.parent.mkdir(parents=True, exist_ok=True)
    download_to(url, destination, headers)


def write_site_home(site, releases, feeds, failed, release_version):
    release_links = []
    fullcone_links = []
    for item in releases:
        repo, tag = item["repository"], item["tag"]
        if batch := item.get("fullcone"):
            module_tag = item.get("builds", {}).get(f"fullcone-module:{batch['arch']}", tag)
            url = f"https://github.com/{repo}/releases/tag/{quote(module_tag, safe='')}"
            channel = "snapshot" if batch["version"] == "SNAPSHOT" else "release"
            path = quote(package_index_path(channel, batch["arch"]).as_posix())
            label = f"OpenWrt {batch['version']} · {batch['target']} · {batch['revision']}"
            fullcone_links.append(
                f'<li>{escape(label)} · <code>{escape(batch["kernel"])}</code>'
                f' · <a href="{escape(path)}/packages.adb">APK 索引</a>'
                f' · <a href="{escape(url)}">上游发布</a></li>'
            )
            continue
        if builds := item.get("builds"):
            label = "、".join(package_names(item))
            links = " · ".join(
                f'<a href="https://github.com/{escape(repo)}/releases/tag/{quote(build, safe="")}">{escape(slot)}</a>'
                for slot, build in sorted(builds.items())
            )
            release_links.append(f'<li>{escape(label)} · {links}</li>')
            continue
        if "source_commit" in item:
            url = quote(source_archive_path(item))
            label = f"{repo.split('/')[-1]} {tag} 源码"
        elif "build_tag" in item:
            url = f"https://github.com/{repo}/releases/tag/{item['build_tag']}"
            architectures = ", ".join(item.get("build_architectures") or [item["architecture"]])
            label = f"{package_names(item)[0]} {tag} ({architectures})"
            if "owut_channel" in item:
                label = f"owut {tag} · OpenWrt {item['openwrt_version']}"
            release_links.append(
                f'<li><a href="{escape(url)}">{escape(label)}</a>'
                f' · <a href="{escape(item["build_source"])}">对应源码</a></li>'
            )
            continue
        elif "package_commit" in item:
            url = f"https://github.com/{repo}/tree/{item['package_commit']}/{item['package_directory']}"
            label = f"{repo.split('/')[-1]} {item['package_directory']} {tag}"
        elif "build_architectures" in item:
            url = f"https://github.com/{repo}/releases/tag/{tag}"
            label = item["packages"][0]
        elif "apk_repository_url" in item:
            url = item["apk_repository_url"]
            label = f"ImmortalWrt {tag} · {item['source_id'].split(':', 1)[1]}"
        else:
            url = f"https://github.com/{repo}/releases/tag/{quote(tag, safe='')}"
            label = f"{repo.split('/')[-1]} {tag}"
        release_links.append(f'<li><a href="{escape(url)}">{escape(label)}</a></li>')
    releases_html = "\n".join(release_links)
    feed_links = []
    for channel, label in (("release", f"OpenWrt {release_version}"), ("snapshot", "OpenWrt SNAPSHOT")):
        feed_links.append(f'<h3>{escape(label)}</h3><ul>')
        for arch in sorted(feeds[channel]):
            relative = package_index_path(channel, arch).as_posix()
            feed_links.append(
                f'<li><a href="{escape(relative)}/packages.adb">{escape(arch)}</a>'
                f' · <a href="{escape(relative)}/index.json">版本索引</a></li>'
            )
        feed_links.append("</ul>")
    feed_links_html = "\n".join(feed_links)
    fullcone_html = ""
    if fullcone_links:
        fullcone_html = (
            '<h2 id="fullcone">FullCone</h2>\n'
            '<p>FullCone 收录在对应固件和架构的通用源中。</p>\n'
            '<ul>\n' + "\n".join(fullcone_links) + '\n</ul>\n'
        )
    stale = {release["source_id"]: release["tag"] for release in releases}
    failures_html = ""
    if failed:
        items = "".join(f'<li>{escape(name)} · {escape(stale.get(name, "尚无已发布版本"))}</li>' for name in sorted(failed))
        failures_html = f'<h2>上次发布时等待恢复的来源</h2><ul>{items}</ul>\n'
    (site / "index.html").write_text(
        '<!doctype html>\n<html lang="zh-CN">\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<title>Aethersailor OpenWrt Package Feed</title>\n'
        '<h1>Aethersailor OpenWrt Package Feed</h1>\n'
        '<p>面向官方 OpenWrt 主线 SNAPSHOT 和最新稳定版的第三方 APK 软件源。软件索引按固件和架构发布并签名。</p>\n'
        '<p><a href="https://github.com/Aethersailor/openwrt-package-feed#readme">安装说明</a>'
        ' · <a href="keys/aethersailor-feed.pem">签名公钥</a>'
        ' · <a href="https://github.com/Aethersailor/openwrt-package-feed/actions/workflows/publish-feed.yml">最近同步检查</a></p>\n'
        f'{failures_html}{fullcone_html}<h2>软件发布与对应源码</h2>\n<ul>\n{releases_html}\n</ul>\n'
        f'<h2>APK 软件源</h2>\n{feed_links_html}\n</html>\n',
        encoding="utf-8",
    )


@dataclass
class Source:
    id: str
    config: dict
    previous: dict | None
    release: dict | None = None
    assets: list | None = None
    failed: bool = False
    entries: list | None = None
    # Maps members of a verified upstream archive to their staged APKs.
    archive_paths: dict | None = None

    def fallback(self, error):
        print(f"Source {self.id}: {error}; retrying next run", file=sys.stderr, flush=True)
        self.failed = True
        self.release = self.previous
        if self.release:
            self.id = self.release["source_id"]
        self.entries = None
        self.archive_paths = None


def build_resolvers(by_id):
    return {
        "build:fm350": lambda: resolve_fm350_build(by_id["LianXia233/luci-app-fm350"].release),
        "build:bluetooth": resolve_bluetooth_build,
        "build:owut": lambda: resolve_owut_build("release"),
        "build:owut:snapshot": lambda: resolve_owut_build("snapshot"),
        # Preserve the source ID used by the signed feed for the previous APK.
        REPOSITORY: lambda: resolve_bark_crypto_build(by_id[BARK_CRYPTO_UPSTREAM].release),
    }


def resolve_fullcone_sources(config, old, release_version):
    groups = {(channel, target): [] for channel in ("release", "main") for target in config["targets"]}
    discovery_error = None
    try:
        groups.update(discover_batches(config, release_version))
    except SOURCE_ERRORS as error:
        discovery_error = error

    sources = []
    for (channel, target), items in groups.items():
        version = release_version if channel == "release" else "SNAPSHOT"
        previous = [r for r in old.values() if "fullcone" in r
                    and (r["fullcone"]["version"], r["fullcone"]["target"]) == (version, target)]
        try:
            kernel = target_kernel(version, target)
            previous = [r for r in previous if r["fullcone"]["kernel"] == kernel]
            for data, firmware in items:
                if result := resolve_batch(config, data, channel, target, firmware, kernel):
                    release, assets = result
                    source_id = fullcone_source_id(release["fullcone"])
                    release["source_id"] = source_id
                    last_good = old.get(source_id) or next(iter(previous), None)
                    sources.append(Source(source_id, config, last_good, release=release, assets=assets))
                    break
            else:
                raise ValueError(discovery_error or f"no published batch for {version} {target} {kernel}")
        except SOURCE_ERRORS as error:
            source = Source(f"fullcone:{channel}:{target}", config, next(iter(previous), None))
            source.fallback(error)
            sources.append(source)
    return sources


def resolve_sources(previous, work, release_version, reuse_local=False):
    old = {release["source_id"]: release for release in previous.get("releases", [])}
    sources = []
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    for config in catalog["releases"]:
        source_id = config.get("source_id", config["repository"])
        source = Source(source_id, config, old.get(source_id))
        try:
            source.release, source.assets = resolve_release(config, previous=source.previous,
                                                          feed_url=PUBLISHED_FEED, work_dir=work)
            source.release["source_id"] = source_id
        except SOURCE_ERRORS as error:
            source.fallback(error)
        sources.append(source)

    if reuse_local:
        # During migration these are the existing formal-release artifacts.
        # Their Snapshot replacements are selected from the verified build records.
        local = {f"immortalwrt:{name}" for name in IMMORTALWRT_SOURCES}
        local.update(build_resolvers({}))
        for release in old.values():
            source_id = release["source_id"]
            if source_id in local:
                sources.append(Source(source_id, {"repository": release["repository"], "channels":
                                      previous["channels"][source_id]}, release, release=release))
        if config := catalog.get("openwrt_fullcone"):
            sources.extend(resolve_fullcone_sources(config, old, release_version))
        return sources

    if catalog.get("immortalwrt_tools"):
        try:
            groups = resolve_immortalwrt_build()
            build_error = None
        except SOURCE_ERRORS as error:
            build_error = error
        for name in IMMORTALWRT_SOURCES:
            # Keep source IDs so the signed feed can retain the last good APKs.
            source_id = f"immortalwrt:{name}"
            source = Source(source_id, {"repository": REPOSITORY}, old.get(source_id))
            if build_error is None:
                source.release, source.assets = groups[name]
                source.release["source_id"] = source_id
            else:
                source.fallback(build_error)
            sources.append(source)

    by_id = {source.id: source for source in sources}
    for source_id, resolve in build_resolvers(by_id).items():
        source = Source(source_id, {"repository": REPOSITORY}, old.get(source_id))
        try:
            result = resolve()
            if not result:
                raise ValueError("no matching published build")
            source.release, source.assets = result
            source.release["source_id"] = source_id
        except SOURCE_ERRORS as error:
            source.fallback(error)
        sources.append(source)
    if config := catalog.get("openwrt_fullcone"):
        sources.extend(resolve_fullcone_sources(config, old, release_version))
    return sources


def cached_sources(previous, kernels):
    sources = []
    pending = set(previous.get("failed_sources", []))
    for release in previous["releases"]:
        if release["source_id"].startswith("snapshot:"):
            continue
        batch = release.get("fullcone", {})
        if batch.get("channel") == "main" and kernels.get(batch["arch"], batch["kernel"]) != batch["kernel"]:
            continue
        source_id = release["source_id"]
        sources.append(Source(source_id, {"repository": release["repository"], "channels":
                              previous["channels"][source_id]}, release, release=release, failed=source_id in pending))
    return sources


def snapshot_sources(sources, previous, records, upstream, release_version):
    old = {release["source_id"]: release for release in previous.get("releases", [])}
    active_kernels = {batch["arch"]: batch["kernel"] for release in old.values()
                      if (batch := release.get("fullcone", {})).get("channel") == "main"}
    managed = []
    for family, arch, members in assemble_snapshots(records, upstream, active_kernels):
        source_id = f"snapshot:fullcone:{arch}" if arch else f"snapshot:{family}"
        assets = []
        tags = {}
        for identity, recipe in members:
            record = records[identity]
            tags[identity] = record["tag"]
            for package in record["packages"]:
                asset = {**record["assets"][package["file"]], "apk_name": package["name"],
                         "apk_info": {key: package[key] for key in ("name", "arch", "version")}}
                if package["depends"]:
                    asset["apk_info"]["depends"] = package["depends"]
                arches = [arch] if arch else recipe.get("shared", [record["arch"]])
                assets.extend({**asset, "apk_arch": selected} for selected in arches)
        tag = sha256(json.dumps(tags, sort_keys=True).encode()).hexdigest()[:16]
        release = {"repository": REPOSITORY, "source_id": source_id, "tag": f"snapshot-{family}-{tag}",
                   "packages": sorted({asset["apk_name"] for asset in assets}), "builds": tags}
        last = old.get(source_id)
        if family == "fullcone":
            module = records[f"fullcone-module:{arch}"]
            release["fullcone"] = {"channel": "main", "version": "SNAPSHOT",
                                   **{key: module[key] for key in ("arch", "target", "revision", "kernel")}}
            if last and last["fullcone"]["kernel"] != module["kernel"]:
                last = None
        managed.append(Source(source_id, {"repository": REPOSITORY, "channels": ("snapshot",),
                                          "replaces": (family, arch)}, last, release=release, assets=assets))
    return sources + managed


def use_snapshot_replacements(sources, release_version):
    # Legacy sources continue supplying the formal release during migration.
    replacements = {tuple(source.config["replaces"]) for source in sources
                    if source.release and "replaces" in source.config}
    for source in sources:
        if "replaces" in source.config:
            continue
        family = "smartdns" if source.id == "Aethersailor/smartdns-openwrt-build:release" else source.id
        batch = (source.release or {}).get("fullcone", {})
        arch = batch.get("arch") if batch.get("channel") == "main" else None
        if source.id.startswith("fullcone:main:"):
            target = source.id.removeprefix("fullcone:main:")
            arch = source.config.get("targets", {}).get(target)
        if arch:
            family = "fullcone"
        if (family, arch) in replacements:
            channels = tuple(
                channel for channel in source_channels(source, release_version) if channel != "snapshot"
            )
            source.config = {**source.config, "channels": channels}
            if not channels:
                source.failed = False


def stage_source(site, source, raw, workers):
    raw.mkdir(exist_ok=True)
    owners, entries, archive_paths = {}, [], {}

    def stage(asset):
        return stage_package(site, source.release, asset, source.config, raw)

    # Wait for every worker before deleting the directory on a failed source.
    futures = [workers.submit(stage, asset) for asset in source.assets]
    try:
        for asset, future in zip(source.assets, futures):
            staged = future.result()
            path = place_package(raw, source.release, asset, staged, owners)
            if path:
                arch, name, version, _, _ = staged
                entries.append((arch, name, version, path))
                if "archive_key" in asset:
                    archive_paths[asset["archive_key"]] = path
        missing = set(package_names(source.release)) - {name for _, name, _, _ in entries}
        if missing:
            raise ValueError(f"Missing APKs: {sorted(missing)}")
        if "fullcone" in source.release or source.id.startswith("snapshot:"):
            key_name = "aethersailor-feed.pem" if source.id.startswith("snapshot:") else "openwrt-fullcone.pem"
            public_key = ROOT / "keys" / key_name
            copyfile(public_key, raw / public_key.name)
            apk(site, "--keys-dir", f"/feed/{raw.relative_to(site).as_posix()}", "verify",
                *(f"/feed/{path.relative_to(site).as_posix()}" for _, _, _, path in entries))
        if "source_commit" in source.release:
            stage_source_archive(raw, source.release, source.config)
        source.entries = entries
        source.archive_paths = archive_paths
    finally:
        for future in futures:
            future.cancel()
        wait(futures)


def restore_source(site, source, previous, workers):
    stored = previous["packages"][source.id]
    paths = {item["path"] for item in stored}
    if "source_commit" in source.release:
        relative = source_archive_path(source.release)
        restore_file(site, PUBLISHED_FEED, relative, previous["snapshots"][relative])
    # Keep APKs restored from the old layout out of the published site.
    restored = site / ".incoming" / "restored"
    futures = {path: workers.submit(restore_file, site if Path(path).parent == PACKAGE_FILES else restored,
                                   PUBLISHED_FEED, path, previous["blobs"][path]) for path in paths}
    wait(futures.values())
    source.entries = [(item["arch"], item["name"], item["version"], futures[item["path"]].result())
                      for item in stored]
    if "archives" in source.release:
        source.archive_paths = {member: futures[path].result()
                                for member, path in source.previous["archives"]["paths"].items()}


def logical_release(release):
    if not release or "archives" not in release:
        return release
    archive = {k: v for k, v in release["archives"].items() if k not in ("paths", "published_digests")}
    return {**release, "archives": archive}


def current_state(sources, previous, fingerprint, release_version):
    active = [source for source in sources if source_channels(source, release_version)]
    return {
        "generator": fingerprint,
        "openwrt_release": release_version,
        "package_name_spec": PACKAGE_NAME_SPEC,
        "releases": [source.release for source in active],
        "channels": {source.id: source_channels(source, release_version) for source in active},
        "failed_sources": sorted(source.id for source in sources if source.failed),
        "inputs": {s.id: previous.get("inputs", {}).get(s.id) if s.failed else fingerprint for s in active},
    }


def matches_previous(state, previous):
    return (all(state[key] == previous.get(key) for key in ("generator", "openwrt_release", "package_name_spec", "inputs",
                                                           "snapshot_builds", "snapshot_upstream"))
            and {key: list(value) for key, value in state["channels"].items()} == previous.get("channels")
            and [logical_release(r) for r in state["releases"]]
            == [logical_release(r) for r in previous.get("releases", [])])


def report_health(sources):
    failed = [s for s in sources if s.failed]
    lines = [f"Checked {len(sources)} sources. {len(failed)} pending automatic retry."]
    for source in failed:
        serving = source.release["tag"] if source.release else "no published version"
        lines.append(f"- {source.id} — {serving}")
    message = "\n".join(lines)
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            print(message, file=output)


def claim_packages(sources, previous):
    # Compare against last-good ownership before accepting changes. An update
    # that overlaps an existing source must not evict that source's old APK.
    def identities(entries):
        return [(arch, name, version) for arch, name, version, *_ in entries]

    def old_entries(source):
        return [(p["arch"], p["name"], p["version"]) for p in previous.get("packages", {}).get(source.id, [])]

    old = {s.id: old_entries(s) for s in sources}
    owners = defaultdict(list)
    for source in sources:
        for arch, name, version in old[source.id]:
            owners[name].append((source.id, arch, version))
    for source in sources:
        if source.entries is None:
            continue
        proposed = identities(source.entries)
        conflict = None
        for arch, name, version in proposed:
            for owner, other_arch, other_version in owners[name]:
                if owner == source.id:
                    continue
                if SUPPLEMENTS.get(owner) == source.id or SUPPLEMENTS.get(source.id) == owner:
                    continue
                if (arch == other_arch and version == other_version) or (arch != other_arch and "noarch" in (arch, other_arch)):
                    conflict = f"{name} conflicts with {owner} for {arch}"
                    break
            if conflict:
                break
        arches = defaultdict(set)
        for arch, name, _ in proposed:
            arches[name].add(arch)
        if conflict or any("noarch" in group and len(group) > 1 for group in arches.values()):
            source.fallback(conflict or "conflicting architecture-specific and noarch packages")
            continue
        for name in {n for _, n, _ in old[source.id]}:
            owners[name] = [claim for claim in owners[name] if claim[0] != source.id]
        for arch, name, version in proposed:
            owners[name].append((source.id, arch, version))


def collect_packages(site, sources, previous, workers, release_version):
    feeds = {channel: defaultdict(list) for channel in CHANNELS}
    packages = {}
    native = defaultdict(set)
    snapshots = {}
    for index, source in enumerate(sources):
        channels = source_channels(source, release_version)
        if not channels:
            continue
        if source.entries is None:
            try:
                restore_source(site, source, previous, workers)
            except SOURCE_ERRORS:
                if source.failed or source.assets is None:
                    raise
                # Cached bytes disappeared while upstream is available.
                stage_source(site, source, site / ".incoming" / str(index), workers)
        packages[source.id] = source.entries
        for arch, name, version, path in source.entries:
            if source.id in SUPPLEMENTS.values():
                native[source.id].add((arch, name))
            if (arch, name) not in native[SUPPLEMENTS.get(source.id)]:
                for channel in channels:
                    feeds[channel][arch].append((name, version, path))
        if "source_commit" in source.release:
            relative = source_archive_path(source.release)
            staged = site / ".incoming" / str(index) / relative
            if staged.is_file() and not source.failed:
                (site / relative).parent.mkdir(parents=True, exist_ok=True)
                staged.replace(site / relative)
            snapshots[relative] = file_info(site / relative)
    arches = {arch for feed in feeds.values() for arch in feed if arch != "noarch"}
    for feed in feeds.values():
        if "noarch" in feed:
            for arch in arches:
                feed.setdefault(arch, [])
        add_shared_packages(feed)
    if not any(feeds.values()):
        raise ValueError("No packages available for publication")
    return feeds, packages, snapshots


def publish(site, sources, previous, state, key, workers):
    release_version = state["openwrt_release"]
    feeds, packages, snapshots = collect_packages(site, sources, previous, workers, release_version)
    public = site / "keys/aethersailor-feed.pem"
    public.parent.mkdir()
    subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", public], check=True)
    if public.read_bytes() != (ROOT / "keys" / public.name).read_bytes():
        raise ValueError("Signing secret does not match the published feed key")
    published = {}
    (site / PACKAGE_FILES).mkdir(parents=True, exist_ok=True)
    for channel, feed in feeds.items():
        for arch, entries in sorted(feed.items()):
            path = package_index_path(channel, arch)
            index_packages(site, key, path, arch, entries, published)
    # The native FM350 package can take over an architecture temporarily. Keep
    # the verified supplemental binary available if upstream drops it again.
    for _, name, _, path in packages.get("build:fm350", []):
        if path not in published:
            if path.parent == site / PACKAGE_FILES:
                relative = path.relative_to(site)
            else:
                digest = file_info(path)["digest"].removeprefix("sha256:")
                relative = PACKAGE_FILES / f"{name}-{digest}.apk"
                copyfile(path, site / relative)
            published[path] = relative
    blobs = {p.as_posix(): file_info(site / p) for p in set(published.values())}
    for source in sources:
        if source.id not in packages:
            continue
        if source.archive_paths:
            archive = source.release["archives"]
            archive.pop("published_digests", None)
            for member, path in source.archive_paths.items():
                relative = published[path].as_posix()
                archive["paths"][member] = relative
                if blobs[relative]["digest"] != source.release["assets"][member]:
                    archive.setdefault("published_digests", {})[member] = blobs[relative]["digest"]
        elif source.release and "archives" in source.release:
            source.release["archives"] = source.previous["archives"]
    state.update(
        packages={source_id: [dict(arch=arch, name=name, version=version, path=published[p].as_posix())
                              for arch, name, version, p in entries]
                  for source_id, entries in packages.items()},
        blobs=blobs, snapshots=snapshots,
    )
    rmtree(site / ".incoming")
    write_site_home(site, state["releases"], feeds, state["failed_sources"], release_version)
    state["retained"] = retain_previous(site, PUBLISHED_FEED, previous, blobs, state, PACKAGE_FILES)
    write_state(site, state, key)
    size = sum(p.stat().st_size for p in site.rglob("*") if p.is_file())
    indexes = sum(map(len, feeds.values()))
    print(f"Published candidate: {len(blobs)} unique APKs, {indexes} signed indexes, {size:,} bytes")


def build(output, force, work, plan=None):
    signing_key = os.environ.pop("APK_SIGNING_KEY", None)
    public_key = ROOT / "keys/aethersailor-feed.pem"
    previous = read_state(PUBLISHED_FEED, public_key, work)
    hourly = plan is not None and not plan["regular"] and "channels" in previous
    release_version = previous["openwrt_release"] if hourly else stable_version(OPENWRT_DOWNLOADS)
    reuse_local = (previous.get("snapshot_builds") and previous.get("channels")
                   and previous["openwrt_release"] == release_version)
    sources = cached_sources(previous, plan["kernels"]) if hourly else resolve_sources(
        previous, work, release_version, reuse_local=reuse_local,
    )
    records = previous.get("snapshot_builds", {})
    upstream = previous.get("snapshot_upstream", [])
    if plan is not None:
        upstream = plan["upstream"]
        records = update_records(records, plan["wanted"], upstream)
    if records:
        sources = snapshot_sources(sources, previous, records, upstream, release_version)
    fingerprint = generator_digest(ROOT, CATALOG)
    def state_from_sources():
        return {**current_state(sources, previous, fingerprint, release_version),
                "snapshot_builds": records, "snapshot_upstream": upstream}

    state = state_from_sources()
    if not force and matches_previous(state, previous):
        print("Published APKs already match the configured sources.")
        report_health(sources)
        return

    site = work / "site"
    incoming = site / ".incoming"
    incoming.mkdir(parents=True)
    with ThreadPoolExecutor(max_workers=6) as workers:
        for index, source in enumerate(sources):
            if source.failed or source.assets is None or not source_channels(source, release_version):
                continue
            same = logical_release(source.release) == logical_release(source.previous)
            if (not force and same and previous.get("packages", {}).get(source.id)
                    and previous.get("inputs", {}).get(source.id) == fingerprint):
                continue
            try:
                stage_source(site, source, incoming / str(index), workers)
            except SOURCE_ERRORS as error:
                source.fallback(error)
        use_snapshot_replacements(sources, release_version)
        for channel in CHANNELS:
            claim_packages([source for source in sources if channel in source_channels(source, release_version)],
                           previous)
        report_health(sources)
        if not previous and any(s.failed for s in sources):
            raise ValueError("Cannot bootstrap trusted state while configured sources are unavailable")
        state = state_from_sources()
        if not force and matches_previous(state, previous):
            print("No package changes to deploy.")
            return
        key = work / "private.pem"
        key.touch(mode=0o600)
        if not signing_key:
            raise ValueError("APK_SIGNING_KEY is required to publish a changed feed")
        key.write_text(signing_key.rstrip() + "\n", encoding="ascii")
        publish(site, sources, previous, state, key, workers)
    site.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--force", action="store_true", help="Rebuild an unchanged feed")
    parser.add_argument("--snapshot-plan", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".apk-feed-", dir=output.parent) as temp:
        plan = json.loads(args.snapshot_plan.read_text(encoding="utf-8")) if args.snapshot_plan else None
        build(output, args.force, Path(temp), plan)


if __name__ == "__main__":
    main()
