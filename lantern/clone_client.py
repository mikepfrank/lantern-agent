"""Send a verified shallow pack or selection to the offline workspace."""

from .coding_broker import CLONE_SECONDS, clone_request
from .import_client import _deliver


def deliver_clone(socket_path, repo, commit, sha256):
    request = clone_request(repo, commit, sha256)
    return _deliver(socket_path, {"clone_repo": request.repo, "commit": request.commit, "sha256": request.sha256},
                    f"/work/repos/{repo}/{commit}", "cloned", seconds=CLONE_SECONDS + 30)


def deliver_selection(socket_path, repo, commit, sha256):
    request = clone_request(repo, commit, sha256, selection=True)
    return _deliver(socket_path, {"selection_repo": request.repo, "commit": request.commit, "sha256": request.sha256},
                    f"/work/selections/{repo}/{commit}/{sha256}", "imported", seconds=CLONE_SECONDS + 30)
