"""Compile the selected recipes for one verified official Snapshot SDK."""

from collections import defaultdict
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from build_releases import ROOT
from feed_state import file_info
from immortalwrt_feed import TRANSLATIONS, package_versions
from snapshot_builds import previous_version
from snapshot_sdk import prepare_sdk


APK_IMAGE = "mirror.gcr.io/library/alpine@sha256:28bd5fe8b56d1bd048e5babf5b10710ebe0bae67db86916198a6eec434943f8b"
SCRIPTS = ROOT / "scripts"


def apk(directory, *args, mounts=()):
    return subprocess.check_output([
        "docker", "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
        "-v", f"{directory}:/packages", *mounts, APK_IMAGE, "apk", *args,
    ], text=True)


def release_floor(state, names, arch, minimum):
    for entries in state.get("packages", {}).values():
        for item in entries:
            if item["name"] in names and item["arch"] in (arch, "noarch"):
                if match := re.search(r"-r(\d+)$", item["version"]):
                    minimum = max(minimum, int(match[1]) + 1)
    return minimum


def write_plan(path, value):
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")
    return path


def compile_group(builder, tasks, sdk, state, work, output):
    arch = sdk["arch"]
    output.mkdir()
    env = {
        **os.environ, "OPENWRT_SDK": sdk["archive"], "OPENWRT_SDK_REVISION": sdk["revision"],
        "OPENWRT_SDK_SHA256": sdk["sha256"], "OPENWRT_SDK_COMMIT": sdk["commit"],
        "OPENWRT_SDK_FEEDS": sdk["feeds"],
    }
    args = [output]
    if builder == "smartdns":
        sources = tasks[0]["source"]
        components = [row["name"].removeprefix("smartdns-") for row in tasks]
        for component in components:
            pkg, = [row["outputs"][0] for row in tasks if row["name"] == f"smartdns-{component}"]
            item = sources[component]
            item["revision"] = previous_version(state, pkg, arch, item["version"], item["revision"])
        rust = {"x86_64": "x86_64-unknown-linux-musl", "aarch64_generic": "aarch64-unknown-linux-musl"}
        env.update(SOURCES=json.dumps(sources), BUILD=json.dumps({
            "sdk": sdk, "arch": arch, "rust": rust[arch], "components": components,
        }))
    elif builder == "fullcone":
        if [row["name"] for row in tasks] == ["fullcone-module"]:
            builder = "fullcone-module"
        elif all(row["name"] == "fullcone-luci" for row in tasks):
            builder = "fullcone-luci"
        env["BUILD_REVISION"] = str(release_floor(
            state, ["kmod-nft-fullcone", "libnftnl11", "nftables-json"], arch, 110,
        ))
        args = [write_plan(work / "fullcone.json", {**sdk, "tasks": tasks}), output]
    elif builder == "immortalwrt-tools":
        source = {row["name"]: row["source"] for row in tasks}
        revision = release_floor(state, source.keys() | TRANSLATIONS.values(), arch, 2)
        inputs = {"openwrt_version": "SNAPSHOT", "sources": source, "targets": {arch: {
            "target": sdk["target"], "sources": list(source),
            "translations": [TRANSLATIONS[name] for name in source if name in TRANSLATIONS],
        }}}
        plan = {"inputs": inputs, "build_revision": revision, "versions": package_versions(source, revision)}
        args = [write_plan(work / "tools.json", plan), output, arch]
    else:
        task, = tasks
        source = task["source"]
        package, = task["outputs"]
        revision = previous_version(state, package, arch, source["base"], source["revision"])
        version = f"{source['base']}-r{revision}"
        plan = {**source, "version": version, "package_release": revision}
        if builder == "pushbot-bark-crypto":
            args = [source["source_commit"], version, output]
        else:
            args = [write_plan(work / f"{builder}.json", plan), output]
        if builder == "owut":
            sdk_dir = work / "owut-sdk"
            sdk_dir.mkdir()
            subprocess.run(["tar", "--zstd", "-xf", sdk["archive"], "--strip-components=1", "-C", sdk_dir],
                           check=True)
            (work / "version.buildinfo").write_text(sdk["revision"], encoding="utf-8")
            plan["sdk_url"] = sdk["url"].rsplit("/", 1)[0]
            args = [write_plan(work / "owut.json", plan), output, sdk_dir]
    subprocess.run(["bash", SCRIPTS / f"build-{builder}.sh", *args], cwd=ROOT, env=env, check=True)


def package_group(task, sdk, files, destination):
    destination.mkdir()
    packages = []
    for name in task["outputs"]:
        if task["builder"] == "immortalwrt-tools":
            file = files / f"{name}-{sdk['arch']}.apk"
        else:
            file, = [path for path in files.glob("*.apk")
                     if re.fullmatch(rf"{re.escape(name)}-[0-9].*\.apk", path.name)]
        info = json.loads(apk(files, "adbdump", "--format", "json", f"/packages/{file.name}"))["info"]
        arch = info["arch"]
        if info["name"] != name or arch not in ("noarch", sdk["arch"]) or (task.get("shared") and arch != "noarch"):
            raise ValueError(f"Unexpected APK identity in {file.name}")
        depends = info.get("depends", [])
        if task["name"] == "fullcone-module" and [d for d in depends if d.startswith("kernel")] != [f'kernel={sdk["kernel"]}']:
            raise ValueError(f"Incorrect kernel dependency in {file.name}")
        filename = re.sub(r"[^a-zA-Z0-9._-]", ".", f"{name}-{info['version']}.apk")
        output = destination / filename
        shutil.copyfile(file, output)
        packages.append({"file": filename, "name": name, "arch": arch,
                         "version": info["version"], "depends": depends, **file_info(output)})
    write_plan(destination / "build-info.json", {
        "tag": task["tag"], "slot": task["slot"], "target": sdk["target"], "arch": sdk["arch"],
        "kernel": sdk["kernel"], "revision": sdk["revision"], "source": task["source"],
        "sdk_sha256": sdk["sha256"], "packages": packages, "repository_commit": os.environ["GITHUB_SHA"],
    })


def sign_records(root, key_dir):
    key = key_dir / "private.pem"
    key.write_text(os.environ.pop("APK_SIGNING_KEY").strip() + "\n", encoding="ascii")
    key.chmod(0o600)
    public = key_dir / "aethersailor-feed.pem"
    shutil.copyfile(ROOT / "keys" / public.name, public)
    if subprocess.check_output(["openssl", "pkey", "-in", key, "-pubout"]).strip() != public.read_bytes().strip():
        raise ValueError("Signing key does not match the feed key")
    mounts = ("-v", f"{key_dir}:/keys:ro")
    for manifest in sorted(root.glob("**/build-info.json")):
        record = json.loads(manifest.read_text(encoding="utf-8"))
        tag = record["tag"]
        if record["repository_commit"] != os.environ["GITHUB_SHA"] or not re.fullmatch(r"snapshot-build-[a-z0-9:_-]+", tag):
            raise ValueError(f"Unexpected build identity {tag}")
        repo = os.environ["GITHUB_REPOSITORY"]
        gh = ["gh", "release"]
        view = [*gh, "view", tag, "--repo", repo, "--json", "isDraft", "--jq", ".isDraft"]
        existing = subprocess.run(view, capture_output=True, text=True)
        if existing.stdout.strip() == "false":
            continue
        for package in record["packages"]:
            file = package["file"]
            if Path(file).name != file or file_info(manifest.parent / file)["digest"] != package["digest"]:
                raise ValueError(f"{file} differs from its build record")
            apk(manifest.parent, "--allow-untrusted", "adbsign", "--reset-signatures",
                "--sign-key", "/keys/private.pem", f"/packages/{file}", mounts=mounts)
            package.update(file_info(manifest.parent / file))
        apk(manifest.parent, "--keys-dir", "/keys", "verify",
            *(f"/packages/{item['file']}" for item in record["packages"]), mounts=mounts)
        write_plan(manifest, record)
        refs = ["--repo", repo]
        files = [str(manifest), *(str(manifest.parent / item["file"]) for item in record["packages"])]
        if existing.returncode:
            if "release not found" not in existing.stderr.lower():
                raise RuntimeError(existing.stderr.strip())
            subprocess.run([*gh, "create", tag, *refs, "--latest=false", "--draft", "--target",
                            os.environ["GITHUB_SHA"], "--title", f"Snapshot {record['slot']}",
                            "--notes", f"OpenWrt {record['target']} {record['revision']}"], check=True)
        subprocess.run([*gh, "upload", tag, *refs, "--clobber", *files], check=True)
        try:
            subprocess.run([*gh, "edit", tag, *refs, "--draft=false", "--latest=false"], check=True)
        except subprocess.CalledProcessError:
            # GitHub can publish the release and still return HTTP 500.
            if subprocess.check_output(view, text=True).strip() != "false":
                raise


def main():
    action, location = sys.argv[1:3]
    root = Path(location).resolve()
    with TemporaryDirectory() as temporary:
        work = Path(temporary)
        if action == "sign":
            sign_records(root, work)
            return
        row = json.loads(os.environ["MATRIX_ROW"])
        state = {"packages": json.loads((root / "snapshot-plan.json").read_text(encoding="utf-8"))["version_floor"]}
        sdk = prepare_sdk(row["profile"], work)
        destination = Path(sys.argv[3]).resolve()
        destination.mkdir(parents=True, exist_ok=True)
        groups = defaultdict(list)
        for task in row["tasks"]:
            groups[task["builder"]].append(task)
        errors = []
        for builder, tasks in groups.items():
            try:
                output = work / builder
                compile_group(builder, tasks, sdk, state, work, output)
                for task in tasks:
                    with TemporaryDirectory(dir=work) as group:
                        directory = Path(group) / task["tag"]
                        package_group(task, sdk, output, directory)
                        shutil.move(directory, destination / directory.name)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                errors.append(builder)
                print(f"Build failed for {builder}: {error}", file=sys.stderr, flush=True)
        if errors:
            raise SystemExit("Unsuccessful recipes: " + ", ".join(errors))


if __name__ == "__main__":
    main()
