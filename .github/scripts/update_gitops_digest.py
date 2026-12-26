"""Record a published backend digest on the branch that Flux deploys to production."""
import os
from pathlib import Path
import re
import subprocess
import sys


BRANCH = "refs/heads/deploy/production"
MANIFEST = "image.yaml"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
RUN = re.compile(r"[1-9][0-9]{0,11}")
# The whole data block, which must end the file: an extra or missing key is an error.
DATA = re.compile(rf'(?m)^data:\n  digest: ({DIGEST.pattern})\n'
                  rf'  revision: "({REVISION.pattern})"\n  run: "({RUN.pattern})"\n\Z')
AUTHOR = ("-c", "user.name=github-actions[bot]",
          "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com")
ATTEMPTS = 5


def set_image(text, digest, revision, run):
    """Return the manifest naming this image, rejecting stale and conflicting CI runs."""
    for name, pattern, value in (("digest", DIGEST, digest), ("revision", REVISION, revision), ("run", RUN, run)):
        if not pattern.fullmatch(value):
            raise ValueError(f"Invalid image {name}")
    data = DATA.search(text)
    if (not data or len(re.findall(r"(?m)^data:", text)) != 1
            or not re.search(r"(?m)^kind: ConfigMap$", text)
            or not re.search(r"(?m)^  name: lajur-image$", text)):
        raise ValueError(f"{MANIFEST} is not the expected lajur-image ConfigMap with digest, revision and run")
    recorded_digest, recorded_revision, recorded_run = data.groups()
    if int(run) < int(recorded_run):
        raise ValueError(f"Stale run rejected: {run} is older than recorded run {recorded_run}")
    if run == recorded_run and (digest, revision) != (recorded_digest, recorded_revision):
        raise ValueError(f"Conflicting run rejected: run {run} is already recorded with another image")
    return text[:data.start()] + f'data:\n  digest: {digest}\n  revision: "{revision}"\n  run: "{run}"\n'


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def publish(root, digest, revision, run):
    """Commit and push the image; return False when the branch already records it."""
    manifest = Path(root) / MANIFEST
    rejected = None
    for _ in range(ATTEMPTS):
        # Start every attempt from the branch tip, so the run-order rules see the latest
        # record. A missing branch fails here and is never recreated.
        git(root, "fetch", "--quiet", "origin", BRANCH)
        tip = git(root, "rev-parse", "FETCH_HEAD")
        if rejected and rejected[0] == tip:
            raise rejected[1]  # Nobody else pushed: access or server failure, not a race.
        git(root, "reset", "--quiet", "--hard", tip)
        # Bytes keep the file's line endings intact.
        text = manifest.read_bytes().decode("utf-8")
        updated = set_image(text, digest, revision, run)
        if updated == text:
            return False
        manifest.write_bytes(updated.encode("utf-8"))
        git(root, *AUTHOR, "commit", "--quiet", "--only",
            "-m", f"Deploy Lajur {revision[:7]} to production",
            "-m", f"Source: https://github.com/quenzvezda/lajur/commit/{revision}\nCI run: {run}",
            "--", MANIFEST)
        try:
            git(root, "push", "--quiet", "origin", f"HEAD:{BRANCH}")
            return True
        except subprocess.CalledProcessError as error:
            rejected = tip, error
    raise ValueError(f"The production branch kept moving; gave up after {ATTEMPTS} attempts")


def main():
    if len(sys.argv) != 2:
        raise ValueError("Usage: update_gitops_digest.py <production branch checkout>")
    digest, revision, run = (os.environ[name] for name in ("IMAGE_DIGEST", "GITHUB_SHA", "GITHUB_RUN_NUMBER"))
    try:
        changed = publish(sys.argv[1], digest, revision, run)
    except ValueError as error:
        sys.exit(f"::error::{error}")
    except subprocess.CalledProcessError as error:
        print(error.stderr, file=sys.stderr)
        sys.exit("::error::A git command failed in the production branch checkout")
    print(f"Recorded {digest} from run {run}." if changed else "The production branch already records this image; no commit.")


if __name__ == "__main__":
    main()
