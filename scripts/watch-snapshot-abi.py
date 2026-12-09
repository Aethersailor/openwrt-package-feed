"""Request a FullCone build when the signed feed lacks an official target kernel."""

from base64 import urlsafe_b64encode
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.request import Request, urlopen

from feed_sources import OPENWRT_DOWNLOADS
from feed_state import read_state
from snapshot_sdk import ROOT, profile


REPOSITORY = "Aethersailor/openwrt-package-feed"
FEED = "https://aethersailor.github.io/openwrt-package-feed"


def github(path, token, body=None):
    request = Request("https://api.github.com" + path, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10", "Content-Type": "application/json",
    }, data=json.dumps(body).encode() if body is not None else None)
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def installation_token(now):
    claims = {"iat": now - 60, "exp": now + 480, "iss": os.environ["GITHUB_APP_CLIENT_ID"]}
    message = b".".join(urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=")
                        for part in ({"alg": "RS256", "typ": "JWT"}, claims))
    key = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "github-app.pem"
    signature = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", key], input=message)
    jwt = (message + b"." + urlsafe_b64encode(signature).rstrip(b"=")).decode()
    installation = github(f"/repos/{REPOSITORY}/installation", jwt)
    return github(f"/app/installations/{installation['id']}/access_tokens", jwt, {
        "repositories": [REPOSITORY.split("/")[1]], "permissions": {"actions": "write"},
    })["token"]


def official_kernels():
    targets = json.loads((ROOT / "builds.json").read_text())["targets"]
    kernels = {}
    for arch, target in targets.items():
        try:
            with urlopen(f"{OPENWRT_DOWNLOADS}/snapshots/targets/{target}/profiles.json", timeout=15) as response:
                kernels[target] = profile(target, arch, response.read())["kernel"]
        except (OSError, ValueError, KeyError) as error:
            print(f"Deferred {target}: {error}", flush=True)
    if not kernels:
        raise RuntimeError("No official Snapshot target could be read")
    return kernels


def published_kernels():
    with TemporaryDirectory() as temporary:
        state = read_state(FEED, ROOT / "keys/aethersailor-feed.pem", Path(temporary))
    if not state:
        raise ValueError("Could not authenticate the feed state")
    return {batch["target"]: batch["kernel"] for release in state["releases"]
            if (batch := release.get("fullcone")) and batch["channel"] == "main"}


def dispatch(token):
    run = github(f"/repos/{REPOSITORY}/actions/workflows/schedule-feed.yml/dispatches", token, {
        "ref": "master", "inputs": {"scope": "fullcone", "publish": True},
    })
    return run["workflow_run_id"]


def check(state, now):
    official = official_kernels()
    published = state.get("published", {})
    if now - state.get("checked", 0) >= 3600 or any(published.get(t) != k for t, k in official.items()):
        published = published_kernels()
        state.update(checked=now, published=published)
    missing = {t: k for t, k in official.items() if published.get(t) != k}
    if not missing:
        if set(official) >= set(state.get("pending", {}).get("kernels", {})):
            state.pop("pending", None)
        return
    pending = state.get("pending", {})
    covered = all(pending.get("kernels", {}).get(t) == k for t, k in missing.items())
    if covered and now < pending["retry_at"]:
        return
    token = installation_token(now)
    if covered:
        last = github(f"/repos/{REPOSITORY}/actions/runs/{pending['run']}", token)
        if last["status"] != "completed":
            return
    delay = min(6 * 3600, 2 * pending["delay"]) if covered else 15 * 60
    run = dispatch(token)
    state["pending"] = {"kernels": missing, "run": run, "delay": delay, "retry_at": now + delay}
    print(f"Requested FullCone run {run} for {missing}", flush=True)


if __name__ == "__main__":
    path = Path(os.environ["STATE_DIRECTORY"]) / "state.json"
    before = path.read_text() if path.exists() else "{}"
    state = json.loads(before)
    check(state, int(time.time()))
    after = json.dumps(state, sort_keys=True) + "\n"
    if after != before:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(after)
        temporary.replace(path)
