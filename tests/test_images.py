import io
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

from PIL import Image
import pytest

from app import images
from app.images import ImageError, ImageProcessor, download_public_image


def png_bytes():
    out = io.BytesIO()
    Image.new("RGB", (8, 6), "purple").save(out, "PNG")
    return out.getvalue()


def test_unicode_local_path_fingerprint_and_content_dedup(tmp_path):
    a, b = tmp_path / "图片 甲.png", tmp_path / "图片 乙.png"
    a.write_bytes(png_bytes())
    b.write_bytes(a.read_bytes())
    processor = ImageProcessor()
    first = processor.load({"source": str(a), "local_path": str(a), "remote": False})
    second = processor.load({"source": str(b), "local_path": str(b), "remote": False})
    assert first.sha256 == second.sha256
    assert first.data == second.data and first.name != second.name
    assert len(processor.by_hash) == 1


def test_missing_invalid_and_oversized_images_are_reported(tmp_path):
    processor = ImageProcessor(max_bytes=16)
    path = tmp_path / "缺失.png"
    spec = {"source": str(path), "local_path": str(path), "remote": False}
    with pytest.raises(ImageError, match="不存在"):
        processor.load(spec)
    path.write_bytes(b"not an image")
    with pytest.raises(ImageError, match="无效或损坏"):
        processor.load(spec)
    path.write_bytes(png_bytes())
    with pytest.raises(ImageError, match="超过"):
        processor.load(spec)


def test_remote_download_and_repeat_source_cache(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            data = png_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # Only the local test overrides DNS policy; production rejects loopback.
        monkeypatch.setattr(images, "_public_address", lambda host, port: "127.0.0.1")
        url = f"http://localhost:{server.server_port}/picture.png"
        processor = ImageProcessor()
        spec = {"source": url, "url": url, "remote": True, "local_path": ""}
        first = processor.load(spec)
        assert first.data == png_bytes()
        monkeypatch.setattr(processor, "downloader", lambda url: pytest.fail("must use cache"))
        assert processor.load(spec).sha256 == first.sha256
    finally:
        server.shutdown()
        server.server_close()


def test_private_and_mixed_dns_results_are_rejected(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80)),
    ])
    with pytest.raises(ImageError, match="非公网"):
        download_public_image("http://example.test/image.png", attempts=1)
