"""Windows clipboard fallback with conservative backup and restoration."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import io
import os
import threading
import time

from PIL import Image


class ClipboardError(Exception):
    pass


def html_clipboard_bytes(fragment):
    """Build CF_HTML with byte offsets, not character offsets."""
    prefix = b"<html><body><!--StartFragment-->"
    suffix = b"<!--EndFragment--></body></html>"
    body = prefix + fragment.encode("utf-8") + suffix
    template = "Version:1.0\r\nStartHTML:{:010d}\r\nEndHTML:{:010d}\r\nStartFragment:{:010d}\r\nEndFragment:{:010d}\r\n"
    header_length = len(template.format(0, 0, 0, 0).encode("ascii"))
    header = template.format(header_length, header_length + len(body), header_length + len(prefix),
                             header_length + len(prefix) + len(fragment.encode("utf-8"))).encode("ascii")
    return header + body + b"\0"


def clipboard_image_formats(data):
    try:
        with Image.open(io.BytesIO(data)) as image:
            if getattr(image, "is_animated", False):
                raise ClipboardError("真实剪贴板方式无法保证保留动图，请改用模拟粘贴。")
            png = io.BytesIO()
            image.convert("RGBA").save(png, "PNG")
            bmp = io.BytesIO()
            image.convert("RGB").save(bmp, "BMP")
            return png.getvalue(), bmp.getvalue()[14:]
    except (OSError, ValueError) as exc:
        raise ClipboardError(f"图片无法写入剪贴板：{exc}") from exc


_LOCK = threading.Lock()


class WindowsClipboard:
    # Standard formats represented by movable global memory. GDI handles and
    # unknown registered formats are deliberately not overwritten.
    SAFE_STANDARD = {1, 7, 8, 13, 15, 16, 17}
    SAFE_REGISTERED = {"HTML Format", "PNG", "Rich Text Format", "Preferred DropEffect"}
    MAX_SNAPSHOT_BYTES = 100 * 1024 * 1024

    def __init__(self):
        if os.name != "nt":
            raise ClipboardError("真实剪贴板方式目前只支持 Windows。")
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user.OpenClipboard.argtypes = [wintypes.HWND]
        self.user.OpenClipboard.restype = wintypes.BOOL
        self.user.CloseClipboard.restype = wintypes.BOOL
        self.user.EmptyClipboard.restype = wintypes.BOOL
        self.user.EnumClipboardFormats.argtypes = [wintypes.UINT]
        self.user.EnumClipboardFormats.restype = wintypes.UINT
        self.user.GetClipboardData.argtypes = [wintypes.UINT]
        self.user.GetClipboardData.restype = wintypes.HANDLE
        self.user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        self.user.SetClipboardData.restype = wintypes.HANDLE
        self.user.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        self.user.RegisterClipboardFormatW.restype = wintypes.UINT
        self.user.GetClipboardFormatNameW.argtypes = [wintypes.UINT, wintypes.LPWSTR, ctypes.c_int]
        self.user.GetClipboardFormatNameW.restype = ctypes.c_int
        self.user.GetClipboardSequenceNumber.restype = wintypes.DWORD
        self.kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        self.kernel.GlobalAlloc.restype = wintypes.HGLOBAL
        self.kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
        self.kernel.GlobalLock.restype = ctypes.c_void_p
        self.kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        self.kernel.GlobalSize.argtypes = [wintypes.HGLOBAL]
        self.kernel.GlobalSize.restype = ctypes.c_size_t
        self.kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]

    @contextmanager
    def _opened(self):
        for _ in range(10):
            if self.user.OpenClipboard(None):
                break
            time.sleep(0.05)
        else:
            raise ClipboardError("剪贴板正在被其他程序使用，请稍后重试。")
        try:
            yield
        finally:
            self.user.CloseClipboard()

    def _format_name(self, fmt):
        buf = ctypes.create_unicode_buffer(256)
        return buf.value if self.user.GetClipboardFormatNameW(fmt, buf, len(buf)) else ""

    def _snapshot(self):
        result, fmt, total = [], 0, 0
        while True:
            fmt = self.user.EnumClipboardFormats(fmt)
            if not fmt:
                break
            name = self._format_name(fmt) if fmt >= 0xC000 else ""
            if fmt not in self.SAFE_STANDARD and name not in self.SAFE_REGISTERED:
                raise ClipboardError(f"当前剪贴板包含无法安全恢复的格式（{name or fmt}），请先复制普通文本后重试。")
            handle = self.user.GetClipboardData(fmt)
            if not handle:
                raise ClipboardError("无法完整备份当前剪贴板，已停止。")
            size = self.kernel.GlobalSize(handle)
            total += size
            if not size or total > self.MAX_SNAPSHOT_BYTES:
                raise ClipboardError("当前剪贴板无法完整备份或内容过大，已停止。")
            ptr = self.kernel.GlobalLock(handle)
            if not ptr:
                raise ClipboardError("无法读取当前剪贴板，已停止。")
            try:
                result.append((fmt, ctypes.string_at(ptr, size)))
            finally:
                self.kernel.GlobalUnlock(handle)
        return result

    def _set_all(self, items):
        if not self.user.EmptyClipboard():
            raise ClipboardError("无法清空剪贴板。")
        for fmt, data in items:
            handle = self.kernel.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            if not handle:
                raise ClipboardError("无法分配剪贴板内存。")
            ptr = self.kernel.GlobalLock(handle)
            if not ptr:
                self.kernel.GlobalFree(handle)
                raise ClipboardError("无法写入剪贴板内存。")
            ctypes.memmove(ptr, data, len(data))
            self.kernel.GlobalUnlock(handle)
            if not self.user.SetClipboardData(fmt, handle):
                self.kernel.GlobalFree(handle)
                raise ClipboardError("写入剪贴板失败。")

    def _use(self, items, paste):
        with _LOCK:
            saved = None
            try:
                with self._opened():
                    saved = self._snapshot()
                    try:
                        self._set_all(items)
                    except Exception:
                        self._set_all(saved)
                        raise
                sequence = self.user.GetClipboardSequenceNumber()
                paste()
                time.sleep(0.3)
            finally:
                if saved is not None:
                    with self._opened():
                        # Do not overwrite another program/user's newer copy.
                        if self.user.GetClipboardSequenceNumber() == locals().get("sequence"):
                            self._set_all(saved)

    def paste_html(self, html, plain, paste):
        fmt = self.user.RegisterClipboardFormatW("HTML Format")
        self._use([(fmt, html_clipboard_bytes(html)), (13, (plain + "\0").encode("utf-16le"))], paste)

    def paste_image(self, data, paste):
        png, dib = clipboard_image_formats(data)
        fmt = self.user.RegisterClipboardFormatW("PNG")
        self._use([(fmt, png), (8, dib)], paste)
