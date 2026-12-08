"""Build a small preview from the first readable raster images in an HTML result."""
from __future__ import annotations

import base64
from html.parser import HTMLParser
from io import BytesIO
import os
import re
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageOps

from cc_remote.attachments import MAX_IMAGE_DIMENSION, MAX_IMAGE_PIXELS, image_dimensions
from cc_remote.protocol import PREVIEW_ASSET_MAX_BYTES
from cc_remote.wrapper.preview_capabilities import PreviewCapability
from cc_remote.wrapper.session_files import PreviewAuthorizationNeeded, read_session_file


_HTML_SUFFIXES = frozenset({".htm", ".html"})
_HTML_MAX_BYTES = 2 * 1024 * 1024
_RASTER_FORMATS = {
    ".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG",
    ".gif": "GIF", ".webp": "WEBP", ".avif": "AVIF",
}
_RASTER_SUFFIXES = frozenset(_RASTER_FORMATS)
_INLINE_IMAGE = re.compile(r"^data:image/(png|jpeg|gif|webp|avif);base64,", re.I)
_MAX_IMAGE_CANDIDATES = 12
_TILE_SIZE = (192, 108)


class _BodyImages(HTMLParser):
    CDATA_CONTENT_ELEMENTS = (
        *HTMLParser.CDATA_CONTENT_ELEMENTS,
        "title", "textarea", "xmp", "iframe", "noscript",
    )

    def __init__(self):
        super().__init__()
        self.sources: list[str] = []
        self._in_head = False
        self._template_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            self._in_head = True
        elif tag == "body":
            self._in_head = False
        elif tag == "template":
            self._template_depth += 1
        elif tag == "img" and not (self._in_head or self._template_depth):
            if len(self.sources) < _MAX_IMAGE_CANDIDATES:
                src = next((value.strip() for name, value in attrs if name == "src" and value), "")
                if src:
                    self.sources.append(src)

    def handle_endtag(self, tag):
        if tag == "head":
            self._in_head = False
        elif tag == "template":
            self._template_depth = max(0, self._template_depth - 1)


def _image_tile(
    cwd: str, html_path: str, src: str, capabilities: dict[str, PreviewCapability],
) -> Image.Image | None:
    try:
        inline = _INLINE_IMAGE.match(src)
        if inline:
            image_format = inline[1].upper()
            data = base64.b64decode("".join(src[inline.end():].split()), validate=True)
        else:
            url = urlsplit(src)
            relative = unquote(url.path)
            if url.scheme or url.netloc or relative.startswith(("/", "~")) or "\\" in relative:
                return None
            image_format = _RASTER_FORMATS.get(os.path.splitext(relative)[1].lower())
            if image_format is None:
                return None
            _, data, _, _ = read_session_file(
                cwd, os.path.join(os.path.dirname(html_path), relative),
                allowed_suffixes=_RASTER_SUFFIXES, max_bytes=PREVIEW_ASSET_MAX_BYTES,
                allow_truncate=False, allowed_external_paths=capabilities,
            )

        # WebP may allocate its canvas during open(). Check its header first.
        if image_format == "WEBP":
            dimensions = image_dimensions(data, "image/webp")
            if (not dimensions or max(dimensions) > MAX_IMAGE_DIMENSION
                    or dimensions[0] * dimensions[1] > MAX_IMAGE_PIXELS):
                return None
        with Image.open(BytesIO(data), formats=[image_format]) as source:
            if (max(source.size) > MAX_IMAGE_DIMENSION
                    or source.width * source.height > MAX_IMAGE_PIXELS):
                return None
            ImageOps.exif_transpose(source, in_place=True)
            source.thumbnail(_TILE_SIZE, Image.Resampling.LANCZOS)
            tile = Image.new("RGBA", _TILE_SIZE)
            tile.paste(source.convert("RGBA"), (
                (_TILE_SIZE[0] - source.width) // 2,
                (_TILE_SIZE[1] - source.height) // 2,
            ))
            return tile
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return None


def read_html_preview_thumbnail(
    cwd: str, path: str, capabilities: dict[str, PreviewCapability],
) -> bytes:
    try:
        relative, html, _, _ = read_session_file(
            cwd, path, allowed_suffixes=_HTML_SUFFIXES, max_bytes=_HTML_MAX_BYTES,
            allow_truncate=False, allowed_external_paths=capabilities,
        )
    except PreviewAuthorizationNeeded as exc:
        # A passive card may use existing capabilities. It cannot prompt or grant one.
        raise ValueError("HTML 缩略图不可用") from exc

    parser = _BodyImages()
    try:
        parser.feed(html.decode("utf-8-sig"))
        parser.close()
    except AssertionError as exc:
        raise ValueError("无法读取 HTML 缩略图") from exc

    tiles = []
    for src in parser.sources:
        tile = _image_tile(cwd, relative, src, capabilities)
        if tile is not None:
            tiles.append(tile)
            if len(tiles) == 2:
                break
    if not tiles:
        raise ValueError("没有可用的 HTML 缩略图")

    # The two equal-width tiles share a single response on the image channel.
    strip = Image.new("RGBA", (_TILE_SIZE[0] * len(tiles), _TILE_SIZE[1]))
    for index, tile in enumerate(tiles):
        strip.paste(tile, (index * _TILE_SIZE[0], 0))
    output = BytesIO()
    strip.save(output, format="PNG")
    return output.getvalue()
