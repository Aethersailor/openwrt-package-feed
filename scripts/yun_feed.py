"""Import CFI and Rill from Yun's rolling, signed APK repositories."""

from collections import defaultdict
import json
from pathlib import Path
import re
from shutil import copyfile

from feed_sources import download, download_to


BASE = "https://hello-yunshu.github.io/yun-openwrt-packages"
KEY = Path(__file__).resolve().parents[1] / "keys/yun/yun-feed.pem"
CFI = "luci-app-cloudflare-ip"
MARK = "cloudflare-ip-mark-exec"
MANAGER = "rill-runtime-manager"
RUNTIME = "rill-runtime"


def resolve_yun_feed(config, work, apk):
    root = work / "yun"
    keys = root / "keys"
    keys.mkdir(parents=True)
    copyfile(KEY, keys / KEY.name)
    versions, hashes, assets = {}, {}, []
    shared = {}
    for arch in config["architectures"]:
        directory = root / arch
        directory.mkdir()
        index = f"{arch}/packages.adb"
        (root / index).write_bytes(download(f"{BASE}/{index}"))
        apk(root, "--keys-dir", "/feed/keys", "verify", f"/feed/{index}")
        rows = json.loads(apk(root, "adbdump", "--format", "json", f"/feed/{index}"))["packages"]
        names = [CFI, MARK, MANAGER]
        if arch in config["runtime_architectures"]:
            names.append(RUNTIME)
        for name in names:
            matches = [p for p in rows if p["name"] == name]
            if len(matches) != 1:
                raise ValueError(f"Expected one {name} in Yun {arch}, found {len(matches)}")
            package = matches[0]
            version = package["version"]
            if not re.fullmatch(r"[0-9][a-zA-Z0-9._+-]*", version) or versions.setdefault(name, version) != version:
                raise ValueError(f"Inconsistent Yun version for {name} on {arch}: {version}")
            expected = "noarch" if name in (CFI, MANAGER) else arch
            if package["arch"] != expected:
                raise ValueError(f"Unexpected Yun architecture for {name} on {arch}")
            filename = f"{name}-{version}.apk"
            digest = package["hashes"]
            hashes[f"{arch}/{filename}"] = digest
            # The same noarch payload can have different signature wrappers.
            # Share it only across indexes that advertise the same APK identity.
            if expected == "noarch":
                original, path = shared.setdefault(name, (digest, directory / filename))
                if original != digest:
                    raise ValueError(f"Conflicting Yun noarch builds for {name}")
            else:
                path = directory / filename
            assets.append({
                "name": filename, "apk_arch": arch, "local_path": path,
                "apk_info": {"name": name, "version": version, "arch": expected},
            })
    if versions[CFI] != versions[MARK]:
        raise ValueError("Yun CFI and Mark versions differ")
    return {
        "repository": config["repository"], "apk_repository_url": BASE + "/",
        "tag": f"CFI + Mark {versions[CFI]} · Rill {versions[RUNTIME]} · Manager {versions[MANAGER]}",
        "packages": list(versions), "apk_hashes": hashes,
    }, assets


def fetch_yun_packages(assets, apk, workers):
    # Delay binary downloads until the publisher actually needs to stage a release.
    groups = defaultdict(dict)
    for asset in assets:
        path = asset["local_path"]
        groups[path.parent][path] = asset["apk_info"]["name"]

    def fetch(directory):
        arch = directory.name
        packages = groups[directory]
        for path in packages:
            download_to(f"{BASE}/{arch}/{path.name}", path)
        # APK index hashes describe the package, not the SHA-256 of the file.
        # Let apk verify the files against exactly the signed index we inspected.
        (directory / "verified").mkdir()
        apk(directory.parent, "--keys-dir", "/feed/keys", "--arch", arch,
            "--repositories-file", "/dev/null", "--repository", f"/feed/{arch}/packages.adb",
            "fetch", "--output", f"/feed/{arch}/verified", *packages.values())

    list(workers.map(fetch, groups))
    for asset in assets:
        path = asset["local_path"]
        asset["local_path"] = path.parent / "verified" / path.name
