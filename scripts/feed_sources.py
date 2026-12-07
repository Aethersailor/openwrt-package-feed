"""Resolve and verify the APKs from configured release sources."""

from functools import cache
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path, PurePosixPath
import re
from shutil import copyfile
import sys
import tarfile
import tempfile
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


OPENWRT_DOWNLOADS = "https://downloads.openwrt.org"
VERSION_TAG = re.compile(r"v\.?(\d+\.\d+(?:\.\d+(?:-r\d+)?|-r\d+))")
SHA256_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
NETWORK_ERRORS = (URLError, TimeoutError, ConnectionError, IncompleteRead)


def read_response(url, headers, receive):
    headers = {"User-Agent": "aethersailor-openwrt-package-feed", **(headers or {})}
    authorization = headers.pop("Authorization", None)
    request = Request(url, headers=headers)
    if authorization:
        request.add_unredirected_header("Authorization", authorization)
    for attempt in range(3):
        try:
            with urlopen(request, timeout=90) as response:
                return receive(response)
        except NETWORK_ERRORS as error:
            if isinstance(error, HTTPError):
                error.close()
            if attempt == 2 or (isinstance(error, HTTPError) and error.code < 500):
                raise
            time.sleep(2 ** attempt)


def download(url, headers=None):
    return read_response(url, headers, lambda response: response.read())


def copy_and_hash(stream, output):
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        output.write(chunk)
        digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def download_to(url, path, headers=None):
    def receive(response):
        with Path(path).open("wb") as output:
            digest = copy_and_hash(response, output)
            length = response.headers.get("Content-Length")
            if length is not None and output.tell() < int(length):
                raise IncompleteRead(b"", int(length) - output.tell())
            return digest

    return read_response(url, headers, receive)


def github_json(repository, path):
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    return json.loads(download(f"https://api.github.com/repos/{repository}/{path}", headers))


def asset_request(asset, source):
    if published_url := asset.get("published_url"):
        return published_url, {"Cache-Control": "no-cache"}
    if "id" in asset and (token := os.environ.get(source.get("read_token_env", "GH_TOKEN"))):
        return (
            f"https://api.github.com/repos/{source['repository']}/releases/assets/{asset['id']}",
            {"Accept": "application/octet-stream", "Authorization": f"Bearer {token}"},
        )
    return asset["browser_download_url"], None


def check_asset(asset, digest, size):
    expected_digest = asset.get("published_digest", asset.get("digest"))
    if digest != expected_digest or ("size" in asset and size != asset["size"]):
        raise ValueError(f"APK feed download checksum mismatch: {asset['name']}")


def verified_asset(asset, source):
    url, headers = asset_request(asset, source)
    payload = download(url, headers)
    check_asset(asset, "sha256:" + hashlib.sha256(payload).hexdigest(), len(payload))
    return payload


def verified_asset_to(asset, source, path):
    if "local_path" in asset:
        copyfile(asset["local_path"], path)
        return
    url, headers = asset_request(asset, source)
    try:
        digest = download_to(url, path, headers)
        check_asset(asset, digest, Path(path).stat().st_size)
    except (*NETWORK_ERRORS, ValueError):
        if "recover_archive" not in asset:
            raise
        original = asset["recover_archive"]()[asset["archive_key"]]
        if original["digest"] != asset["digest"]:
            raise ValueError(f"Recovered archive member differs: {asset['archive_key']}")
        copyfile(original["local_path"], path)


def apk_checksums(payload):
    checksums = {}
    for line in payload.decode("utf-8").splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})\s+\*?(?:\./)?([^/]+\.apk)", line)
        if match:
            digest, filename = match.groups()
            if filename in checksums:
                raise ValueError(f"Duplicate checksum entry for {filename}")
            checksums[filename] = f"sha256:{digest}"
    return checksums


def resolve_branch_package(source, api, headers):
    repo = source["repository"]
    directory = source["package_directory"]
    query = urlencode({"sha": source["package_branch"], "path": directory, "per_page": 1})
    commit = json.loads(download(f"{api}/commits?{query}", headers))[0]["sha"]
    base_url = f"https://raw.githubusercontent.com/{repo}/{commit}/{directory}"

    tag = download(f"{base_url}/version").decode("utf-8").partition("\n")[0].strip()
    if not (version := VERSION_TAG.fullmatch(tag)):
        raise ValueError(f"{repo}/{directory} has an invalid version: {tag}")

    name = f"{source['package']}-{version[1]}.apk"
    checksums = apk_checksums(download(f"{base_url}/{source['checksums']}"))
    if checksums.keys() != {name}:
        raise ValueError(f"{repo}/{directory} {tag} has an unexpected APK checksum list")
    release = {
        "repository": repo,
        "package": source["package"],
        "tag": tag,
        "package_commit": commit,
        "package_directory": directory,
        "assets": checksums,
    }
    asset = {"name": name, "browser_download_url": f"{base_url}/{name}", "digest": checksums[name]}
    return release, [asset]


def is_apk_release(release, package_pattern):
    return (
        not release["draft"] and not release["prerelease"]
        and any(package_pattern.fullmatch(name) for name in uploaded_assets(release))
    )


def find_package_release(api, headers, latest, pattern):
    if is_apk_release(latest, pattern):
        return latest
    page = 1
    while True:
        candidates = json.loads(download(f"{api}/releases?per_page=100&page={page}", headers))
        if match := next((item for item in candidates if is_apk_release(item, pattern)), None):
            return match
        if len(candidates) < 100:
            raise ValueError(f"{api} has no stable release containing {pattern.pattern}")
        page += 1


def resolve_release(source, *, previous=None, feed_url=None, work_dir=None):
    repo = source["repository"]
    api = f"https://api.github.com/repos/{repo}"
    headers = {"Accept": "application/vnd.github+json"}
    token_env = source.get("read_token_env", "GH_TOKEN")
    token = os.environ.get(token_env)
    if source.get("read_token_env") and not token:
        raise ValueError(f"{repo} requires the {token_env} Actions secret")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if "package_branch" in source:
        return resolve_branch_package(source, api, headers)

    source = resolve_openwrt_patterns(source)
    data = json.loads(download(f"{api}/releases/latest", headers))
    if package_pattern := source.get("search_apk_releases"):
        data = find_package_release(api, headers, data, re.compile(package_pattern))
    tag = data["tag_name"]

    release = {"repository": repo, "tag": tag}
    if version := source.get("openwrt_version"):
        release["openwrt_version"] = version
    if packages := source.get("packages"):
        release["packages"] = packages
    if "apk_archive_pattern" in source:
        assets = uploaded_assets(data)
        apks, archive_state = bundled_apks(source, assets, previous or {}, feed_url, work_dir)
        checksums, apk_assets = select_release_apks(source, tag, apks)
        release["archives"] = archive_state
    else:
        checksums, apk_assets = release_apks(source, data)
    release["assets"] = checksums
    if source.get("read_token_env"):
        commit = json.loads(download(f"{api}/commits/{quote(tag, safe='')}", headers))
        release["source_commit"] = commit["sha"]
    return release, apk_assets


@cache
def stable_version(download_root):
    version = json.loads(download(f"{download_root}/.versions.json"))["stable_version"]
    if not isinstance(version, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        raise ValueError(f"{download_root} returned an invalid stable version")
    return version


def resolve_openwrt_patterns(source):
    resolved = source.copy()
    for key in ("apk_asset_pattern", "apk_archive_pattern"):
        if (pattern := source.get(key)) and "{openwrt_stable_" in pattern:
            version = stable_version(OPENWRT_DOWNLOADS)
            series = version.rsplit(".", 1)[0]
            if "{openwrt_stable_version}" in pattern:
                resolved["openwrt_version"] = version
            else:
                resolved.setdefault("openwrt_version", series)
            resolved[key] = pattern.replace("{openwrt_stable_version}", re.escape(version)).replace(
                "{openwrt_stable_series}", re.escape(series)
            )
    return resolved


def bundled_apks(source, assets, previous, feed_url, work_dir):
    previous_archives = previous.get("archives", {})
    archive_state = {
        "asset_pattern": source.get("apk_asset_pattern"),
        "apk_arch": source.get("apk_arch"),
        "digests": {},
        "paths": {},
    }
    pattern = re.compile(source["apk_archive_pattern"])
    bundles = [
        (match.groupdict().get("arch"), asset)
        for name, asset in assets.items() if (match := pattern.fullmatch(name))
    ]
    if "arch" not in pattern.groupindex and len(bundles) != 1:
        raise ValueError(f"{source['repository']} expected one APK archive matching {pattern.pattern}, found {len(bundles)}")

    apks = {}
    for arch, bundle in bundles:
        digest = bundle.get("digest")
        if not SHA256_DIGEST.fullmatch(digest or ""):
            raise ValueError(f"{source['repository']} has no valid GitHub SHA-256 for {bundle['name']}")
        slot = arch or ""
        archive_state["digests"][slot] = digest
        if (
            feed_url
            and previous_archives.get("asset_pattern") == archive_state["asset_pattern"]
            and previous_archives.get("digests", {}).get(slot) == digest
        ):
            paths = {key: path for key, path in previous_archives["paths"].items() if key.rpartition("/")[0] == slot}
            if paths:
                print(f"Archive unchanged: {source['repository']} {bundle['name']}", flush=True)
                archive_state["paths"].update(paths)
                published_digests = previous_archives.get("published_digests", {})
                recover = recover_archive(source, bundle, arch, work_dir)
                for key, path in paths.items():
                    asset = {
                        "name": PurePosixPath(key).name,
                        "digest": previous["assets"][key],
                        "published_url": f"{feed_url}/{quote(path)}",
                        "apk_arch": arch,
                        "archive_key": key,
                        "recover_archive": recover,
                    }
                    if key in published_digests:
                        published_digest = published_digests[key]
                        asset["published_digest"] = published_digest
                        archive_state.setdefault("published_digests", {})[key] = published_digest
                    apks[key] = asset
                continue
        print(f"Downloading archive: {source['repository']} {bundle['name']}", flush=True)
        apks.update(extract_archive_apks(source, bundle, arch, work_dir))
    return apks, archive_state


def recover_archive(source, bundle, arch, work_dir):
    # Staging several members in parallel must share one verified upstream download.
    lock = Lock()
    members = None

    def recover():
        nonlocal members
        with lock:
            if members is None:
                print(f"Restoring APKs from upstream archive: {bundle['name']}", file=sys.stderr)
                members = extract_archive_apks(source, bundle, arch, work_dir)
        return members

    return recover


def extract_archive_apks(source, asset, arch, work_dir):
    if work_dir is None:
        raise ValueError("Archive extraction needs a temporary work directory")
    with tempfile.NamedTemporaryFile(dir=work_dir, delete=False) as compressed:
        archive_path = Path(compressed.name)
    try:
        verified_asset_to(asset, source, archive_path)
        with tarfile.open(archive_path, mode="r|gz") as bundle:
            return unpack_apks(bundle, asset["name"], arch, work_dir)
    finally:
        archive_path.unlink()


def unpack_apks(bundle, bundle_name, arch, work_dir):
    apks = {}
    for member in bundle:
        name = PurePosixPath(member.name).name
        if not member.isfile() or not name.endswith(".apk"):
            continue
        key = f"{arch}/{name}" if arch else name
        if key in apks:
            raise ValueError(f"Duplicate APK in {bundle_name}: {name}")
        with bundle.extractfile(member) as incoming, tempfile.NamedTemporaryFile(dir=work_dir, delete=False) as output:
            digest = copy_and_hash(incoming, output)
        apks[key] = {
            "name": name,
            "digest": digest,
            "local_path": output.name,
            "apk_arch": arch,
            "archive_key": key,
        }
    return apks


def uploaded_assets(data):
    return {asset["name"]: asset for asset in data["assets"] if asset["state"] == "uploaded"}


def release_apks(source, data, *, preserve_names=False):
    assets = uploaded_assets(data)
    apks = {name: asset for name, asset in assets.items() if name.endswith(".apk")}
    return select_release_apks(source, data["tag_name"], apks, preserve_names=preserve_names)


def select_release_apks(source, tag, apk_assets, *, preserve_names=False):
    repo = source["repository"]
    if pattern := source.get("apk_asset_pattern"):
        apk_assets = {
            key: asset for key, asset in apk_assets.items() if re.fullmatch(pattern, asset["name"])
        }
    if not apk_assets:
        raise ValueError(f"{repo} {tag} has no matching APK assets")

    unique = {}
    for key, asset in sorted(apk_assets.items()):
        digest = asset.get("digest")
        if not SHA256_DIGEST.fullmatch(digest or ""):
            raise ValueError(f"{repo} {tag} has no valid GitHub SHA-256 for {key}")
        identity = key if preserve_names else (digest, asset.get("apk_arch"))
        unique.setdefault(identity, (key, asset))
    return {key: asset["digest"] for key, asset in unique.values()}, [asset for _, asset in unique.values()]
