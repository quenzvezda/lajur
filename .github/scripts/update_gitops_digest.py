"""Commit a published backend digest to the k3s trial in the GitOps repository."""
import os
from pathlib import Path
import re
import subprocess
import sys


IMAGE = "ghcr.io/quenzvezda/lajur-api"
MANIFEST = "apps/lajur-trial/kustomization.yaml"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
# The one manifest comment that names the running commit and goes stale on update.
REVISION_COMMENT = re.compile(r"(?m)^([ \t]*# Digest sekarang)\b.*\(commit [0-9a-f]{7,40}\)\.?(?=\r?$)")
AUTHOR = ("-c", "user.name=github-actions[bot]",
          "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com")
ATTEMPTS = 5


def image_entries(lines):
    """Yield each item of the top-level `images:` list as {field: (line number, value)}."""
    entry = None
    inside = False
    for number, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "-")):
            inside = re.match(r"images:\s*(#.*)?$", line) is not None
            continue
        if not inside:
            continue
        if line.lstrip().startswith("- "):
            if entry is not None:
                yield entry
            entry = {}
        field = re.match(r"\s*(?:-\s+)?(\w+):\s+(\S+)", line)
        if field and entry is not None:
            entry[field[1]] = (number, field[2])
    if entry is not None:
        yield entry


def set_digest(text, digest, revision):
    """Return the manifest with only this image's digest (and its commit comment) changed."""
    if not DIGEST.fullmatch(digest):
        raise ValueError("Invalid image digest; expected sha256:<64 lowercase hex>")
    if not REVISION.fullmatch(revision):
        raise ValueError("Invalid source revision; expected a 40-character commit SHA")
    lines = text.splitlines(keepends=True)
    matches = [entry for entry in image_entries(lines) if entry.get("name", (0, ""))[1] == IMAGE]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one images entry for {IMAGE}, found {len(matches)}")
    number, current = matches[0].get("digest", (0, ""))
    if not DIGEST.fullmatch(current):
        raise ValueError(f"The images entry for {IMAGE} has no valid digest to replace")
    if current == digest:
        return text
    lines[number] = lines[number].replace(current, digest, 1)
    return REVISION_COMMENT.sub(rf"\1: image dari CI Lajur (commit {revision[:7]}).", "".join(lines))


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def publish(root, digest, revision):
    """Commit and push the digest; return False when the branch already has it."""
    manifest = Path(root) / MANIFEST
    for _ in range(ATTEMPTS):
        # Bytes keep the file's line endings intact.
        text = manifest.read_bytes().decode("utf-8")
        updated = set_digest(text, digest, revision)
        if updated == text:
            return False
        manifest.write_bytes(updated.encode("utf-8"))
        base = git(root, "rev-parse", "HEAD")
        git(root, *AUTHOR, "commit", "--quiet", "--only",
            "-m", f"Update Lajur trial to {revision[:7]}",
            "-m", f"Source: https://github.com/quenzvezda/lajur/commit/{revision}",
            "--", MANIFEST)
        try:
            git(root, "push", "--quiet", "origin", "HEAD:refs/heads/main")
            return True
        except subprocess.CalledProcessError:
            git(root, "fetch", "--quiet", "origin", "main")
            if git(root, "rev-parse", "FETCH_HEAD") == base:
                raise  # Nobody else pushed: access or server failure, not a race.
            # Reapply to the new tip instead of rebasing, so the edit cannot conflict.
            git(root, "reset", "--quiet", "--hard", "FETCH_HEAD")
    raise ValueError(f"The GitOps branch kept moving; gave up after {ATTEMPTS} attempts")


def main():
    if len(sys.argv) != 2:
        raise ValueError("Usage: update_gitops_digest.py <GitOps checkout>")
    digest, revision = os.environ["IMAGE_DIGEST"], os.environ["GITHUB_SHA"]
    try:
        changed = publish(sys.argv[1], digest, revision)
    except ValueError as error:
        sys.exit(f"::error::{error}")
    except subprocess.CalledProcessError as error:
        print(error.stderr, file=sys.stderr)
        sys.exit("::error::A git command failed in the GitOps checkout")
    print(f"Lajur trial now uses {digest}." if changed else "Lajur trial already uses this digest; no commit.")


if __name__ == "__main__":
    main()
