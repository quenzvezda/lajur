import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import update_gitops_digest as updater

OLD, NEW, OTHER = ("sha256:" + character * 64 for character in "abc")
REVISION = "1234567" + "d" * 33
MANIFEST = f"""\
# Keep this heading.
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - deployment.yaml

# Versi aplikasi hanya ditentukan di sini.
# Digest sekarang sama dengan yang berjalan di production (commit f4b8977).
images:
  - name: ghcr.io/example/sidecar
    digest: {OTHER}
  - name: ghcr.io/quenzvezda/lajur-api
    digest: {OLD} # keep this too
"""


class SetDigestTests(unittest.TestCase):
    def test_changes_only_the_target_digest_and_stale_commit_comment(self):
        expected = MANIFEST.replace(OLD, NEW).replace(
            "# Digest sekarang sama dengan yang berjalan di production (commit f4b8977).",
            "# Digest sekarang: image dari CI Lajur (commit 1234567).")
        self.assertEqual(updater.set_digest(MANIFEST, NEW, REVISION), expected)

    def test_next_update_refreshes_its_own_comment(self):
        first = updater.set_digest(MANIFEST, NEW, REVISION)
        second = updater.set_digest(first, OLD, "7654321" + "e" * 33)
        self.assertIn("# Digest sekarang: image dari CI Lajur (commit 7654321).\n", second)
        self.assertNotIn("1234567", second)

    def test_other_comments_are_untouched(self):
        manifest = MANIFEST.replace("# Digest sekarang sama", "# Dulu sama")
        self.assertEqual(updater.set_digest(manifest, NEW, REVISION), manifest.replace(OLD, NEW))

    def test_same_digest_leaves_text_unchanged(self):
        self.assertEqual(updater.set_digest(MANIFEST, OLD, REVISION), MANIFEST)

    def test_preserves_crlf_line_endings(self):
        crlf = MANIFEST.replace("\n", "\r\n")
        self.assertEqual(updater.set_digest(crlf, NEW, REVISION),
                         updater.set_digest(MANIFEST, NEW, REVISION).replace("\n", "\r\n"))

    def test_accepts_digest_before_name_and_unindented_list(self):
        manifest = f"images:\n- digest: {OLD}\n  name: {updater.IMAGE}\nnamespace: example\n"
        self.assertEqual(updater.set_digest(manifest, NEW, REVISION), manifest.replace(OLD, NEW))

    def test_rejects_invalid_digest_or_revision(self):
        for digest in ["", "latest", "sha256:" + "a" * 63, "sha256:" + "A" * 64, NEW + "\n", NEW + " x"]:
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, "Invalid image digest"):
                updater.set_digest(MANIFEST, digest, REVISION)
        with self.assertRaisesRegex(ValueError, "Invalid source revision"):
            updater.set_digest(MANIFEST, NEW, "main")

    def test_requires_exactly_one_image_entry(self):
        entry = f"  - name: {updater.IMAGE}\n    digest: {OLD}\n"
        for manifest, count in [
            (MANIFEST.replace(updater.IMAGE, updater.IMAGE + "-worker"), 0),
            (MANIFEST.replace("  - name: " + updater.IMAGE, "  # - name: " + updater.IMAGE), 0),
            (MANIFEST.replace("images:", "other:"), 0),
            (MANIFEST + entry, 2),
        ]:
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, f"found {count}"):
                updater.set_digest(manifest, NEW, REVISION)

    def test_requires_an_existing_digest(self):
        with self.assertRaisesRegex(ValueError, "no valid digest"):
            updater.set_digest(MANIFEST.replace(f"digest: {OLD}", "newTag: latest"), NEW, REVISION)


class PublishTests(unittest.TestCase):
    """Exercise real pushes against a local bare repository."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(self.remote)], check=True)
        self.other = self.clone("other")
        manifest = self.other / updater.MANIFEST
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(MANIFEST.encode())
        self.push_other("initial")
        self.checkout = self.clone("checkout")

    def clone(self, name):
        folder = self.root / name
        subprocess.run(["git", "clone", "--quiet", "-c", "core.autocrlf=false", str(self.remote), str(folder)],
                       check=True, capture_output=True)
        return folder

    def push_other(self, message):
        updater.git(self.other, "add", "--all")
        updater.git(self.other, "-c", "user.name=Owner", "-c", "user.email=owner@example.invalid",
                    "commit", "--quiet", "-m", message)
        updater.git(self.other, "push", "--quiet", "origin", "HEAD:refs/heads/main")

    def remote_git(self, *args):
        return updater.git(self.remote, *args)

    def racing_git(self, before_push):
        """Let another writer act immediately before each push from the checkout."""
        real = updater.git

        def git(root, *args):
            if root == self.checkout and args[0] == "push":
                with patch.object(updater, "git", real):
                    before_push()
            return real(root, *args)
        return patch.object(updater, "git", git)

    def test_pushes_one_commit_naming_the_source(self):
        self.assertTrue(updater.publish(self.checkout, NEW, REVISION))
        self.assertEqual(self.remote_git("rev-list", "--count", "main"), "2")
        self.assertEqual(self.remote_git("diff", "--name-only", "main~1", "main"), updater.MANIFEST)
        self.assertIn(f"digest: {NEW}", self.remote_git("show", f"main:{updater.MANIFEST}"))
        message = self.remote_git("log", "-1", "--format=%B", "main")
        self.assertTrue(message.startswith("Update Lajur trial to 1234567\n"))
        self.assertIn(REVISION, message)

    def test_same_digest_creates_no_commit(self):
        self.assertFalse(updater.publish(self.checkout, OLD, REVISION))
        self.assertEqual(self.remote_git("rev-list", "--count", "main"), "1")

    def test_rejected_push_reapplies_on_top_of_the_other_commit(self):
        writes = iter([True])

        def write_once():
            if next(writes, False):
                (self.other / "README.md").write_text("owner change\n")
                self.push_other("owner change")

        with self.racing_git(write_once):
            self.assertTrue(updater.publish(self.checkout, NEW, REVISION))
        self.assertEqual(self.remote_git("rev-list", "--count", "main"), "3")
        self.assertEqual(self.remote_git("show", "main:README.md"), "owner change")
        self.assertIn(f"digest: {NEW}", self.remote_git("show", f"main:{updater.MANIFEST}"))

    def test_gives_up_when_every_push_loses_the_race(self):
        writes = []

        def write_always():
            writes.append(True)
            (self.other / "README.md").write_text(f"change {len(writes)}\n")
            self.push_other("owner change")

        with self.racing_git(write_always), self.assertRaisesRegex(ValueError, "gave up"):
            updater.publish(self.checkout, NEW, REVISION)
        self.assertEqual(len(writes), updater.ATTEMPTS)
        self.assertIn(f"digest: {OLD}", self.remote_git("show", f"main:{updater.MANIFEST}"))

    def test_push_failure_without_a_race_is_not_retried(self):
        updater.git(self.checkout, "remote", "set-url", "--push", "origin", str(self.root / "missing.git"))
        pushes = []
        with self.racing_git(lambda: pushes.append(True)), self.assertRaises(subprocess.CalledProcessError):
            updater.publish(self.checkout, NEW, REVISION)
        self.assertEqual(len(pushes), 1)

    def test_command_fails_with_a_clear_error(self):
        result = subprocess.run([sys.executable, updater.__file__, str(self.checkout)], text=True,
                                env=dict(os.environ, IMAGE_DIGEST="latest", GITHUB_SHA=REVISION),
                                capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::Invalid image digest", result.stderr)


if __name__ == "__main__":
    unittest.main()
