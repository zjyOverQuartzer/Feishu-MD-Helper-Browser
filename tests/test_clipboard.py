import io
import re

from PIL import Image
import pytest

from app.clipboard import ClipboardError, clipboard_image_formats, html_clipboard_bytes


def test_cf_html_offsets_count_utf8_bytes():
    fragment = "<p>中文🙂</p>"
    data = html_clipboard_bytes(fragment)
    fields = {name.decode(): int(value) for name, value in re.findall(rb"(StartHTML|EndHTML|StartFragment|EndFragment):(\d+)", data)}
    assert data[fields["StartFragment"]:fields["EndFragment"]].decode("utf-8") == fragment
    assert data[fields["StartHTML"]:fields["EndHTML"]].startswith(b"<html>")


def test_clipboard_image_retains_transparency_in_png():
    output = io.BytesIO()
    Image.new("RGBA", (2, 2), (255, 0, 0, 64)).save(output, "PNG")
    png, dib = clipboard_image_formats(output.getvalue())
    assert Image.open(io.BytesIO(png)).getpixel((0, 0)) == (255, 0, 0, 64)
    assert dib and not dib.startswith(b"BM")
