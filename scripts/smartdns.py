import hashlib
import json
import re
import subprocess


def api(path, *, accept=None, missing=False):
    command = ["gh", "api", path]
    if accept:
        command += ["-H", f"Accept: {accept}"]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        if missing and "HTTP 404" in result.stderr:
            return None
        raise RuntimeError(result.stderr.strip())
    return result.stdout if accept else json.loads(result.stdout)


def source_makefile(repo, commit):
    return api(
        f"repos/pymumu/{repo}/contents/Makefile?ref={commit}",
        accept="application/vnd.github.raw+json",
    )


def make_value(makefile, name):
    match = re.search(rf"^{re.escape(name)}\s*:?=\s*([^\s#]+)", makefile, re.MULTILINE)
    if not match:
        raise ValueError(f"Missing {name} in upstream Makefile")
    return match.group(1)


def upstream_core():
    releases = api("repos/pymumu/smartdns/releases?per_page=30")
    tags = {
        release["tag_name"].removeprefix("Release"): release["tag_name"]
        for release in releases
        if not release["draft"]
        and not release["prerelease"]
        and re.fullmatch(r"Release[0-9]+(?:\.[0-9]+)*", release["tag_name"])
    }
    commits = api("repos/pymumu/openwrt-smartdns/commits?path=Makefile&per_page=30")
    core_commits = {}
    recipes = {}
    for commit in commits:
        makefile = source_makefile("openwrt-smartdns", commit["sha"])
        version = make_value(makefile, "PKG_VERSION")
        if version not in tags or version in recipes:
            continue
        if version not in core_commits:
            core_commits[version] = api(f"repos/pymumu/smartdns/commits/{tags[version]}")["sha"]
        if core_commits[version] == make_value(makefile, "PKG_SOURCE_VERSION"):
            recipes[version] = (tags[version], core_commits[version], commit["sha"], makefile)
            if version == max(tags, key=version_key):
                break
    if recipes:
        return recipes[max(recipes, key=version_key)]
    raise RuntimeError("No author packaging recipe matches a published SmartDNS tag")


def version_key(version):
    return tuple(int(part) for part in version.split("."))


def package_revision(previous, version, upstream, identity):
    if previous.get("version") != version:
        return upstream
    return max(upstream, previous["revision"] + (previous["identity"] != identity))


def sources(tag, core_commit, recipe_commit, makefile, previous):
    core_recipe = re.sub(r"^SMARTDNS_WEBUI_.*\n", "", makefile, flags=re.MULTILINE)
    core_id = hashlib.sha256(core_recipe.encode()).hexdigest()
    core_version = make_value(makefile, "PKG_VERSION")
    core_release = int(make_value(makefile, "PKG_RELEASE"))
    webui_commit = make_value(makefile, "SMARTDNS_WEBUI_SOURCE_VERSION")

    luci_commit = api("repos/pymumu/luci-app-smartdns/commits/master")["sha"]
    luci_makefile = source_makefile("luci-app-smartdns", luci_commit)
    luci_version = make_value(luci_makefile, "PKG_VERSION")
    luci_release = int(make_value(luci_makefile, "PKG_RELEASE"))
    return {
        "tag": tag,
        "recipe": recipe_commit,
        "core": {
            "commit": core_commit,
            "identity": core_id,
            "version": core_version,
            "revision": package_revision(previous.get("core", {}), core_version, core_release, core_id),
        },
        "ui": {
            "webui": webui_commit,
            "identity": recipe_commit,
            "version": core_version,
            "revision": package_revision(previous.get("ui", {}), core_version, core_release, recipe_commit),
        },
        "luci": {
            "commit": luci_commit,
            "identity": luci_commit,
            "po_version_prefix": "100.",
            "version": luci_version,
            "revision": package_revision(previous.get("luci", {}), luci_version, luci_release, luci_commit),
        },
    }
