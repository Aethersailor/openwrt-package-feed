"""Exercise a full publish, an upstream outage and recovery against local HTTP fixtures."""

import functools
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import request
from urllib.parse import urlsplit


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "scripts"))
spec = importlib.util.spec_from_file_location("build_feed", PROJECT / "scripts/build-feed.py")
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class PublishRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="codex-feed-test-")))
        keys = self.root / "keys"
        keys.mkdir()
        self.private = self.root / "test-key.pem"
        self.public = keys / "aethersailor-feed.pem"
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey",
                        "-noout", "-out", self.private], check=True)
        subprocess.run(["openssl", "pkey", "-in", self.private, "-pubout", "-out", self.public], check=True)
        self.web = self.root / "web"
        self.web.mkdir()
        self.generation = 0
        handler = functools.partial(QuietHandler, directory=self.web)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        opener = request.build_opener(request.ProxyHandler({}))

        def local_open(req, **kwargs):
            url = urlsplit(req.full_url)
            if url.hostname == "api.github.com":
                return opener.open(self.base + url.path, **kwargs)
            if url.hostname == "downloads.openwrt.org":
                self.assertEqual(url.path, "/.versions.json")
                return opener.open(self.base + url.path, **kwargs)
            self.assertEqual(url.hostname, "127.0.0.1")
            return opener.open(req, **kwargs)

        catalog = self.root / "releases.json"
        (self.web / ".versions.json").write_text(json.dumps({"stable_version": "25.12.6"}))
        catalog.write_text(json.dumps({"releases": [
            {"repository": "fixtures/alpha"}, {"repository": "fixtures/bravo"},
        ]}))
        self.enterContext(patch("feed_sources.urlopen", local_open))
        self.enterContext(patch.multiple(feed, ROOT=self.root, CATALOG=catalog, PUBLISHED_FEED=self.base + "/site"))
        self.enterContext(patch.object(feed, "build_resolvers", return_value={}))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("GH_TOKEN", None)

    def release(self, name, version):
        output = self.web / f"{name}-{version}.apk"
        subprocess.run(["docker", "run", "--rm", "--network", "none",
                        "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{self.web}:/packages",
                        feed.APK_IMAGE, "apk", "mkpkg", "-I", f"name:{name}", "-I", f"version:{version}",
                        "-I", "arch:x86_64", "-o", f"/packages/{output.name}"], check=True)
        api = self.web / "repos/fixtures" / name / "releases/latest"
        api.parent.mkdir(parents=True, exist_ok=True)
        api.write_text(json.dumps({"tag_name": f"v{version}", "assets": [{
            "name": output.name, "state": "uploaded", "size": output.stat().st_size,
            "browser_download_url": f"{self.base}/{output.name}",
            "digest": "sha256:" + hashlib.sha256(output.read_bytes()).hexdigest(),
        }]}))
        return api

    def publish(self):
        self.generation += 1
        candidate = self.root / f"generation-{self.generation}"
        os.environ["APK_SIGNING_KEY"] = self.private.read_text()
        with patch.object(sys, "argv", ["build-feed.py", str(candidate)]):
            feed.main()
        if not (candidate / "release-state.json").is_file():
            return False
        link = self.web / "next"
        link.symlink_to(candidate, target_is_directory=True)
        link.replace(self.web / "site")
        return True

    def assert_published(self, alpha, bravo, failed):
        site = self.web / "site"
        paths = [f"openwrt/apk/{tree}/packages/x86_64"
                 for tree in ("release", "snapshots")]
        for path in paths:
            self.assertEqual(json.loads((site / path / "index.json").read_bytes())["packages"],
                             {"alpha": alpha, "bravo": bravo})
        state = json.loads((site / "release-state.json").read_bytes())
        self.assertEqual(len(state.get("failed_sources", [])), int(failed))
        subprocess.run(["openssl", "dgst", "-sha256", "-verify", self.public,
                        "-signature", site / "release-state.sig", site / "release-state.json"], check=True)
        subprocess.run(["docker", "run", "--rm", "--network", "none", "-v", f"{site}:/feed:ro",
                        feed.APK_IMAGE, "apk", "--keys-dir", "/feed/keys", "verify",
                        *(f"/feed/{path}/packages.adb" for path in paths)], check=True)

    def test_updates_continue_and_failed_source_catches_up(self):
        self.release("alpha", "1.0-r1")
        self.release("bravo", "1.0-r1")
        self.assertTrue(self.publish())
        self.assert_published("1.0-r1", "1.0-r1", failed=False)
        files = self.web / "site" / feed.PACKAGE_FILES
        old_bravo = next(files.glob("bravo-*.apk")).name

        alpha = self.release("alpha", "2.0-r1")
        pending = alpha.with_name("unavailable")
        alpha.rename(pending)
        self.release("bravo", "2.0-r1")
        self.assertTrue(self.publish())
        self.assert_published("1.0-r1", "2.0-r1", failed=True)
        self.assertTrue((files / old_bravo).is_file())

        pending.rename(alpha)
        self.assertTrue(self.publish())
        self.assert_published("2.0-r1", "2.0-r1", failed=False)
        self.assertFalse(self.publish())

    def test_unverified_update_and_status_only_checks(self):
        alpha = self.release("alpha", "1.0-r1")
        self.release("bravo", "1.0-r1")
        self.assertTrue(self.publish())
        # A metadata outage alone must not cause an identical site to be uploaded.
        saved = alpha.read_bytes()
        alpha.unlink()
        self.assertFalse(self.publish())
        alpha.write_bytes(saved)
        self.assertFalse(self.publish())

        self.release("alpha", "2.0-r1")
        asset = self.web / "alpha-2.0-r1.apk"
        good = asset.read_bytes()
        asset.write_bytes(b"incomplete download")
        self.release("bravo", "2.0-r1")
        self.assertTrue(self.publish())
        self.assert_published("1.0-r1", "2.0-r1", failed=True)
        asset.write_bytes(good)
        self.assertTrue(self.publish())
        self.assert_published("2.0-r1", "2.0-r1", failed=False)


if __name__ == "__main__":
    unittest.main()
