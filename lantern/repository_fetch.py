"""Bounded anonymous GitHub tree lookup and verified selected-blob transfer."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

from .clone_fetch import (
    CloneFetchError, DEADLINE_SECONDS, LOOKUP_DEADLINE_SECONDS, _identity, _repository,
    _response, _SHA, normalize_repository,
)


MAX_TREE_BYTES = 8 * 1024 * 1024
MAX_TREE_ENTRIES = 25000
MAX_FILES = 64
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_HEADER_BYTES = 256 * 1024
_MODES = {"040000": "tree", "100644": "blob", "100755": "blob", "120000": "blob", "160000": "commit"}


def check_path(path):
    """Preserve literal Git spelling, rejecting paths unsafe for the offline receiver."""
    if (not isinstance(path, str) or not 1 <= len(path) <= 384 or not path.isprintable()
            or "\\" in path or len(path.encode()) > 384 or path.count("/") >= 24
            or any(part.casefold() in ("", ".", "..", ".git") or len(part.encode()) > 255
                   for part in path.split("/"))):
        raise CloneFetchError("Use printable repository-relative paths up to 384 UTF-8 bytes, 24 levels "
                              "and 255 bytes per name. Avoid backslashes, empty components, .git and traversal.")
    return path


def _sha(value):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise CloneFetchError("A full Git object ID is required.")
    return value


def _check_repository(repo, repository_id):
    if _repository(repo)["id"] != repository_id:
        raise CloneFetchError("The public repository identity changed. Request a new grant.")


def _tree(repo, repository_id, tree_sha, recursive):
    _check_repository(repo, repository_id)
    # Looking up a commit returns its root tree's SHA, which differs from the commit.
    path = f"/repositories/{repository_id}/git/trees/{tree_sha}" + ("?recursive=1" if recursive else "")
    with _response("api.github.com", "GET", path, headers={"Accept": "application/vnd.github+json"}) as response:
        raw = response.read(MAX_TREE_BYTES + 1)
    if len(raw) > MAX_TREE_BYTES:
        raise CloneFetchError("The GitHub tree exceeds 8 MiB of metadata. Browse a narrower directory.")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
        raise CloneFetchError("GitHub returned invalid repository tree metadata.")
    _sha(data.get("sha"))
    if data.get("truncated") is not False or len(data["tree"]) > MAX_TREE_ENTRIES:
        raise CloneFetchError("GitHub truncated the tree or it exceeded 25,000 entries. Browse a narrower directory.")
    entries = []
    seen = {}
    for row in data["tree"]:
        if not isinstance(row, dict):
            raise CloneFetchError("GitHub returned an invalid tree entry.")
        name = check_path(row.get("path"))
        mode, kind = row.get("mode"), row.get("type")
        if (name in seen or (not recursive and "/" in name) or not isinstance(mode, str)
                or mode not in _MODES or _MODES[mode] != kind):
            raise CloneFetchError("GitHub returned duplicate paths, invalid nesting or unsupported Git modes.")
        seen[name] = kind
        entry = {"path": name, "type": kind, "mode": mode, "sha": _sha(row.get("sha"))}
        if kind == "blob":
            size = row.get("size")
            if type(size) is not int or not 0 <= size < 2**63:
                raise CloneFetchError("GitHub did not return a valid Git blob size.")
            entry["size"] = size
        entries.append(entry)
    if any("/" in name and seen.get(name.rpartition("/")[0]) != "tree" for name in seen):
        raise CloneFetchError("GitHub returned a nested path without a directory parent.")
    return entries


def _selection(files):
    """Only the grant resolver can select regular files from a pinned tree."""
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise CloneFetchError("Select between one and 64 regular files.")
    checked = []
    seen = set()
    total = 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "size_bytes", "sha"}:
            raise CloneFetchError("Invalid Git blob selection.")
        name = check_path(item["path"])
        size = item["size_bytes"]
        if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
            raise CloneFetchError("Each selected file must fit in 16 MiB.")
        total += size
        if total > MAX_TOTAL_BYTES:
            raise CloneFetchError("The selected files exceed 64 MiB. Select fewer files.")
        if ((checked and name <= checked[-1]["path"]) or
                any(name[:i] in seen for i, c in enumerate(name) if c == "/")):
            raise CloneFetchError("Select unique, non-overlapping regular paths in sorted order.")
        seen.add(name)
        checked.append({"path": name, "size_bytes": size, "sha": _sha(item["sha"])})
    return checked


def _download(repo, repository_id, commit, files, output):
    _check_repository(repo, repository_id)
    header = json.dumps({"repository": repo, "commit": commit, "files": files},
                        ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(header) > MAX_HEADER_BYTES:
        raise CloneFetchError("The selection manifest exceeds 256 KiB.")
    output.write(header)
    digest = hashlib.sha256(header)
    total = len(header)
    verified = []
    for item in files:
        path = "/".join(quote(part, safe="") for part in item["path"].split("/"))
        remaining = item["size_bytes"]
        # Git's blob identity includes the binary header. Record SHA-256 on the file itself, too.
        blob = hashlib.sha1(f"blob {remaining}\0".encode("ascii"))
        checksum = hashlib.sha256()
        with _response("raw.githubusercontent.com", "GET", f"/{repo}/{commit}/{path}",
                       headers={"Accept": "*/*"}) as response:
            while chunk := response.read(min(65536, remaining + 1)):
                if len(chunk) > remaining:
                    raise CloneFetchError("Downloaded file exceeds its Git size. Git LFS downloads are unsupported.")
                remaining -= len(chunk)
                total += len(chunk)
                blob.update(chunk)
                checksum.update(chunk)
                digest.update(chunk)
                output.write(chunk)
        if remaining or blob.hexdigest() != item["sha"]:
            raise CloneFetchError("A downloaded file did not match its pinned Git blob size or ID.")
        verified.append({**item, "sha256": checksum.hexdigest()})
    _check_repository(repo, repository_id)
    return {"size_bytes": total, "sha256": digest.hexdigest(), "files": verified}


def _child():
    try:
        args = json.load(sys.stdin)
        if args["op"] == "tree":
            result = {"entries": _tree(args["repo"], args["repository_id"], args["tree_sha"], args["recursive"])}
        else:
            result = _download(args["repo"], args["repository_id"], args["commit"], args["files"], sys.stdout.buffer)
            sys.stdout.buffer.flush()
    except CloneFetchError as exc:
        result = {"error": str(exc)}
    except TimeoutError:
        result = {"error": "GitHub timed out. Retry the same listing or selection. No files were delivered."}
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        result = {"error": "GitHub could not complete the request. Retry the same listing or selection."}
    sys.stderr.buffer.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())


def _run(args, output):
    # Only public identifiers and the selected manifest enter the subprocess.
    # Pass the staging descriptor directly so the child never learns its path.
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    runner = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from lantern.repository_fetch import _child; _child()")
    seconds = LOOKUP_DEADLINE_SECONDS if args["op"] == "tree" else DEADLINE_SECONDS
    try:
        child = subprocess.run([sys.executable, "-I", "-c", runner, str(Path(__file__).resolve().parent.parent)],
                               input=json.dumps(args).encode("ascii"), stdout=output, stderr=subprocess.PIPE,
                               env=env, timeout=seconds, check=True)
        result = json.loads(child.stderr)
    except subprocess.TimeoutExpired:
        raise CloneFetchError(f"GitHub exceeded the {seconds}-second deadline. Try a smaller selection.") from None
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise CloneFetchError("The public GitHub request could not be completed.") from None
    if not isinstance(result, dict):
        raise CloneFetchError("Invalid GitHub lookup result.")
    if "error" in result:
        raise CloneFetchError(result["error"])
    return result


def list_tree(repo, repository_id, tree_sha, *, recursive=False):
    """List direct entries, or a complete bounded subtree, for a grant-resolved commit or tree."""
    if type(recursive) is not bool:
        raise CloneFetchError("Use a boolean for recursive tree lookup.")
    return _run({"op": "tree", "repo": normalize_repository(repo), "repository_id": _identity(repository_id),
                 "tree_sha": _sha(tree_sha), "recursive": recursive}, subprocess.DEVNULL)["entries"]


def fetch_selection(repo, repository_id, commit, files, destination):
    """Stage only the regular blobs selected by the host from the approved snapshot."""
    with open(destination, "wb") as output:
        try:
            return _run({"op": "fetch", "repo": normalize_repository(repo), "repository_id": _identity(repository_id),
                         "commit": _sha(commit), "files": _selection(files)}, output)
        except BaseException:
            output.truncate(0)
            raise
