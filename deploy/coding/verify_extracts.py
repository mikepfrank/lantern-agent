"""Reproduce PDF text in a read-only coding container. Only attest exact matches."""

from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile


PDF_LIMIT = 32 * 1024 * 1024
TEXT_LIMIT = 16 * 1024 * 1024
PDFTOTEXT = "/usr/bin/pdftotext"


@contextmanager
def imports_directory():
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    work = os.open("/work", flags)
    try:
        parent = os.open("imports", flags, dir_fd=work)
    finally:
        os.close(work)
    try:
        yield parent
    finally:
        os.close(parent)


@contextmanager
def plain_file(parent, name, limit):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            raise ValueError("Unsupported file")
        yield stream


def extracted_digest(source, layout):
    # The broker limits output with RLIMIT_FSIZE and a bounded tmpfs. Pass
    # only the pinned PDF descriptor. No workspace paths reach Poppler.
    fd = source.fileno()
    args = [PDFTOTEXT]
    if layout:
        args.append("-layout")
    with tempfile.TemporaryFile() as output:
        subprocess.run([*args, f"/proc/self/fd/{fd}", "-"], pass_fds=(fd,),
                       stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                       timeout=5, check=True)
        if not 0 < output.tell() <= TEXT_LIMIT:
            raise ValueError("Unsupported output")
        output.seek(0)
        return hashlib.file_digest(output, "sha256").hexdigest()


def verify(name, digest):
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,115}\.[Pp][Dd][Ff]", name)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        return {"status": "unavailable"}
    try:
        with imports_directory() as parent, plain_file(parent, name, PDF_LIMIT) as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                return {"status": "source_mismatch"}
            with plain_file(parent, name[:-4] + ".txt", TEXT_LIMIT) as candidate:
                expected = hashlib.file_digest(candidate, "sha256").hexdigest()
            for method in ("layout", "default"):
                if extracted_digest(source, method == "layout") == expected:
                    return {"status": "verified", "method": method, "sha256": expected}
            return {"status": "text_mismatch"}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"status": "unavailable"}


def main(args):
    replies = []
    if len(args) in (2, 4):
        replies = [verify(name, digest) for name, digest in zip(args[::2], args[1::2])]
    print(json.dumps(replies, separators=(",", ":")))


if __name__ == "__main__":
    main(sys.argv[1:])
