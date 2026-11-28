"""Package a reviewed source tree as the immutable Lantern application archive."""

from pathlib import Path
import sys
from zipfile import ZipFile, ZIP_DEFLATED


src = Path(sys.argv[1])
with ZipFile(sys.argv[2], "x", ZIP_DEFLATED) as app:
    app.writestr("__main__.py", "import runpy\nrunpy.run_module('lantern', run_name='__main__')\n")
    for path in sorted((src / "lantern").rglob("*")):
        asset = path.parent == src / "lantern/web_assets" and path.suffix in {".css", ".html", ".js"}
        if (path.suffix in {".py", ".md"} or asset) and path.is_file():
            app.write(path, path.relative_to(src).as_posix())
