"""Check the pinned public GitHub release and verify the installer before saving."""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .version import VERSION

REPOSITORY = "najiuwanan511/fanqie"
RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
ASSET_LIMIT = 1024 * 1024 * 1024
USER_AGENT = f"FanqiePublisher/{VERSION}"


@dataclass(frozen=True)
class Release:
    version: str
    filename: str
    url: str
    size: int
    digest: str


def version_parts(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", value):
        raise ValueError("更新版本号无效。")
    return tuple(map(int, value.split(".")))


def installable_release(payload, current=VERSION):
    if not isinstance(payload, dict) or payload.get("draft") is not False or payload.get("prerelease") is not False:
        return None
    tag = payload.get("tag_name", "")
    if not isinstance(tag, str) or not tag.startswith("v"):
        return None
    version = tag[1:]
    if version_parts(version) <= version_parts(current):
        return None
    ext = "exe" if version_parts(version) >= (1,6,21) else "msi"
    filename = f"FanqiePublisher-{version}-Windows-x64.{ext}"
    expected_url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{filename}"
    assets = payload.get("assets", [])
    for item in assets if isinstance(assets, list) else []:
        if not isinstance(item, dict) or item.get("name") != filename or item.get("state") != "uploaded":
            continue
        size, digest = item.get("size"), item.get("digest")
        if item.get("browser_download_url") == expected_url and type(size) is int and 0 < size <= ASSET_LIMIT and isinstance(digest, str) and re.fullmatch(r"sha256:[A-Fa-f0-9]{64}", digest):
            return Release(version, filename, expected_url, size, digest[7:].lower())
    raise ValueError(f"发现新版 {version}，但发行页尚未提供带完整校验信息的 Windows 安装包。")


class _TrustedRedirects(HTTPRedirectHandler):
    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in self.allowed:
            raise ValueError("下载地址跳转到了非预期站点。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url, allowed, accept):
    return build_opener(_TrustedRedirects(allowed)).open(
        Request(url, headers={"Accept": accept, "User-Agent": USER_AGENT}), timeout=25
    )


def check_update():
    try:
        with _open(RELEASE_API, {"api.github.com"}, "application/vnd.github+json") as result:
            payload = result.read(2 * 1024 * 1024 + 1)
    except HTTPError as exc:
        if exc.code == 404:
            raise ValueError("GitHub 上还没有可检查的公开发行版本。") from exc
        raise
    if len(payload) > 2 * 1024 * 1024:
        raise ValueError("GitHub 版本信息超出大小限制。")
    return installable_release(json.loads(payload))


class DownloadCancelled(Exception):
    pass


def download_update(release, destination, *, progress=None, cancel=None):
    def checkpoint():
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("已取消下载。")

    checkpoint()
    destination = Path(destination)
    ext = ".exe" if version_parts(release.version) >= (1,6,21) else ".msi"
    if destination.suffix.casefold() != ext or Path(release.filename).suffix.casefold() != ext:
        raise ValueError(f"请选择扩展名为 {ext} 的文件。")
    temporary = None
    try:
        with _open(release.url, {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"},
                   "application/octet-stream") as source, tempfile.NamedTemporaryFile(
                       mode="wb", prefix=".fanqie-update-", suffix=".part", dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
            digest = sha256()
            length = 0
            read = getattr(source, "read1", source.read)
            while True:
                checkpoint()
                chunk = read(64 * 1024)
                checkpoint()
                if not chunk:
                    break
                length += len(chunk)
                if length > release.size:
                    raise ValueError("安装包大小不符合发行记录。")
                digest.update(chunk)
                output.write(chunk)
                if progress:
                    progress(length, release.size)
        if length != release.size or digest.hexdigest() != release.digest:
            raise ValueError("安装包大小或 SHA-256 校验失败。")
        checkpoint()
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination
