import hashlib
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fuwu_catalog import API_PATH, Catalog, CatalogError


def digest(body):
    return hashlib.sha256(body).hexdigest()


def published_release(version, body=b"verified release", **manifest_fields):
    prefix = f"releases/duankou/v{version}"
    filename = f"duankou-python-{version}.tar.gz"
    checksum = digest(body)
    sums = f"{checksum}  {filename}\n".encode()
    manifest = {
        "schemaVersion": 1, "project": "duankou", "channel": "stable",
        "repository": "shiyi-log/duankou", "version": version, "tag": f"v{version}",
        "revision": "a" * 40, "releaseId": 123, "draft": False, "prerelease": False,
        "verificationSource": "heyue-release-storage",
        "assets": {"python": {"name": filename, "key": f"{prefix}/{filename}",
                              "size": len(body), "sha256": checksum}},
        "checksums": {"name": "SHA256SUMS", "key": f"{prefix}/SHA256SUMS",
                      "sha256": digest(sums), "entries": {filename: checksum}},
        **manifest_fields,
    }
    manifest_body = json.dumps(manifest).encode()
    release = {
        "version": version, "tag": f"v{version}", "revision": "a" * 40, "releaseId": "123",
        "manifestKey": f"{prefix}/manifest.json", "manifestSha256": digest(manifest_body),
    }
    routes = {
        f"{version}/manifest.json": manifest_body,
        f"{version}/SHA256SUMS": sums,
        f"{version}/{filename}": body,
    }
    return release, routes


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.routes = {}
        self.requests = []
        routes, requests = self.routes, self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                item = routes.get(self.path.removeprefix(API_PATH + "/"))
                if item is None:
                    self.send_error(404)
                    return
                if isinstance(item, str):
                    self.send_response(302)
                    self.send_header("Location", item)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(item)))
                self.send_header("X-Fuwu-SHA256", digest(item))
                self.end_headers()
                self.wfile.write(item)

            def log_message(self, fmt, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.catalog = Catalog(f"http://127.0.0.1:{self.server.server_port}{API_PATH}")
        self.metadata = {"schemaVersion": 1, "project": "duankou", "channel": "stable"}

    def add_releases(self, latest, *history):
        self.routes["versions.json"] = json.dumps({**self.metadata, "versions": [*history, latest]}).encode()
        self.routes["stable/latest.json"] = json.dumps({
            **self.metadata, **latest, "releaseId": int(latest["releaseId"]),
            "immutable": True, "verificationSource": "heyue-release-storage",
        }).encode()

    def test_select_latest_and_published_previous_version(self):
        old, assets = published_release("1.0.9")
        current, current_assets = published_release("1.0.10", b"upgrade")
        self.routes.update(assets)
        self.routes.update(current_assets)
        self.add_releases(current, old)

        self.assertEqual(self.catalog.latest()["version"], "1.0.10")
        self.assertEqual([item["version"] for item in self.catalog.versions()], ["1.0.10", "1.0.9"])
        with self.assertRaisesRegex(CatalogError, "没有版本"):
            self.catalog.version("1.0.8")
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "archive"
            self.assertEqual(self.catalog.download(self.catalog.version("1.0.9"), destination),
                             digest(b"verified release"))
            self.assertEqual(destination.read_bytes(), b"verified release")
            with self.assertRaises(FileExistsError):
                self.catalog.download(self.catalog.latest(), destination)
            self.assertEqual(destination.read_bytes(), b"verified release")

    def test_manifest_identity_failure_leaves_archive_absent(self):
        release, routes = published_release("1.0.2", repository="another/repo")
        self.routes.update(routes)
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "archive"
            with self.assertRaisesRegex(CatalogError, "正式版身份不符"):
                self.catalog.download(release, destination)
            self.assertFalse(destination.exists())
        self.assertNotIn(f"{API_PATH}/1.0.2/SHA256SUMS", self.requests)

    def test_corrupt_archive_rejected_even_with_valid_response_digest(self):
        release, routes = published_release("1.0.2", b"good")
        self.routes.update(routes)
        self.routes["1.0.2/duankou-python-1.0.2.tar.gz"] = b"evil"
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "archive"
            with self.assertRaisesRegex(CatalogError, "制品的大小或摘要不符"):
                self.catalog.download(release, destination)
            self.assertFalse(destination.exists())

    def test_rejects_redirect_and_invalid_catalog_paths(self):
        self.routes["versions.json"] = API_PATH + "/invalid"
        with self.assertRaisesRegex(CatalogError, "HTTP 302"):
            self.catalog.versions()
        self.assertEqual(self.requests, [f"{API_PATH}/versions.json"])
        release, _ = published_release("1.0.2")
        release["manifestKey"] = "releases/elsewhere/v1.0.2/manifest.json"
        self.add_releases(release)
        with self.assertRaisesRegex(CatalogError, "清单路径不符"):
            self.catalog.latest()
        with self.assertRaisesRegex(CatalogError, "使用 HTTPS"):
            Catalog("http://example.com" + API_PATH)


if __name__ == "__main__":
    unittest.main()
