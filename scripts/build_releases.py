"""Look up local builds by their inputs and allocate APK revisions on a cache miss."""

from hashlib import sha256
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import quote

from feed_sources import github_json


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "Aethersailor/openwrt-package-feed"


def tagged_release(tag):
    try:
        release = github_json(REPOSITORY, f"releases/tags/{quote(tag, safe='')}")
    except HTTPError as error:
        if error.code != 404:
            raise
        return None
    return None if release["draft"] else release


def require_release(tag):
    if release := tagged_release(tag):
        return release
    raise ValueError(f"Waiting for build {tag}")


def packaging_digest(*patterns):
    digest = sha256()
    for pattern in patterns:
        for path in sorted(ROOT.glob(pattern)):
            digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
            digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def next_revision(package, version, minimum):
    # Only new builds need history. Release titles retain the APK revision
    # when tags are content-addressed and when older releases use legacy tags.
    pattern = re.compile(rf"{re.escape(package)} {re.escape(version)}-r(\d+)(?: |$)")
    revision = minimum
    page = 1
    while True:
        releases = github_json(REPOSITORY, f"releases?per_page=100&page={page}")
        for release in releases:
            if not release["draft"] and (match := pattern.match(release["name"] or "")):
                revision = max(revision, int(match[1]) + 1)
        if len(releases) < 100:
            return revision
        page += 1
