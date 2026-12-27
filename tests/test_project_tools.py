"""Managed directory tools preserve the current Task and file effect boundary."""
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from loommode.codex.errors import ToolRequestRejected
from loommode.tools.development import DevelopmentScope, exclusive_file, pinned
from loommode.tools.filesystem import BoundedFileSystem
from loommode.tools.git import GitRuntime
from tests.support import make_repo


def scope():
    return DevelopmentScope.parse({"readable_trees": ["src", "tests"],
                                   "writable_trees": ["src", "tests"],
                                   "excluded_paths": ["src/local", "tests/private.txt"]})


class ProjectScopeTests(unittest.TestCase):
    def test_task_narrows_to_directory_and_future_exact_file(self):
        exact, selected = scope().narrow(["src/additions/", "tests/test_future.py"], ())
        self.assertEqual(exact, ("tests/test_future.py",))
        self.assertTrue(selected.writable("src/additions/module.py"))
        self.assertFalse(selected.writable("src/current.py"))
        self.assertTrue(selected.readable("src/current.py"))

    def test_exclusions_and_ambiguous_paths_are_denied(self):
        for path in ("src/local/new.py", "tests/private.txt", "src/../outside.py", "src/out.txt.",
                     "src/.env.local", "src/NUL.txt", "src/file.txt:stream", "source/new.py",
                     "C:/outside.py", "src//module.py", "src/.git/config", "src/module.key"):
            with self.subTest(path=path), self.assertRaises(ToolRequestRejected):
                scope().narrow([path], ())

    def test_sibling_unicode_names_do_not_expand_grant(self):
        paths = DevelopmentScope.parse({"readable_trees": ["stra鑴絜"],
                                        "writable_trees": ["stra鑴絜"], "excluded_paths": []})
        self.assertFalse(paths.writable("strasse/module.py"))


@unittest.skipUnless(os.name == "nt", "managed project directory tools use Windows handles")
class ProjectFilesystemTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "src").mkdir()
        (self.root / "src/current.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.files = BoundedFileSystem(self.root, readable=(), writable=(), development=scope(),
                                       recovery_directory=self.root / "recovery")

    def test_create_publish_read_and_existing_anchor(self):
        result = self.files.create_text("src/nested/module.py", "VALUE = 25\n")
        self.assertEqual(self.files.read_text(result["path"])["text"], "VALUE = 25\n")
        with self.assertRaises(ToolRequestRejected):
            self.files.create_text(result["path"], "overwrite")
        changed = self.files.replace_text(result["path"], "25", "30")
        self.assertNotEqual(result["after_sha256"], changed.after_sha256)
        self.assertEqual(self.files.list_allowed()["files"], ["src/current.py", "src/nested/module.py"])

    def test_protected_parent_cannot_be_renamed_with_handle_open(self):
        parent = self.root / "src"
        moved = self.root / "moved"
        with pinned(parent, directory=True):
            with self.assertRaises(OSError) as failure:
                parent.rename(moved)
            self.assertIn(failure.exception.winerror, {5, 32})
        self.assertTrue(parent.is_dir())
        self.assertFalse(moved.exists())

    def test_edit_handle_excludes_simultaneous_save(self):
        path = self.root / "src/current.py"
        before = path.read_bytes()
        with exclusive_file(path) as original:
            self.assertEqual(original.read(), before)
            with self.assertRaises(OSError):
                path.write_bytes(b"not owned by the edit")
        self.assertEqual(path.read_bytes(), before)

    def test_links_and_protected_paths_have_no_managed_effect(self):
        marker = self.root / "outside.txt"
        marker.write_text("preserved", encoding="utf-8")
        try:
            os.link(marker, self.root / "src/linked.txt")
        except PermissionError as exc:
            self.skipTest("this test process cannot create a hard link: " + str(exc))
        with self.assertRaises(ToolRequestRejected):
            self.files.read_text("src/linked.txt")
        with self.assertRaises(ToolRequestRejected):
            self.files.replace_text("src/linked.txt", "preserved", "changed")
        with self.assertRaises(ToolRequestRejected):
            self.files.create_text("src/local/blocked.txt", "blocked")
        self.assertEqual(marker.read_text(encoding="utf-8"), "preserved")
        self.assertFalse((self.root / "src/local").exists())


@unittest.skipUnless(shutil.which("git"), "managed checkpoint requires Git")
class ProjectGitTests(unittest.TestCase):
    def test_changed_staged_bytes_cannot_advance_the_branch(self):
        with TemporaryDirectory() as directory:
            root = make_repo(Path(directory) / "repo")
            name = "calc.py"
            message = "[PX-A1-T1] Accepted task checkpoint"
            git = GitRuntime(root, stageable=(name,), commit_messages=(message,), managed=True)
            initial = git.inventory(exact_untracked=True)
            tested = b"VALUE = 17\n"
            git.prepare_project_commit(initial, {name: tested})
            concurrent = b"VALUE = 21\n"
            (root / name).write_bytes(concurrent)
            git.stage([name])
            with self.assertRaises(ToolRequestRejected):
                git.commit(message)
            self.assertEqual(git.inventory(exact_untracked=True)["head"], initial["head"])
            self.assertEqual((root / name).read_bytes(), concurrent)
