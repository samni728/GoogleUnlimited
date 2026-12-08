"""Offline, credential-free GU-OPT-003 contract tests."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from webui.album_mapping import MappingError, group_for, proposed_album, plan


class AlbumMappingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "Family"

    def test_only_immediate_child_creates_album(self):
        files = [self.root / "root.jpg", self.root / "2008年10月/a.jpg",
                 self.root / "2008年10月/山间/第一天/b.jpg",
                 self.root / "2008年11月/c.jpg"]
        result = plan(1, self.root, reversed(files), "Family", "家庭")
        self.assertEqual(result["scanned_files"], 4)
        self.assertEqual(result["album_count"], 3)
        by_bucket = {x["bucket"]: x for x in result["groups"]}
        self.assertEqual(by_bucket[""]["album_name"], "Family")
        self.assertEqual(by_bucket["2008年10月"]["file_count"], 2)
        self.assertEqual(by_bucket["2008年10月"]["album_name"], "家庭｜2008年10月")
        self.assertNotIn("山间", by_bucket)
        self.assertFalse(result["cloud_changes"])

    def test_alias_only_changes_name_not_depth(self):
        a = self.root / "2008年10月/山间/a.jpg"
        result = plan(4, self.root, [a], "Family", "家庭",
                      aliases={"2008年10月": "家庭｜2008年10月｜在山间的照片"},
                      bindings={"2008年10月": "existing-album-key"})
        self.assertEqual(result["groups"][0]["bucket"], "2008年10月")
        self.assertEqual(result["groups"][0]["album_name"], "家庭｜2008年10月｜在山间的照片")
        self.assertEqual(result["groups"][0]["action"], "reuse_bound")

    def test_empty_subfolders_do_not_create_albums(self):
        self.assertEqual(plan(1, self.root, [], "Family", "家庭")["album_count"], 0)

    def test_paths_outside_root_rejected(self):
        with self.assertRaises(MappingError):
            group_for(self.root, self.root.parent / "other/file.jpg")
        with self.assertRaises(MappingError):
            group_for(self.root, self.root / "../other/file.jpg")
        with self.assertRaises(MappingError):
            group_for(self.root, self.root)

    def test_symlink_escape_rejected(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        self.root.mkdir()
        (self.root / "escape").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(MappingError):
            group_for(self.root, self.root / "escape" / "a.jpg")
        with self.assertRaises(MappingError):
            plan(2, self.root, [self.root / "escape" / "a.jpg"], "Family", "家庭")

    def test_same_display_name_requires_alias_review(self):
        with self.assertRaises(MappingError):
            plan(1, self.root, [self.root / "A/a.jpg", self.root / "B/b.jpg"],
                 "Family", "家庭", aliases={"A": "Same", "B": "Same"})

    def test_different_prefixes_and_unicode(self):
        self.assertEqual(proposed_album("root", "家庭", "十月"), "家庭｜十月")
        with self.assertRaises(MappingError):
            proposed_album("root", "家庭", "十月", alias="bad\nname")

if __name__ == "__main__":
    unittest.main()
