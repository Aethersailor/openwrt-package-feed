#!/usr/bin/env python3
"""Publish upstream APKs as a signed OpenWrt feed."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import cache
from html import escape
from http.client import HTTPException
import json
import os
from pathlib import Path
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
from feed_sources import VERSION_TAG, download_to, resolve_release, verified_asset_to
from feed_state import file_info, generator_digest, read_state, restore_file, retain_previous, write_state
from fm350 import resolve_build as resolve_fm350_build
from fullcone import discover_batches, index_path as fullcone_index_path, resolve_batch
from immortalwrt_feed import SOURCE_TREES as IMMORTALWRT_SOURCES, resolve_immortalwrt_build
from owut import index_path as owut_index_path
from owut import resolve_build as resolve_owut_build


APK_IMAGE = "mirror.gcr.io/library/alpine@sha256:28bd5fe8b56d1bd048e5babf5b10710ebe0bae67db86916198a6eec434943f8b"
ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "releases.json"
PUBLISHED_FEED = "https://aethersailor.github.io/openwrt-package-feed"
PACKAGE_ROOT = Path("immortalwrt/apk/packages")
PACKAGE_FILES = PACKAGE_ROOT / "files"
PACKAGE_NAME_SPEC = f"../{PACKAGE_FILES.name}/" + '${name}-${hash}.apk'
SOURCE_ERRORS = (ValueError, LookupError, TypeError, OSError, EOFError, HTTPException,
                 tarfile.TarError, subprocess.CalledProcessError)


def package_names(release):
    return [release["package"]] if "package" in release else release.get("packages", [])


def has_dedicated_index(release):
    return "fullcone" in release or "owut_channel" in release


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
        warning = f"not matching package name specification '{PACKAGE_NAME_SPEC}'"
        for line in result.stderr.splitlines():
            if args[0] == "mkndx" and not result.returncode and line.startswith("WARNING: ") and line.endswith(warning):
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
    apk(site, "mkndx", "--allow-untrusted", "--sign-key", "/signing-key.pem",
        "--pkgname-spec", PACKAGE_NAME_SPEC, "--output", index_path,
        *(f"/feed/{package.relative_to(site).as_posix()}" for package in files), key=key)


def index_packages(site, key, path, arch, entries, published_files, *, version_aliases=()):
    directory = site / path
    directory.mkdir(parents=True)
    package_files = path.parent / PACKAGE_FILES.name
    (site / package_files).mkdir(exist_ok=True)
    index_path = f"/feed/{(path / 'packages.adb').as_posix()}"
    write_index(site, key, index_path, (package for _, _, package in entries))
    packages = json.loads(apk(site, "adbdump", "--format", "json", index_path))["packages"]
    versions = {package["name"]: package["version"] for package in packages}
    versions.update({alias: versions[name] for alias, name in version_aliases})

    staged_paths = {(name, version): path for name, version, path in entries}
    files = []
    sizes_match = True
    for package in packages:
        name = package["name"]
        staged = staged_paths[name, package["version"]]
        filename = Path(f"{name}-{package['hashes']}.apk").name
        relative = package_files / filename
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


def write_site_home(site, releases, feeds, failed):
    release_links = []
    fullcone_links = []
    for item in releases:
        repo, tag = item["repository"], item["tag"]
        if batch := item.get("fullcone"):
            url = f"https://github.com/{repo}/releases/tag/{quote(tag, safe='')}"
            path = quote(fullcone_index_path(batch).as_posix())
            label = f"OpenWrt {batch['version']} · {batch['target']} · {batch['revision']}"
            fullcone_links.append(
                f'<li>{escape(label)} · <code>{escape(batch["kernel"])}</code>'
                f' · <a href="{escape(path)}/packages.adb">APK 索引</a>'
                f' · <a href="{escape(url)}">上游发布</a></li>'
            )
            continue
        if "source_commit" in item:
            url = quote(source_archive_path(item))
            label = f"{repo.split('/')[-1]} {tag} 源码"
        elif "build_tag" in item:
            url = f"https://github.com/{repo}/releases/tag/{item['build_tag']}"
            label = f"{package_names(item)[0]} {tag} ({item['architecture']})"
            index_link = ""
            if channel := item.get("owut_channel"):
                label = f"owut {tag} · OpenWrt {item['openwrt_version']}"
                path = owut_index_path(channel).as_posix()
                index_link = f' · <a href="{escape(path)}/packages.adb">APK 索引</a>'
            release_links.append(
                f'<li><a href="{escape(url)}">{escape(label)}</a>'
                f' · <a href="{escape(item["build_source"])}">对应源码</a>{index_link}</li>'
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
    for arch in sorted(feeds):
        relative = (PACKAGE_ROOT / arch).as_posix()
        feed_links.append(
            f'<li><a href="{escape(relative)}/packages.adb">{escape(arch)}</a>'
            f' · <a href="{escape(relative)}/index.json">版本索引</a></li>'
        )
    feed_links_html = "\n".join(feed_links)
    fullcone_html = ""
    if fullcone_links:
        fullcone_html = (
            '<h2 id="fullcone">FullCone</h2>\n'
            '<p><a href="https://github.com/Aethersailor/openwrt-package-feed#fullcone">添加 FullCone 软件源</a></p>\n'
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
        '<p>面向官方 OpenWrt 主线 SNAPSHOT 和最新稳定版的第三方 APK 软件源。软件索引按架构发布并签名。</p>\n'
        '<p><a href="https://github.com/Aethersailor/openwrt-package-feed#readme">安装说明</a>'
        ' · <a href="keys/aethersailor-feed.pem">签名公钥</a>'
        ' · <a href="https://github.com/Aethersailor/openwrt-package-feed/actions/workflows/publish-feed.yml">最近同步检查</a></p>\n'
        f'{failures_html}{fullcone_html}<h2>软件发布与对应源码</h2>\n<ul>\n{releases_html}\n</ul>\n'
        f'<h2>按架构浏览软件源</h2>\n<ul>\n{feed_links_html}\n</ul>\n</html>\n',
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
        self.entries = None
        self.archive_paths = None


def build_resolvers(by_id):
    return {
        "build:fm350": lambda: resolve_fm350_build(by_id["LianXia233/luci-app-fm350"].release),
        "build:bluetooth": resolve_bluetooth_build,
        # Keep the shared legacy APK until the first OpenWrt release build is available.
        "build:owut": lambda: resolve_owut_build("release"),
        "build:owut:snapshot": lambda: resolve_owut_build("snapshot"),
        # Preserve the source ID used by the signed feed for the previous APK.
        REPOSITORY: lambda: resolve_bark_crypto_build(by_id[BARK_CRYPTO_UPSTREAM].release),
    }


def resolve_fullcone_sources(config, old):
    previous = {release["tag"]: release for release in old.values() if "fullcone" in release}

    def unavailable(releases, source_id, error):
        for release in releases or [None]:
            source = Source(release["source_id"] if release else source_id, config, release)
            source.fallback(error)
            yield source

    try:
        groups = list(discover_batches(config))
    except SOURCE_ERRORS as error:
        return list(unavailable(list(previous.values()), "fullcone", error))

    sources = {}
    for channel, target, items in groups:
        if not items:
            releases = [r for r in previous.values()
                        if (r["fullcone"]["channel"], r["fullcone"]["target"]) == (channel, target)]
            for source in unavailable(releases, f"fullcone:{channel}:{target}", "no published batch"):
                sources[source.id] = source
        for data, firmware in items:
            tag = data["tag_name"]
            last_good = previous.get(tag)
            source = Source(last_good["source_id"] if last_good else f"fullcone:{tag}", config, last_good)
            try:
                source.release, source.assets = resolve_batch(config, data, channel, target, firmware)
                source.id = f"fullcone:{fullcone_index_path(source.release['fullcone']).parent.name}"
                source.previous = old.get(source.id)
                source.release["source_id"] = source.id
            except SOURCE_ERRORS as error:
                source.fallback(error)
            sources.setdefault(source.id, source)
    return list(sources.values())


def resolve_sources(previous, work):
    old = {release["source_id"]: release for release in previous.get("releases", [])}
    sources = []
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    for config in catalog["releases"]:
        repo = config["repository"]
        source = Source(repo, config, old.get(repo))
        try:
            source.release, source.assets = resolve_release(config, previous=source.previous,
                                                          feed_url=PUBLISHED_FEED, work_dir=work)
            source.release["source_id"] = repo
        except SOURCE_ERRORS as error:
            source.fallback(error)
        sources.append(source)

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
        sources.extend(resolve_fullcone_sources(config, old))
    return sources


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
        if "fullcone" in source.release:
            public_key = ROOT / "keys/openwrt-fullcone.pem"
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
    futures = [workers.submit(restore_file, site, PUBLISHED_FEED, path, previous["blobs"][path]) for path in paths]
    wait(futures)
    for future in futures:
        future.result()
    source.entries = [(item["arch"], item["name"], item["version"], site / item["path"]) for item in stored]


def logical_release(release):
    if not release or "archives" not in release:
        return release
    archive = {k: v for k, v in release["archives"].items() if k not in ("paths", "published_digests")}
    return {**release, "archives": archive}


def current_state(sources, previous, fingerprint):
    return {
        "generator": fingerprint,
        "package_name_spec": PACKAGE_NAME_SPEC,
        "releases": [source.release for source in sources if source.release is not None],
        "failed_sources": sorted(source.id for source in sources if source.failed),
        "inputs": {s.id: previous.get("inputs", {}).get(s.id) if s.failed else fingerprint
                   for s in sources if s.release is not None},
    }


def matches_previous(state, previous):
    return (all(state[key] == previous.get(key) for key in ("generator", "package_name_spec", "inputs"))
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
                if {owner, source.id} == {"LianXia233/luci-app-fm350", "build:fm350"}:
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


def collect_packages(site, sources, previous, workers):
    feeds = defaultdict(list)
    packages = {}
    native_fm350 = set()
    snapshots = {}
    for index, source in enumerate(sources):
        if not source.release:
            continue
        if source.entries is None:
            try:
                restore_source(site, source, previous, workers)
            except SOURCE_ERRORS:
                if source.failed:
                    raise
                # Cached bytes disappeared while upstream is available.
                stage_source(site, source, site / ".incoming" / str(index), workers)
        packages[source.id] = source.entries
        if has_dedicated_index(source.release):
            continue
        for arch, name, version, path in source.entries:
            if source.id == "LianXia233/luci-app-fm350":
                native_fm350.add((arch, name))
            if source.id != "build:fm350" or (arch, name) not in native_fm350:
                feeds[arch].append((name, version, path))
        if "source_commit" in source.release:
            relative = source_archive_path(source.release)
            staged = site / ".incoming" / str(index) / relative
            if staged.is_file() and not source.failed:
                (site / relative).parent.mkdir(parents=True, exist_ok=True)
                staged.replace(site / relative)
            snapshots[relative] = file_info(site / relative)
    if not feeds:
        raise ValueError("No packages available for publication")
    add_shared_packages(feeds)
    return feeds, packages, snapshots


def publish(site, sources, previous, state, key, workers):
    feeds, packages, snapshots = collect_packages(site, sources, previous, workers)
    public = site / "keys/aethersailor-feed.pem"
    public.parent.mkdir()
    subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", public], check=True)
    if public.read_bytes() != (ROOT / "keys" / public.name).read_bytes():
        raise ValueError("Signing secret does not match the published feed key")
    published = {}
    for arch, entries in sorted(feeds.items()):
        index_packages(site, key, PACKAGE_ROOT / arch, arch, entries, published)
    dedicated_count = 0
    for release in state["releases"]:
        if batch := release.get("fullcone"):
            # owut and ASU manifests use libnftnl without the APK's ABI suffix.
            path, arch = fullcone_index_path(batch), batch["arch"]
            aliases = (("libnftnl", "libnftnl11"),)
        elif channel := release.get("owut_channel"):
            path, arch = owut_index_path(channel), release["architecture"]
            aliases = ()
        else:
            continue
        entries = [(name, version, apk_path) for _, name, version, apk_path in packages[release["source_id"]]]
        index_packages(site, key, path, arch, entries, published, version_aliases=aliases)
        dedicated_count += 1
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
    write_site_home(site, state["releases"], feeds, state["failed_sources"])
    state["retained"] = retain_previous(site, PUBLISHED_FEED, previous, blobs, state)
    write_state(site, state, key)
    size = sum(p.stat().st_size for p in site.rglob("*") if p.is_file())
    print(f"Published candidate: {len(blobs)} unique APKs, {len(feeds) + dedicated_count} signed indexes, {size:,} bytes")


def build(output, force, work):
    signing_key = os.environ.pop("APK_SIGNING_KEY", None)
    public_key = ROOT / "keys/aethersailor-feed.pem"
    previous = read_state(PUBLISHED_FEED, public_key, work)
    sources = resolve_sources(previous, work)
    fingerprint = generator_digest(ROOT, CATALOG)
    state = current_state(sources, previous, fingerprint)
    if not force and matches_previous(state, previous):
        print("Published APKs already match the configured sources.")
        report_health(sources)
        return

    site = work / "site"
    incoming = site / ".incoming"
    incoming.mkdir(parents=True)
    with ThreadPoolExecutor(max_workers=6) as workers:
        for index, source in enumerate(sources):
            if source.failed:
                continue
            same = logical_release(source.release) == logical_release(source.previous)
            if (not force and same and previous.get("packages", {}).get(source.id)
                    and previous.get("inputs", {}).get(source.id) == fingerprint):
                continue
            try:
                stage_source(site, source, incoming / str(index), workers)
            except SOURCE_ERRORS as error:
                source.fallback(error)
        claim_packages([source for source in sources if not has_dedicated_index(source.release or {})], previous)
        report_health(sources)
        if not previous and any(s.failed for s in sources):
            raise ValueError("Cannot bootstrap trusted state while configured sources are unavailable")
        state = current_state(sources, previous, fingerprint)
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
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".apk-feed-", dir=output.parent) as temp:
        build(output, args.force, Path(temp))


if __name__ == "__main__":
    main()
