"""Authenticate the published feed state and its content-addressed files."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest, sha256
from http.client import IncompleteRead
import json
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError
from urllib.parse import quote

from feed_sources import download, verified_asset_to


def read_state(base, public_key, work, fetch=download):
    headers = {"Cache-Control": "no-cache"}
    try:
        payload = fetch(f"{base}/release-state.json", headers)
        signature = fetch(f"{base}/release-state.sig", headers)
    except HTTPError as error:
        if error.code != 404:
            raise
        return {}
    signature_path = work / "previous.sig"
    signature_path.write_bytes(signature)
    check = subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", public_key, "-signature", signature_path],
        input=payload, capture_output=True,
    )
    if check.returncode:
        print("Published state signature is invalid; rebuilding from upstream.", file=sys.stderr)
        return {}
    return json.loads(payload)


def write_state(site, state, key):
    path = site / "release-state.json"
    path.write_text(json.dumps(state, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["openssl", "dgst", "-sha256", "-sign", key,
                    "-out", site / "release-state.sig", path], check=True)


def generator_digest(root, catalog):
    digest = sha256()
    scripts = Path(__file__).parent
    modules = ("build-feed.py", "feed_state.py", "feed_sources.py", "build_releases.py",
               "fm350.py", "bluetooth.py", "owut.py", "bark_crypto.py", "immortalwrt_feed.py", "fullcone.py",
               "yun_feed.py")
    inputs = [*(scripts / name for name in modules), catalog, *sorted((root / "keys").rglob("*.pem"))]
    for path in inputs:
        content = path.read_text(encoding="utf-8").encode("utf-8")
        digest.update(path.name.encode() + b"\0" + sha256(content).digest())
    return digest.hexdigest()


def file_info(path):
    with path.open("rb") as f:
        digest = file_digest(f, "sha256").hexdigest()
    return {"digest": "sha256:" + digest, "size": path.stat().st_size}


def restore_file(site, base, relative, info):
    path = site / relative
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".part")
        try:
            verified_asset_to({"name": path.name, "published_url": f"{base}/{quote(relative)}", **info},
                              {}, temporary)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def retain_previous(site, base, previous, live, state, package_files):
    # Only replaced blobs need an overlap. A status-only deployment keeps the same generation.
    old = previous.get("blobs", {})
    channels = previous.get("channels", {})
    if any("release" in routes for routes in channels.values()):
        # Retain overlap for the remaining Snapshot index during the channel cutover.
        snapshots = {item["path"] for source, packages in previous["packages"].items()
                     if "snapshot" in channels.get(source, ()) for item in packages}
        candidates = {path: info for path, info in old.items() if path in snapshots}
    else:
        candidates = previous.get("retained", {}) if old.keys() == live.keys() else old
    candidates = {path: info for path, info in candidates.items()
                  if path not in live and Path(path).parent == package_files}
    used = sum(p.stat().st_size for p in site.rglob("*") if p.is_file())
    # Reserve space for the signed manifest and filesystem-independent Pages metadata.
    available = 1_000_000_000 - used - len(json.dumps(state, indent=2).encode()) - 1_000_000
    chosen = {}
    for path, info in sorted(candidates.items(), key=lambda item: item[1]["size"]):
        if info["size"] <= available:
            chosen[path] = info
            available -= info["size"]
    if len(chosen) < len(candidates):
        print(f"Pages size budget allows {len(chosen)} of {len(candidates)} previous APKs", flush=True)

    def retain(path):
        try:
            restore_file(site, base, path, chosen[path])
            return path
        except (ValueError, OSError, IncompleteRead) as error:
            print(f"Previous-generation APK unavailable: {path}: {error}", file=sys.stderr)
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        return {path: chosen[path] for path in pool.map(retain, chosen) if path}
