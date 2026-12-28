"""Host-side Docker broker. Run from its operator-owned systemd unit only."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import selectors
import socket
import stat
import subprocess
import time
from typing import NamedTuple


DOCKER = "/usr/bin/docker"
IMAGE_FILE = Path("/etc/lantern/coding-image")
VOLUME = Path("/var/lib/lanterncode/work")
LABEL = "org.lantern.coding-broker=1"
NAME = "lantern-coding-command"
COMMAND_LIMIT = 16 * 1024
REQUEST_LIMIT = 100 * 1024
OUTPUT_LIMIT = 16 * 1024
SHELL_SECONDS = 120
HELPER_SECONDS = 30
CLONE_SECONDS = 240
ENGINE_TIMEOUT = 6
PDF_HERITAGE = "heritage/lmstudio-chat.pdf"
HERITAGE_COPY = "/var/lib/lanterncode/heritage.pdf"
ACTION_LOCK = "/var/lib/lanterncode/action.lock"
PDF_REPLY_LIMIT = 1400000  # One base64-encoded 1 MiB PNG plus its small JSON envelope.
IMAGE_SOURCE_LIMIT = 16 * 1024 * 1024
IMPORT_OBJECTS = Path("/var/lib/lantern-imports/objects")
IMPORT_LIMIT = 32 * 1024 * 1024
EXTRACT_OUTPUT_LIMIT = 16 * 1024 * 1024
SELECTION_FILE_LIMIT = 16 * 1024 * 1024
CLONE_PACKS = Path("/var/lib/lantern-imports/clone-packs")
PACK_LIMIT = 192 * 1024 * 1024
CHECKOUT_LIMIT = 1280 * 1024 * 1024
SELECTION_LIMIT = 64 * 1024 * 1024 + 256 * 1024  # Blob bytes plus the manifest line.


class PdfPage(NamedTuple):
    path: str
    page: int


class RasterInput(NamedTuple):
    path: str | None
    data: bytes = b""


class BadRequest(ValueError):
    pass


class FileImport(NamedTuple):
    filename: str
    sha256: str


class VerifyExtracts(NamedTuple):
    sources: tuple[FileImport, ...]


class RepoClone(NamedTuple):
    repo: str
    commit: str
    sha256: str


class RepoSelection(RepoClone):
    """An import of selected blobs, using the clone spool and isolated receiver."""
    __slots__ = ()


def clone_request(repo, commit, sha256, *, selection=False):
    if (not isinstance(repo, str) or repo.endswith((".", ".git")) or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?/[a-z0-9_][a-z0-9._-]{0,99}", repo)):
        raise BadRequest("Use the canonical GitHub owner/repository from the grant.")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise BadRequest("The host must supply the full approved commit.")
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise BadRequest("The host must supply the full verified pack digest.")
    return (RepoSelection if selection else RepoClone)(repo, commit, sha256)


def import_request(filename, sha256):
    if not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", filename):
        raise BadRequest("An import needs one plain ASCII filename of at most 120 characters.")
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise BadRequest("An import needs the complete lowercase SHA-256 from the approved grant.")
    return FileImport(filename, sha256)


def extract_request(sources):
    if not isinstance(sources, list) or not 1 <= len(sources) <= 2:
        raise BadRequest("Supply one or two delivered PDF names and digests.")
    checked = []
    for item in sources:
        if not isinstance(item, list) or len(item) != 2:
            raise BadRequest("Expected a PDF filename and SHA-256.")
        source = import_request(*item)
        if not source.filename.lower().endswith(".pdf") or any(s.filename == source.filename for s in checked):
            raise BadRequest("Expected distinct PDF sources.")
        checked.append(source)
    return VerifyExtracts(tuple(checked))


def checked_extracts(results, count):
    """Keep workspace text, errors and arbitrary helper output out of reviewer packets."""
    if not isinstance(results, list) or len(results) != count:
        raise ValueError("Incomplete extract check")
    for row in results:
        if isinstance(row, dict):
            if set(row) == {"status"} and row["status"] in ("unavailable", "source_mismatch", "text_mismatch"):
                continue
            if (set(row) == {"status", "method", "sha256"} and row["status"] == "verified"
                    and row["method"] in ("layout", "default") and isinstance(row["sha256"], str)
                    and re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
                continue
        raise ValueError("Invalid extract check")
    return results


@contextmanager
def open_import_object(request):
    # This directory has an operator-owned parent. Never pass its worker-owned
    # filenames to Docker, which would resolve them with daemon privileges.
    directory, limit = (CLONE_PACKS, PACK_LIMIT) if isinstance(request, RepoClone) else (IMPORT_OBJECTS, IMPORT_LIMIT)
    if isinstance(request, RepoSelection):
        limit = SELECTION_LIMIT
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        fd = os.open(directory / request.sha256, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise BadRequest(f"The staged import must be a single regular file of at most {limit // 1048576} MiB.")
        except BaseException:
            os.close(fd)
            raise
    except OSError as exc:
        raise BadRequest("The verified input file is unavailable for delivery. Retry the import.") from exc
    with os.fdopen(fd, "rb") as source:
        yield source, info.st_size


def read_import_object(request):
    with open_import_object(request) as (source, size):
        data = source.read(size + 1)
        if len(data) != size:
            raise BadRequest("The staged file changed size before delivery. Retry the import.")
        if hashlib.sha256(data).hexdigest() != request.sha256:
            raise BadRequest("The staged file no longer matches its approved SHA-256.")
        return data


def pack_chunks(source, size):
    while size:
        block = source.read(min(size, 65536))
        if not block:
            raise BadRequest("The staged pack was truncated. Retry the clone.")
        size -= len(block)
        yield block
    if source.read(1):
        raise BadRequest("The staged pack grew during delivery. Retry the clone.")


@contextmanager
def verified_pack(request):
    # Pin a single file descriptor for both passes. The offline receiver
    # independently checks the exact bytes delivered before invoking Git.
    with open_import_object(request) as (source, size):
        checksum = hashlib.sha256()
        for chunk in pack_chunks(source, size):
            checksum.update(chunk)
        if checksum.hexdigest() != request.sha256:
            raise BadRequest("The staged pack no longer matches its approved SHA-256.")
        source.seek(0)
        yield pack_chunks(source, size)


def pdf_request(path, page):
    if (not isinstance(path, str) or len(path) > 512 or type(page) is not int
            or not 1 <= page <= 1000000):
        raise BadRequest("Use a PDF path and a one-based page number from 1 to 1000000.")
    if path != PDF_HERITAGE and (
        not path.startswith("/work/") or not path.lower().endswith(".pdf")
        or any(part in ("", ".", "..") for part in path[6:].split("/"))
        or "\\" in path or not path.isprintable()
    ):
        raise BadRequest("Choose heritage/lmstudio-chat.pdf or an absolute PDF path under /work/.")
    return PdfPage(path, page)


def raster_path(path):
    if (not isinstance(path, str) or len(path) > 512 or not path.startswith("/work/")
            or not path.isprintable() or "\\" in path or any(p in ("", ".", "..") for p in path[6:].split("/"))):
        raise BadRequest("Choose an absolute image path under /work without traversal or links.")
    return path


def read_command(conn):
    deadline = time.monotonic() + 4
    raw = bytearray()
    while b"\n" not in raw:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BadRequest("Incomplete coding request.")
        conn.settimeout(remaining)
        chunk = conn.recv(8192)
        if not chunk:
            raise BadRequest("Incomplete coding request.")
        raw.extend(chunk)
        if len(raw) > REQUEST_LIMIT:
            raise BadRequest("Coding request exceeds the size limit.")
    try:
        header, _, remaining = raw.partition(b"\n")
        body = json.loads(header.decode("utf-8"))
        if type(body) is dict and set(body) == {"image_bytes"}:
            length = body["image_bytes"]
            if type(length) is not int or not 0 < length <= IMAGE_SOURCE_LIMIT or len(remaining) > length:
                raise BadRequest("An image source must contain 1 byte to 16 MiB.")
            while len(remaining) < length:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    raise BadRequest("Incomplete image upload.")
                conn.settimeout(wait)
                chunk = conn.recv(min(65536, length - len(remaining)))
                if not chunk:
                    raise BadRequest("Incomplete image upload.")
                remaining.extend(chunk)
            return RasterInput(None, bytes(remaining))
        if remaining:
            raise ValueError
        if type(body) is dict and set(body) == {"image_path"}:
            return RasterInput(raster_path(body["image_path"]))
        if type(body) is dict and set(body) == {"pdf_path", "page"}:
            return pdf_request(body["pdf_path"], body["page"])
        if type(body) is dict and set(body) == {"verify_extracts"}:
            return extract_request(body["verify_extracts"])
        if type(body) is dict and set(body) == {"import_filename", "sha256"}:
            return import_request(body["import_filename"], body["sha256"])
        if type(body) is dict and set(body) == {"clone_repo", "commit", "sha256"}:
            return clone_request(body["clone_repo"], body["commit"], body["sha256"])
        if type(body) is dict and set(body) == {"selection_repo", "commit", "sha256"}:
            return clone_request(body["selection_repo"], body["commit"], body["sha256"], selection=True)
        if type(body) is not dict or set(body) != {"command"}:
            raise ValueError
        command = body["command"]
        if not isinstance(command, str) or not command.strip() or "\x00" in command:
            raise ValueError
        encoded = command.encode("utf-8")
        if len(encoded) > COMMAND_LIMIT:
            raise ValueError
        return encoded
    except BadRequest:
        raise
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise BadRequest("Expected one UTF-8 shell command of at most 16 KiB.") from exc


def container_args(image, name, label, *, memory_mib=256):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise RuntimeError("Invalid operator image pin")
    return [
        DOCKER, "create", "--name", name, "--label", label, "--pull=never",
        "--rm", "--interactive", "--network=none", "--ipc=private",
        "--read-only", "--user=65532:65532", "--cap-drop=ALL",
        "--security-opt=no-new-privileges=true", "--pids-limit=64",
        "--cpus=0.5", f"--memory={memory_mib}m", f"--memory-swap={memory_mib}m",
        "--ulimit=nofile=256:256", "--ulimit=core=0:0", "--shm-size=8m",
        "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777",
        "--log-driver=none",
    ]


def create_args(image, request=None):
    args = container_args(image, NAME, LABEL, memory_mib=512 if isinstance(request, RepoClone) else 256)
    if isinstance(request, VerifyExtracts):
        return [*args, "--volume", f"{VOLUME}/files:/work:ro,z", "--workdir=/",
                f"--ulimit=fsize={EXTRACT_OUTPUT_LIMIT}:{EXTRACT_OUTPUT_LIMIT}", "--env=HOME=/tmp",
                "--entrypoint=/usr/local/bin/python3", image, "-I", "/opt/lantern/verify_extracts.py",
                *(field for source in request.sources for field in source)]
    if isinstance(request, RasterInput):
        if request.path:
            args.extend(["--volume", f"{VOLUME}/files:/work:ro,z"])
        return [*args, "--workdir=/", "--env=HOME=/tmp", "--entrypoint=/usr/bin/python3", image,
                "-I", "/opt/lantern/render_image.py", request.path or "-"]
    if isinstance(request, RepoClone):
        # One filesystem mount lets the helper publish a whole checkout atomically.
        # Its private staging sibling is absent from ordinary coding containers.
        selection = isinstance(request, RepoSelection)
        limit = SELECTION_FILE_LIMIT if selection else CHECKOUT_LIMIT
        return [*args, "--volume", f"{VOLUME}:/volume:rw,z", "--workdir=/",
                f"--ulimit=fsize={limit}:{limit}", "--env=HOME=/tmp",
                "--entrypoint=/usr/local/bin/python3", image, "-I",
                "/opt/lantern/receive_clone.py", *(["--selection"] if selection else []),
                request.repo, request.commit, request.sha256]
    if isinstance(request, FileImport):
        return [*args, "--volume", f"{VOLUME}/files:/work:rw,z", "--workdir=/",
                f"--ulimit=fsize={IMPORT_LIMIT}:{IMPORT_LIMIT}", "--env=HOME=/tmp",
                "--entrypoint=/usr/local/bin/python3", image, "-I",
                "/opt/lantern/receive_import.py", request.filename, request.sha256]
    if isinstance(request, PdfPage):
        if request.path == PDF_HERITAGE:
            mount, path = f"{HERITAGE_COPY}:/document.pdf:ro,z", "/document.pdf"
        else:
            mount, path = f"{VOLUME}/files:/work:ro,z", request.path
        return [*args, "--volume", mount, "--workdir=/", "--ulimit=fsize=12582912:12582912",
                "--env=HOME=/tmp", "--entrypoint=/usr/local/bin/python3", image,
                "-I", "/opt/lantern/render_pdf.py", path, str(request.page)]
    return [*args, "--volume", f"{VOLUME}/files:/work:rw,z",
        "--workdir=/", "--env=HOME=/work/.home",
        "--env=GIT_CONFIG_NOSYSTEM=1", "--entrypoint=/bin/sh", image, "-c",
        "cd /work/lantern 2>/dev/null || cd /work 2>/dev/null || :; exec /bin/sh -s",
    ]


def engine(args):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=ENGINE_TIMEOUT, check=True)


def cleanup(name=NAME, label=LABEL):
    # Match both the exclusive name and the operator label. Never remove an
    # unrelated container that happens to occupy our reserved name.
    found = engine([DOCKER, "ps", "-aq", "--no-trunc", "--filter", f"label={label}",
                    "--filter", f"name=^/{name}$"]).stdout.decode("ascii").split()
    for container in found:
        if not re.fullmatch(r"[0-9a-f]{64}", container):
            raise RuntimeError("Unexpected container identifier")
        try:
            engine([DOCKER, "rm", "-f", container])
        except subprocess.CalledProcessError:
            # --rm may have completed between the list and remove operations.
            if engine([DOCKER, "ps", "-aq", "--filter", f"id={container}"]).stdout.strip():
                raise


def stream_command(conn, proc, command, limit=OUTPUT_LIMIT, *, append_newline=True, seconds=HELPER_SECONDS):
    """Multiplex stdin, output and disconnects without buffering unbounded data."""
    deadline = time.monotonic() + seconds
    output = bytearray()
    if append_newline:
        command = command + b"\n"
    chunks = iter((command,)) if isinstance(command, bytes) else iter(command)
    pending = memoryview(next(chunks, b""))
    timed_out = truncated = False
    code = None
    conn.setblocking(False)
    with selectors.DefaultSelector() as poller:
        os.set_blocking(proc.stdin.fileno(), False)
        os.set_blocking(proc.stdout.fileno(), False)
        poller.register(proc.stdin, selectors.EVENT_WRITE, "input")
        poller.register(proc.stdout, selectors.EVENT_READ, "output")
        poller.register(conn, selectors.EVENT_READ, "client")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            for key, _ in poller.select(remaining):
                if key.data == "client":
                    # The protocol permits one request and keeps both
                    # directions open until its reply.
                    raise ConnectionAbortedError("Coding client disconnected or sent more data")
                if key.data == "input":
                    try:
                        written = os.write(key.fd, pending)
                        pending = pending[written:]
                        if not pending:
                            pending = memoryview(next(chunks, b""))
                    except BrokenPipeError:
                        pending = b""
                    if not pending:
                        poller.unregister(key.fd)
                        proc.stdin.close()
                else:
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        # CLI can close stdout a few instructions before exit.
                        try:
                            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
                        except subprocess.TimeoutExpired:
                            timed_out = True
                        return result(output, code, timed_out, truncated)
                    space = limit - len(output)
                    output.extend(chunk[:space])
                    if len(chunk) > space:
                        truncated = True
                        break
            if truncated:
                break
    return result(output, code, timed_out, truncated)


def result(output, code, timed_out, truncated):
    return {"exit_code": code, "output": output.decode("utf-8", errors="replace"),
            "timed_out": timed_out, "truncated": truncated}


def execute(conn, command, image):
    if not VOLUME.is_mount():
        raise RuntimeError("Coding storage is not mounted")
    if isinstance(command, RepoClone):
        with verified_pack(command) as chunks:
            return _execute(conn, command, image, chunks)
    data = read_import_object(command) if isinstance(command, FileImport) else None
    return _execute(conn, command, image, data)


def _execute(conn, command, image, import_data):
    pdf = command if isinstance(command, PdfPage) else None
    if pdf and pdf.path == PDF_HERITAGE and not Path(HERITAGE_COPY).is_file():
        raise RuntimeError("Private PDF has not been provisioned")
    args = create_args(image, command)
    try:
        # No caller controls a Docker flag, image, host command or host path.
        created = engine(args).stdout.decode("ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", created):
            raise RuntimeError("Docker did not return a container ID")
        with subprocess.Popen([DOCKER, "start", "--attach", "--interactive", created],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, bufsize=0) as proc:
            try:
                if isinstance(command, VerifyExtracts):
                    result = stream_command(conn, proc, b"", limit=1024)
                    if result["timed_out"] or result["truncated"] or result["exit_code"] != 0:
                        return {"error": "PDF text verification was interrupted."}
                    return {"checks": checked_extracts(json.loads(result["output"]), len(command.sources))}
                if import_data is not None:
                    seconds = CLONE_SECONDS if isinstance(command, RepoClone) else HELPER_SECONDS
                    result = stream_command(conn, proc, import_data, limit=1024,
                                            append_newline=False, seconds=seconds)
                    if result["timed_out"] or result["truncated"]:
                        return {"error": "Import delivery was interrupted. It is safe to retry."}
                    # The fixed helper signals the outcome by exit code. No source
                    # bytes, workspace text or process output become a receipt.
                    code = result["exit_code"]
                    if isinstance(command, RepoSelection):
                        if code in (0, 10):
                            return {"path": f"/work/selections/{command.repo}/{command.commit}/{command.sha256}",
                                    "status": "imported" if code == 0 else "already_present"}
                        if code in (11, 12):
                            return {"error": ("The selection destination is occupied and has been preserved."
                                              if code == 11 else "The selection failed path, size or hash validation."),
                                    "definitive": True}
                        return {"error": "Selection delivery was interrupted or ran out of space. Retry the same selection."}
                    if isinstance(command, RepoClone):
                        if code in (0, 10):
                            return {"path": f"/work/repos/{command.repo}/{command.commit}",
                                    "status": "cloned" if code == 0 else "already_present"}
                        if code in (11, 12):
                            return {"error": ("The destination is occupied and has been preserved." if code == 11
                                              else "The pack, commit or tree failed validation or exceeded "
                                                   "1,280 MiB of file content or 131,072 tree entries."),
                                    "definitive": True}
                        return {"error": "The offline checkout was interrupted or ran out of space. Retry the same grant."}
                    if code in (0, 10):
                        return {"path": "/work/imports/" + command.filename,
                                "status": "imported" if code == 0 else "already_present"}
                    return {"error": {
                        11: "A different file or an unsafe entry already occupies this import destination.",
                        12: f"The staged file did not match its approved SHA-256 or exceeded {IMPORT_LIMIT // 1048576} MiB.",
                        13: "The coding workspace could not accept the import. Check its space and imports directory.",
                    }.get(code, "Import delivery was interrupted. It is safe to retry.")}
                if isinstance(command, RasterInput):
                    result = stream_command(conn, proc, command.data, limit=PDF_REPLY_LIMIT, append_newline=False)
                    if result["timed_out"] or result["truncated"] or result["exit_code"] != 0:
                        return {"error": "Image decoding exceeded the sandbox limits or failed. Try a smaller image."}
                    return json.loads(result["output"])
                if pdf is None:
                    return stream_command(conn, proc, command, seconds=SHELL_SECONDS)
                result = stream_command(conn, proc, b"", limit=PDF_REPLY_LIMIT)
                if result["timed_out"]:
                    return {"error": "Rendering this PDF page exceeded the 30-second limit."}
                if result["truncated"] or result["exit_code"] != 0:
                    return {"error": "The PDF page could not be rendered within the sandbox limits."}
                return json.loads(result["output"])
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        # If Docker cannot confirm cleanup, fail the broker closed. systemd
        # will retry cleanup before accepting another request, even if the
        # original client never reconnects.
        try:
            cleanup()
        except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
            raise SystemExit("Container cleanup pending; restarting broker") from exc


def serve_connection(conn, image):
    command = None
    try:
        command = read_command(conn)
        reply = execute(conn, command, image)
    except BadRequest as exc:
        reply = {"error": str(exc)}
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, RecursionError) as exc:
        # Log only the error class, since stdout/stderr may contain user code.
        logging.warning("Coding request did not finish (%s)", type(exc).__name__)
        if isinstance(command, VerifyExtracts):
            reply = {"error": "PDF text verification is unavailable."}
        elif isinstance(command, PdfPage):
            reply = {"error": "The read-only PDF renderer is unavailable or interrupted."}
        elif isinstance(command, RasterInput):
            reply = {"error": "The isolated image renderer is unavailable or interrupted."}
        elif isinstance(command, (FileImport, RepoClone)):
            reply = {"error": "Import delivery is unavailable or interrupted. It is safe to retry."}
        else:
            reply = {"error": "Coding sandbox unavailable or interrupted. The command may have run. "
                              "Inspect the workspace before repeating changes."}
    conn.settimeout(2)
    try:
        conn.sendall(json.dumps(reply, ensure_ascii=True).encode("ascii") + b"\n")
    except OSError:
        pass


def main():
    import fcntl
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()
    cleanup()
    if args.cleanup:
        return
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise SystemExit("Expected one socket from systemd")
    image = IMAGE_FILE.read_text(encoding="ascii").strip()
    create_args(image)
    with open(ACTION_LOCK, "rb") as lock, socket.socket(fileno=3) as listener:
        while True:
            conn, _ = listener.accept()
            with conn:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    conn.settimeout(2)
                    try:
                        conn.sendall(b'{"error":"Coding sandbox is updating. The request did not run."}\n')
                    except OSError:
                        pass
                    continue
                try:
                    serve_connection(conn, image)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    main()
