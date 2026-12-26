import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import update_gitops_digest as updater

OLD, NEW, OTHER = ("sha256:" + character * 64 for character in "abc")
OLD_REVISION, NEW_REVISION, OTHER_REVISION = "a" * 40, "1234567" + "d" * 33, "c" * 40


def manifest(digest=OLD, revision=OLD_REVISION, run="31"):
    return f"""\
# Keep this comment.
apiVersion: v1
kind: ConfigMap
metadata:
  name: lajur-image
  namespace: lajur-trial
data:
  digest: {digest}
  revision: "{revision}"
  run: "{run}"
"""


class SetImageTests(unittest.TestCase):
    def test_changes_only_the_three_data_values(self):
        self.assertEqual(updater.set_image(manifest(), NEW, NEW_REVISION, "32"),
                         manifest(NEW, NEW_REVISION, "32"))

    def test_metadata_outside_data_is_preserved(self):
        extra = "  namespace: lajur-trial\n  labels:\n    example: kept # and this\n"
        text = manifest().replace("  namespace: lajur-trial\n", extra)
        self.assertIn(extra, updater.set_image(text, NEW, NEW_REVISION, "32"))

    def test_same_run_and_image_is_unchanged(self):
        self.assertEqual(updater.set_image(manifest(), OLD, OLD_REVISION, "31"), manifest())

    def test_newer_run_of_the_same_image_records_the_run(self):
        self.assertEqual(updater.set_image(manifest(), OLD, OLD_REVISION, "32"), manifest(run="32"))

    def test_rejects_older_run_numerically(self):
        for recorded, run in [("31", "30"), ("100", "99")]:
            with self.subTest(run=run), self.assertRaisesRegex(ValueError, "Stale run"):
                updater.set_image(manifest(run=recorded), NEW, NEW_REVISION, run)
        self.assertIn('run: "100"', updater.set_image(manifest(run="99"), NEW, NEW_REVISION, "100"))

    def test_rejects_same_run_with_another_image(self):
        for digest, revision in [(NEW, OLD_REVISION), (OLD, NEW_REVISION)]:
            with self.subTest(digest=digest, revision=revision), self.assertRaisesRegex(ValueError, "Conflicting run"):
                updater.set_image(manifest(), digest, revision, "31")

    def test_rejects_invalid_input(self):
        for digest in ["", "latest", "sha256:" + "a" * 63, "sha256:" + "A" * 64, NEW + "\n", NEW + " x"]:
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, "Invalid image digest"):
                updater.set_image(manifest(), digest, NEW_REVISION, "32")
        for revision in ["main", "a" * 39, NEW_REVISION + "\n"]:
            with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, "Invalid image revision"):
                updater.set_image(manifest(), NEW, revision, "32")
        for run in ["", "0", "032", "-1", "32\n", "1" * 13]:
            with self.subTest(run=run), self.assertRaisesRegex(ValueError, "Invalid image run"):
                updater.set_image(manifest(), NEW, NEW_REVISION, run)

    def test_rejects_unexpected_manifest(self):
        valid = manifest()
        for name, text in {
            "empty": "",
            "other kind": valid.replace("ConfigMap", "Secret"),
            "other name": valid.replace("name: lajur-image", "name: other"),
            "missing key": valid.replace('  run: "31"\n', ""),
            "extra key": valid + "  extra: value\n",
            "second document": valid + "---\nkind: Pod\n",
            "duplicate data": valid.replace("metadata:", "data: {}\nmetadata:"),
            "invalid digest": valid.replace(OLD, "latest"),
            "unquoted run": valid.replace('"31"', "31"),
        }.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "not the expected"):
                updater.set_image(text, NEW, NEW_REVISION, "32")


class PublishTests(unittest.TestCase):
    """Exercise real pushes against a local bare repository."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(self.remote)], check=True)
        self.other = self.root / "other"
        subprocess.run(["git", "init", "--quiet", "-b", "main", str(self.other)], check=True)
        updater.git(self.other, "config", "core.autocrlf", "false")
        updater.git(self.other, "remote", "add", "origin", str(self.remote))
        self.push_other("README.md", "source\n", "refs/heads/main")
        updater.git(self.other, "switch", "--quiet", "--orphan", "trial")
        self.push_other(updater.MANIFEST, manifest())
        self.main = self.remote_git("rev-parse", "main")
        self.checkout = self.root / "checkout"
        subprocess.run(["git", "clone", "--quiet", "-c", "core.autocrlf=false", "--branch", "deploy/k3s-trial",
                        str(self.remote), str(self.checkout)], check=True, capture_output=True)

    def tearDown(self):
        self.assertEqual(self.remote_git("rev-parse", "main"), self.main)

    def push_other(self, path, text, branch=updater.BRANCH):
        (self.other / path).write_bytes(text.encode())
        updater.git(self.other, "add", "--all")
        updater.git(self.other, "-c", "user.name=Owner", "-c", "user.email=owner@example.invalid",
                    "commit", "--quiet", "-m", "other writer")
        updater.git(self.other, "push", "--quiet", "origin", f"HEAD:{branch}")

    def remote_git(self, *args):
        return updater.git(self.remote, *args)

    def recorded(self):
        return self.remote_git("show", f"{updater.BRANCH}:{updater.MANIFEST}") + "\n"

    def commits(self):
        return int(self.remote_git("rev-list", "--count", updater.BRANCH))

    def publish(self, digest=NEW, revision=NEW_REVISION, run="32"):
        return updater.publish(self.checkout, digest, revision, run)

    def before_push(self, action):
        """Let another writer act immediately before each push from the checkout."""
        real = updater.git

        def git(root, *args):
            if root == self.checkout and args[0] == "push":
                with patch.object(updater, "git", real):
                    action()
            return real(root, *args)
        return patch.object(updater, "git", git)

    def test_pushes_one_commit_naming_the_source(self):
        self.assertTrue(self.publish())
        self.assertEqual(self.commits(), 2)
        self.assertEqual(self.recorded(), manifest(NEW, NEW_REVISION, "32"))
        message = self.remote_git("log", "-1", "--format=%B", updater.BRANCH)
        self.assertTrue(message.startswith("Update Lajur trial to 1234567\n"))
        self.assertIn(NEW_REVISION, message)
        self.assertIn("CI run: 32", message)

    def test_rerun_of_the_recorded_image_creates_no_commit(self):
        self.assertTrue(self.publish())
        self.assertFalse(self.publish())
        self.assertEqual(self.commits(), 2)

    def test_lost_race_to_an_older_run_is_retried_on_top(self):
        writes = iter([manifest(OTHER, OTHER_REVISION, "32")])

        def write_once():
            for text in writes:
                self.push_other(updater.MANIFEST, text)

        with self.before_push(write_once):
            self.assertTrue(self.publish(run="33"))
        self.assertEqual(self.commits(), 3)
        self.assertEqual(self.recorded(), manifest(NEW, NEW_REVISION, "33"))

    def test_lost_race_to_a_newer_or_conflicting_run_is_rejected(self):
        for run, error in [("33", "Stale run"), ("32", "Conflicting run")]:
            with self.subTest(run=run):
                self.setUp()
                newer = manifest(OTHER, OTHER_REVISION, run)
                with self.before_push(lambda: self.push_other(updater.MANIFEST, newer)), \
                        self.assertRaisesRegex(ValueError, error):
                    self.publish()
                self.assertEqual(self.recorded(), newer)

    def test_gives_up_when_every_push_loses_the_race(self):
        writes = []

        def write_always():
            writes.append(True)
            self.push_other("note.txt", f"change {len(writes)}\n")

        with self.before_push(write_always), self.assertRaisesRegex(ValueError, "gave up"):
            self.publish()
        self.assertEqual(len(writes), updater.ATTEMPTS)
        self.assertEqual(self.recorded(), manifest())

    def test_push_failure_without_a_race_is_not_retried(self):
        updater.git(self.checkout, "remote", "set-url", "--push", "origin", str(self.root / "missing.git"))
        pushes = []
        with self.before_push(lambda: pushes.append(True)), self.assertRaises(subprocess.CalledProcessError):
            self.publish()
        self.assertEqual(len(pushes), 1)

    def test_missing_branch_is_not_recreated(self):
        self.remote_git("update-ref", "-d", updater.BRANCH)
        with self.assertRaises(subprocess.CalledProcessError):
            self.publish()
        self.assertEqual(self.remote_git("for-each-ref", "--format=%(refname)"), "refs/heads/main")

    def test_rewritten_branch_is_followed_not_overwritten(self):
        updater.git(self.other, "switch", "--quiet", "--orphan", "rewritten")
        self.remote_git("update-ref", "-d", updater.BRANCH)
        self.push_other(updater.MANIFEST, manifest(OTHER, OTHER_REVISION, "30"))
        tip = self.remote_git("rev-parse", updater.BRANCH)
        self.assertTrue(self.publish())
        self.assertEqual(self.remote_git("rev-parse", f"{updater.BRANCH}~1"), tip)

    def test_command_fails_with_a_clear_error(self):
        result = subprocess.run([sys.executable, updater.__file__, str(self.checkout)], text=True,
                                env=dict(os.environ, IMAGE_DIGEST=NEW, GITHUB_SHA=NEW_REVISION,
                                         GITHUB_RUN_NUMBER="30"), capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::Stale run rejected: 30 is older than recorded run 31", result.stderr)


if __name__ == "__main__":
    unittest.main()
