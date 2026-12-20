"""Tests for DirectoryWalker.

Tests marked ``@unittest.expectedFailure`` describe behaviour the code is
meant to have but currently doesn't. Remove the decorator once the bug is
fixed: an "unexpected success" tells you the fix works.

Adjust the import below if DirectoryWalker lives elsewhere in your package.
"""
import os
import tempfile
import unittest
from pathlib import Path

from smdb_web_server import DirectoryWalker


class DirectoryWalkerTestCase(unittest.TestCase):
    """Builds   <tmp>/root   (the walker's root)  and  <tmp>/outside."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # realpath: /tmp is a symlink on macOS, which would confuse path checks
        self.base = Path(os.path.realpath(tmp.name))
        self.root = self.base / "root"
        self.outside = self.base / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.walker = DirectoryWalker(str(self.root))

    def touch(self, *parts: str, base: Path = None) -> Path:
        file = (base or self.root).joinpath(*parts)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("content")
        return file


class TestInit(DirectoryWalkerTestCase):
    def test_absolute_root_is_kept(self):
        self.assertEqual(DirectoryWalker(str(self.root)).root_path, str(self.root))

    def test_relative_root_is_made_absolute(self):
        relative = os.path.relpath(self.root)
        walker = DirectoryWalker(relative)
        self.assertTrue(os.path.isabs(walker.root_path))
        self.assertEqual(walker.root_path, str(self.root))

    def test_root_is_normalised(self):
        messy = str(self.root / "sub" / "..")
        self.assertEqual(DirectoryWalker(messy).root_path, str(self.root))


class TestWalk(DirectoryWalkerTestCase):
    def test_empty_directory(self):
        self.assertEqual(self.walker.__walk__(str(self.root)), [])

    def test_lists_files_in_a_flat_directory(self):
        a = self.touch("a.html")
        b = self.touch("b.css")
        self.assertCountEqual(self.walker.__walk__(str(self.root)), [str(a), str(b)])

    def test_recurses_into_nested_directories(self):
        top = self.touch("top.html")
        deep = self.touch("one", "two", "three", "deep.js")
        self.assertCountEqual(self.walker.__walk__(str(self.root)), [str(top), str(deep)])

    def test_directories_themselves_are_not_listed(self):
        (self.root / "empty_dir").mkdir()
        self.touch("dir", "file.txt")
        walked = self.walker.__walk__(str(self.root))
        self.assertEqual(walked, [str(self.root / "dir" / "file.txt")])

    def test_returns_paths_below_the_walked_directory(self):
        self.touch("a", "x.html")
        self.touch("b", "y.html")
        walked = self.walker.__walk__(str(self.root / "a"))
        self.assertEqual(walked, [str(self.root / "a" / "x.html")])


class TestLoadPath(DirectoryWalkerTestCase):
    def test_empty_directory_gives_empty_dict(self):
        self.assertEqual(self.walker.load_path(str(self.root)), {})

    def test_maps_file_name_without_extension_to_path_marker(self):
        index = self.touch("index.html")
        self.assertEqual(self.walker.load_path(str(self.root)), {"index": f"PATH|{index}"})

    def test_only_text_before_first_dot_is_used_as_key(self):
        minified = self.touch("style.min.css")
        self.assertEqual(self.walker.load_path(str(self.root)), {"style": f"PATH|{minified}"})

    def test_file_without_extension(self):
        readme = self.touch("README")
        self.assertEqual(self.walker.load_path(str(self.root)), {"README": f"PATH|{readme}"})

    def test_files_in_subdirectories_are_keyed_by_file_name_only(self):
        nested = self.touch("templates", "partials", "header.html")
        self.assertEqual(self.walker.load_path(str(self.root)), {"header": f"PATH|{nested}"})

    def test_collects_files_from_several_directories(self):
        self.touch("index.html")
        self.touch("static", "style.css")
        self.touch("static", "js", "app.js")
        self.assertEqual(set(self.walker.load_path(str(self.root))), {"index", "style", "app"})

    def test_every_value_points_to_an_existing_file(self):
        self.touch("a.html")
        self.touch("sub", "b.css")
        for value in self.walker.load_path(str(self.root)).values():
            prefix, _, file_path = value.partition("|")
            self.assertEqual(prefix, "PATH")
            self.assertTrue(os.path.isfile(file_path), file_path)

    def test_loading_a_subdirectory_only_returns_its_files(self):
        self.touch("index.html")
        self.touch("static", "style.css")
        result = self.walker.load_path(str(self.root / "static"))
        self.assertEqual(set(result), {"style"})

    def test_files_sharing_a_base_name_collapse_into_one_entry(self):
        # Documents current behaviour: app.js and app.css both map to "app",
        # so only one of them survives (which one depends on listdir order).
        js = self.touch("app.js")
        css = self.touch("app.css")
        result = self.walker.load_path(str(self.root))
        self.assertEqual(list(result), ["app"])
        self.assertIn(result["app"], {f"PATH|{js}", f"PATH|{css}"})

    def test_same_base_name_in_different_directories_collapses_too(self):
        self.touch("a", "page.html")
        self.touch("b", "page.html")
        self.assertEqual(list(self.walker.load_path(str(self.root))), ["page"])


class TestPathValidation(DirectoryWalkerTestCase):
    def test_root_itself_is_allowed(self):
        self.walker.load_path(str(self.root))  # must not raise

    def test_subdirectory_is_allowed(self):
        (self.root / "sub").mkdir()
        self.walker.load_path(str(self.root / "sub"))  # must not raise

    def test_missing_path_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            self.walker.load_path(str(self.root / "does-not-exist"))

    def test_path_outside_root_is_rejected(self):
        self.touch("secret.txt", base=self.outside)
        with self.assertRaisesRegex(Exception, "outside of allowed path"):
            self.walker.load_path(str(self.outside))

    def test_outside_path_is_rejected_even_though_it_exists(self):
        with self.assertRaises(Exception) as ctx:
            self.walker.load_path(str(self.outside))
        self.assertNotIsInstance(ctx.exception, FileNotFoundError)

    def test_parent_directory_is_rejected(self):
        with self.assertRaisesRegex(Exception, "outside of allowed path"):
            self.walker.load_path(str(self.root.parent))

    def test_dot_dot_traversal_is_rejected(self):
        (self.root / "sub").mkdir()
        sneaky = str(self.root / "sub" / ".." / ".." / "outside")
        with self.assertRaisesRegex(Exception, "outside of allowed path"):
            self.walker.load_path(sneaky)

    def test_dot_dot_that_stays_inside_root_is_allowed(self):
        (self.root / "a").mkdir()
        (self.root / "b").mkdir()
        self.walker.load_path(str(self.root / "a" / ".." / "b"))  # must not raise

    def test_sibling_directory_sharing_a_name_prefix_is_rejected(self):
        # "<tmp>/root_evil" starts with "<tmp>/root" but is not inside it
        evil = self.base / "root_evil"
        evil.mkdir()
        with self.assertRaisesRegex(Exception, "outside of allowed path"):
            self.walker.load_path(str(evil))

    def test_missing_path_is_reported_before_outside_check(self):
        with self.assertRaises(FileNotFoundError):
            self.walker.load_path(str(self.base / "nope"))

    def test_error_message_names_the_offending_path(self):
        with self.assertRaises(Exception) as ctx:
            self.walker.load_path(str(self.outside))
        self.assertIn(str(self.outside), str(ctx.exception))

    def test_ensure_path_valid_returns_none_for_valid_path(self):
        self.assertIsNone(self.walker.__ensure_path_valid__(str(self.root)))

    def test_symlink_pointing_outside_root_is_rejected(self):
        # The check uses abspath, which doesn't resolve symlinks, so a link
        # inside the root that points outside slips through. Using
        # os.path.realpath in __ensure_path_valid__ would fix this.
        self.touch("secret.txt", base=self.outside)
        link = self.root / "link"
        try:
            os.symlink(self.outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        with self.assertRaises(Exception):
            self.walker.load_path(str(link))


def run():
    unittest.main()

if __name__ == "__main__":
    run()