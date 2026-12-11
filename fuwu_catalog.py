"""读取并校验 Fuwu 上的端口管理器稳定版。"""

import hashlib
import http.client
import ipaddress
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


PROJECT = "duankou"
REPOSITORY = "shiyi-log/duankou"
API_PATH = "/api/downloads/" + PROJECT
DEFAULT_BASE = "https://fuwu.1213.cc" + API_PATH
VERIFICATION_SOURCE = "heyue-release-storage"
VERSION = re.compile(r"(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})")
REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
METADATA_LIMIT = 2 * 1024 * 1024
ASSET_LIMIT = 16 * 1024 * 1024


class CatalogError(RuntimeError):
    """发行目录、下载或校验失败。"""


def _require(condition, message):
    if not condition:
        raise CatalogError(message)


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def version_key(version):
    _require(_matches(VERSION, version), "发行版本必须使用 X.Y.Z 格式")
    return tuple(int(part) for part in version.split("."))


def _release_id(value):
    if type(value) is int and value > 0:
        return str(value)
    _require(isinstance(value, str) and bool(value.strip()), "Fuwu 发行编号无效")
    return value


def _parse_json(body, filename):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result, f"{filename} 含重复字段")
            result[key] = value
        return result

    try:
        result = json.loads(body, object_pairs_hook=unique_pairs)
    except (ValueError, RecursionError) as error:
        raise CatalogError(f"{filename} 不是有效 JSON") from error
    _require(isinstance(result, dict), f"{filename} 必须是 JSON 对象")
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def _validate_descriptor(release):
    _require(isinstance(release, dict), "Fuwu 发行条目无效")
    version = release.get("version")
    version_key(version)
    _require(release.get("tag") == f"v{version}", "Fuwu 发行标签与版本不符")
    _require(_matches(REVISION, release.get("revision")), "Fuwu 发行提交无效")
    _release_id(release.get("releaseId"))
    prefix = f"releases/{PROJECT}/v{version}"
    _require(release.get("manifestKey") == f"{prefix}/manifest.json", "Fuwu 发行清单路径不符")
    _require(_matches(DIGEST, release.get("manifestSha256")), "Fuwu 发行清单摘要无效")
    return version, prefix


class Catalog:
    def __init__(self, base_url=DEFAULT_BASE):
        _require(isinstance(base_url, str) and not any(char.isspace() for char in base_url), "Fuwu 下载地址无效")
        try:
            url = urllib.parse.urlsplit(base_url)
            port = url.port
        except ValueError:
            raise CatalogError("Fuwu 下载地址无效") from None
        _require(
            url.hostname and url.username is None and url.password is None
            and port != 0 and not url.query and not url.fragment and url.path.rstrip("/") == API_PATH,
            f"Fuwu 下载地址必须指向 {API_PATH}，且不含凭据、查询或片段",
        )
        if url.scheme != "https":
            try:
                loopback = ipaddress.ip_address(url.hostname).is_loopback
            except ValueError:
                loopback = False
            _require(url.scheme == "http" and loopback, "Fuwu 下载使用 HTTPS，回环测试地址可使用 HTTP")
        self.base_url = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(_NoRedirect())

    def _fetch(self, path, limit=METADATA_LIMIT):
        request = urllib.request.Request(
            f"{self.base_url}/{path}",
            headers={"User-Agent": "Mozilla/5.0 duankou-release-client/1", "Accept-Encoding": "identity"},
        )
        try:
            with self.opener.open(request, timeout=15) as response:
                _require(response.status == 200, f"Fuwu 下载响应异常（{path}）")
                _require(response.headers.get("Content-Encoding", "identity").lower() == "identity",
                         f"Fuwu 下载编码无效（{path}）")
                length = response.headers.get("Content-Length")
                if length is not None:
                    _require(length.isascii() and length.isdecimal() and len(length) <= 10 and int(length) <= limit,
                             f"Fuwu 下载长度无效（{path}）")
                body = response.read(limit + 1)
                _require(len(body) <= limit and (length is None or len(body) == int(length)),
                         f"Fuwu 下载长度不符（{path}）")
                digest = response.headers.get("X-Fuwu-SHA256")
                if digest is not None:
                    _require(digest == hashlib.sha256(body).hexdigest(), f"Fuwu 下载响应摘要不符（{path}）")
                return body
        except urllib.error.HTTPError as error:
            error.close()
            raise CatalogError(f"Fuwu 下载失败（HTTP {error.code}，{path}）") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise CatalogError(f"Fuwu 下载失败（{path}）") from None

    def _catalog_document(self, path):
        document = _parse_json(self._fetch(path), path)
        _require(
            type(document.get("schemaVersion")) is int and document["schemaVersion"] == 1
            and document.get("project") == PROJECT and document.get("channel") == "stable",
            "Fuwu 目录的结构、项目或频道不符",
        )
        return document

    def latest(self):
        latest = self._catalog_document("stable/latest.json")
        _require(latest.get("immutable") is True and latest.get("verificationSource") == VERIFICATION_SOURCE,
                 "Fuwu 最新版本指针的验证信息不符")
        _validate_descriptor(latest)
        return latest

    def versions(self):
        releases = self._catalog_document("versions.json").get("versions")
        _require(isinstance(releases, list), "Fuwu 版本列表无效")
        seen = set()
        for release in releases:
            version, _ = _validate_descriptor(release)
            _require(version not in seen, "Fuwu 版本列表含重复版本")
            seen.add(version)
        return sorted(releases, key=lambda release: version_key(release["version"]), reverse=True)

    def version(self, version):
        version_key(version)
        for release in self.versions():
            if release["version"] == version:
                return release
        raise CatalogError(f"Fuwu 稳定频道没有版本 {version}")

    def download(self, release, destination):
        version, prefix = _validate_descriptor(release)
        manifest_body = self._fetch(f"{version}/manifest.json")
        _require(hashlib.sha256(manifest_body).hexdigest() == release["manifestSha256"],
                 "Fuwu 发行清单与目录摘要不符")
        manifest = _parse_json(manifest_body, "manifest.json")
        _require(
            type(manifest.get("schemaVersion")) is int and manifest["schemaVersion"] == 1
            and manifest.get("project") == PROJECT and manifest.get("repository") == REPOSITORY
            and manifest.get("channel") == "stable" and manifest.get("draft") is False
            and manifest.get("prerelease") is False and manifest.get("verificationSource") == VERIFICATION_SOURCE,
            "Fuwu 发行清单的项目或正式版身份不符",
        )
        _require(all(manifest.get(field) == release[field] for field in ("version", "tag", "revision"))
                 and _release_id(manifest.get("releaseId")) == _release_id(release["releaseId"]),
                 "Fuwu 发行清单与目录身份不符")

        filename = f"{PROJECT}-python-{version}.tar.gz"
        assets = manifest.get("assets")
        _require(isinstance(assets, dict) and set(assets) == {"python"}, "Fuwu 发行制品清单无效")
        asset = assets["python"]
        _require(isinstance(asset, dict) and asset.get("name") == filename
                 and asset.get("key") == f"{prefix}/{filename}", "Fuwu 发行制品路径不符")
        size, digest = asset.get("size"), asset.get("sha256")
        _require(type(size) is int and 0 < size <= ASSET_LIMIT and _matches(DIGEST, digest),
                 "Fuwu 发行制品的大小或摘要无效")
        checksums = manifest.get("checksums")
        _require(isinstance(checksums, dict) and checksums.get("name") == "SHA256SUMS"
                 and checksums.get("key") == f"{prefix}/SHA256SUMS" and checksums.get("entries") == {filename: digest}
                 and _matches(DIGEST, checksums.get("sha256")), "Fuwu 发行校验清单无效")

        sums = self._fetch(f"{version}/SHA256SUMS")
        _require(hashlib.sha256(sums).hexdigest() == checksums["sha256"], "SHA256SUMS 摘要不符")
        valid_lines = {f"{digest}  {filename}".encode(), f"{digest} *{filename}".encode()}
        _require(sums.rstrip(b"\n") in valid_lines, "SHA256SUMS 内容与发行清单不符")
        body = self._fetch(f"{version}/{filename}", size)
        _require(len(body) == size and hashlib.sha256(body).hexdigest() == digest, "Fuwu 发行制品的大小或摘要不符")

        destination = Path(destination)
        with tempfile.TemporaryDirectory(prefix=".fuwu-", dir=destination.parent) as temporary:
            verified = Path(temporary) / "verified.tar.gz"
            verified.write_bytes(body)
            os.link(verified, destination)
        return digest
