"""Turn a still raster or the first animation frame into a bounded room PNG."""

import base64
from contextlib import contextmanager
import io
import json
import os
from pathlib import PurePosixPath
import stat
import sys

from PIL import Image, ImageOps


MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_SIDE = 1600
MAX_OUTPUT = 1024 * 1024
FORMATS = ("PNG", "JPEG", "WEBP", "GIF")


@contextmanager
def open_image_file(path, root="/work"):
    parts = PurePosixPath(path).parts
    if len(parts) < 3 or parts[:2] != ("/", "work") or ".." in parts:
        raise ValueError("Choose a regular image under /work.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, flags)
    try:
        for name in parts[2:-1]:
            child = os.open(name, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_BYTES:
            raise ValueError("Choose a nonempty, singly linked regular image of at most 16 MiB.")
        yield stream


def render(data):
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError("Choose an image of at most 16 MiB.")
    with Image.open(io.BytesIO(data), formats=FORMATS) as source:
        if source.width * source.height > MAX_PIXELS:
            raise ValueError("Choose an image of at most 20 megapixels.")
        # Thumbnail JPEGs in the decoder where possible; orient the smaller
        # raster before dropping EXIF. Materialize transparency from palettes.
        source.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        mode = "RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB"
        image = ImageOps.exif_transpose(source).convert(mode)
    image.info.clear()
    while True:
        output = io.BytesIO()
        image.save(output, format="PNG")
        size = output.tell()
        if size <= MAX_OUTPUT:
            return output.getvalue()
        scale = min(0.85, (0.90 * MAX_OUTPUT / size) ** 0.5)
        image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                             Image.Resampling.LANCZOS)


def main(path):
    try:
        if path == "-":
            data = sys.stdin.buffer.read(MAX_BYTES + 1)
        else:
            with open_image_file(path) as stream:
                data = stream.read(MAX_BYTES + 1)
        png = render(data)
        result = {"png": base64.b64encode(png).decode("ascii")}
    except (FileNotFoundError, PermissionError, NotADirectoryError):
        result = {"error": "Image file unavailable. Check the /work path and its permissions."}
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        result = {"error": "Choose a readable PNG, JPEG, WebP or GIF of up to 16 MiB and 20 megapixels, without file links."}
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main(sys.argv[1])
