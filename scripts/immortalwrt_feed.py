"""Resolve selected APKs from the signed ImmortalWrt stable repositories."""

from pathlib import Path
import tempfile

from feed_sources import download, stable_version
from feed_state import file_info


DOWNLOADS = "https://downloads.immortalwrt.org"
KEYRING = "https://raw.githubusercontent.com/immortalwrt/keyring/master/apk"


def resolve_immortalwrt_feed(source, work, apk):
    version = stable_version(DOWNLOADS)
    series = version.rsplit(".", 1)[0]
    keys = work / "immortalwrt-keys"
    key = keys / f"immortalwrt-{series}.pem"
    if not key.is_file():
        keys.mkdir(exist_ok=True)
        key.write_bytes(download(f"{KEYRING}/{key.name}"))

    base = f"{DOWNLOADS}/releases/{version}"
    packages = source["packages"]
    assets, digests = [], {}
    for arch, repository in source["feeds"].items():
        output = Path(tempfile.mkdtemp(prefix="immortalwrt-", dir=work))
        apk(work, "--no-cache", "--no-progress", "--timeout", "25", "--arch", arch,
            "--keys-dir", f"/feed/{keys.name}", "--repositories-file", "/dev/null",
            "--repository", f"{base}/{repository}/packages.adb", "fetch",
            "--output", f"/feed/{output.name}", "--pkgname-spec", '${name}.apk',
            *packages, network=True)
        for package in packages:
            path = output / f"{package}.apk"
            digest = file_info(path)["digest"]
            assets.append({
                "name": path.name, "apk_name": package, "apk_arch": arch,
                "local_path": str(path), "digest": digest,
            })
            digests[f"{arch}/{path.name}"] = digest

    return {
        "repository": "immortalwrt/immortalwrt",
        "tag": version,
        "apk_repository_url": base + "/",
        "assets": digests,
    }, assets
