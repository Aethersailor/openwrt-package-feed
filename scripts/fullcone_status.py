"""Compare an official Snapshot target with the signed FullCone feed."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

from feed_sources import OPENWRT_DOWNLOADS
from feed_state import read_state
from snapshot_sdk import ROOT, profile


FEED = "https://aethersailor.github.io/openwrt-package-feed"
TARGETS = {target: arch for arch, target in json.loads((ROOT / "builds.json").read_text())["targets"].items()}


def fetch(url, headers=None):
    with urlopen(Request(url, headers=headers or {}), timeout=8) as response:
        return response.read()


def official_profile(target, base=OPENWRT_DOWNLOADS):
    return profile(target, TARGETS[target], fetch(f"{base}/snapshots/targets/{target}/profiles.json"))


def published_kernels():
    with TemporaryDirectory() as temporary:
        state = read_state(FEED, ROOT / "keys/aethersailor-feed.pem", Path(temporary), fetch)
    if not state:
        raise ValueError("Could not authenticate the feed state")
    return {batch["target"]: batch["kernel"] for release in state["releases"]
            if (batch := release.get("fullcone")) and batch["channel"] == "main"}
