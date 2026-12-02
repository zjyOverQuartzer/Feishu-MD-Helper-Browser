"""Bounded, validated image reads and public-address-only remote downloads."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import http.client
import io
import ipaddress
from pathlib import Path
import random
import socket
import ssl
import time
from urllib.parse import quote, unquote, urljoin, urlsplit

from PIL import Image, UnidentifiedImageError

MAX_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 60_000_000
FORMATS = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif", "WEBP": ".webp", "BMP": ".bmp"}


class ImageError(Exception):
    pass


class _Retryable(ImageError):
    pass


@dataclass(frozen=True)
class ImageData:
    data: bytes
    name: str
    format: str
    sha256: str


def _public_address(host, port):
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise _Retryable(f"解析图片域名失败：{exc}") from exc
    ips = list(dict.fromkeys(item[4][0] for item in answers))
    if not ips:
        raise ImageError("图片域名没有可用地址。")
    try:
        # Refuse mixed public/private DNS answers as well as loopback and link-local.
        if any(not ipaddress.ip_address(ip.split("%")[0]).is_global for ip in ips):
            raise ImageError("网络图片地址解析到了非公网地址，已拒绝访问。")
    except ValueError as exc:
        raise ImageError("图片域名返回了无效地址。") from exc
    return ips[0]


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


def _download_once(url, connect_timeout, read_timeout, max_bytes):
    current = url
    for _ in range(6):
        try:
            parsed = urlsplit(current)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
                raise ImageError("只支持 HTTP 和 HTTPS 图片地址。")
            if parsed.username is not None or parsed.password is not None:
                raise ImageError("不允许包含用户名或密码的图片地址。")
            host = parsed.hostname.encode("idna").decode("ascii")
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            ip = _public_address(host, port)
            cls = _PinnedHTTPS if parsed.scheme.lower() == "https" else _PinnedHTTP
            conn = cls(host, port, ip, connect_timeout)
            try:
                target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
                if parsed.query:
                    target += "?" + quote(parsed.query, safe="/%:@!$&'()*+,;=?-._~")
                conn.request("GET", target, headers={"Accept": "image/*", "User-Agent": "Feishu-MD-Helper/1.0"})
                if conn.sock:
                    conn.sock.settimeout(read_timeout)
                response = conn.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location:
                        raise ImageError("图片重定向缺少目标地址。")
                    current = urljoin(current, location)
                    continue
                if response.status == 429 or response.status >= 500:
                    raise _Retryable(f"下载图片 HTTP {response.status}")
                if response.status != 200:
                    raise ImageError(f"下载图片 HTTP {response.status}")
                length = response.getheader("Content-Length")
                if length and int(length) > max_bytes:
                    raise ImageError("图片超过 20 MiB 限制。")
                chunks, total = [], 0
                while True:
                    chunk = response.read(min(65536, max_bytes + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > max_bytes:
                        raise ImageError("图片超过 20 MiB 限制。")
                return b"".join(chunks), unquote(Path(parsed.path).name)
            finally:
                conn.close()
        except ImageError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            raise _Retryable(f"下载图片失败：{exc}") from exc
        except ValueError as exc:
            raise ImageError(f"图片地址或响应无效：{exc}") from exc
    raise ImageError("图片重定向次数过多。")


def download_public_image(url, *, connect_timeout=8, read_timeout=20, max_bytes=MAX_BYTES, attempts=3):
    for attempt in range(attempts):
        try:
            return _download_once(url, connect_timeout, read_timeout, max_bytes)
        except _Retryable:
            if attempt + 1 == attempts:
                raise
            time.sleep(min(8, 0.5 * 2 ** attempt) + random.uniform(0, 0.25))
    raise AssertionError("unreachable")


class ImageProcessor:
    def __init__(self, downloader=download_public_image, max_bytes=MAX_BYTES):
        self.downloader = downloader
        self.max_bytes = max_bytes
        self.by_source = {}
        self.by_hash = OrderedDict()
        self.cached_bytes = 0

    def load(self, image):
        key = (image.get("url") or image["source"]) if image["remote"] else image["local_path"]
        if key and key in self.by_source and self.by_source[key][0] in self.by_hash:
            digest, source_name = self.by_source[key]
            self.by_hash.move_to_end(digest)
            cached = self.by_hash[digest]
            return cached if cached.name == source_name else ImageData(cached.data, source_name, cached.format, digest)
        if image["remote"]:
            raw, name = self.downloader(image.get("url") or image["source"])
        else:
            if not image["local_path"]:
                raise ImageError("不支持该图片地址协议。")
            path = Path(image["local_path"])
            if not path.is_file():
                raise ImageError(f"图片文件不存在：{path}")
            if path.stat().st_size > self.max_bytes:
                raise ImageError("图片超过 20 MiB 限制。")
            with path.open("rb") as stream:
                raw = stream.read(self.max_bytes + 1)
            name = path.name
        if not raw or len(raw) > self.max_bytes:
            raise ImageError("图片为空或超过 20 MiB 限制。")
        try:
            with Image.open(io.BytesIO(raw)) as im:
                fmt = im.format
                if fmt not in FORMATS:
                    raise ImageError(f"不支持的图片格式：{fmt or '未知'}。")
                if im.width * im.height > MAX_PIXELS:
                    raise ImageError("图片像素数过大。")
                im.verify()
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
            raise ImageError(f"图片文件无效或损坏：{exc}") from exc
        digest = hashlib.sha256(raw).hexdigest()
        stem = Path(name or "image").stem[:180] or "image"
        source_name = stem + FORMATS[fmt]
        if digest in self.by_hash:
            cached = self.by_hash[digest]
            item = cached if cached.name == source_name else ImageData(cached.data, source_name, fmt, digest)
            self.by_hash.move_to_end(digest)
        else:
            item = ImageData(raw, source_name, fmt, digest)
            self.by_hash[digest] = item
            self.cached_bytes += len(raw)
            while self.cached_bytes > 80 * 1024 * 1024 and len(self.by_hash) > 1:
                _, old = self.by_hash.popitem(last=False)
                self.cached_bytes -= len(old.data)
        if key:
            self.by_source[key] = (digest, source_name)
        return item
