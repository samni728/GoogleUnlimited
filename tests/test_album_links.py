"""GU-OPT-002 idempotence, multi-album, and verification gate tests."""
import hashlib
import sqlite3
import unittest
from webui import album_links
from webui.album_mapping import MappingError


class AlbumLinksTest(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        album_links.initialize(self.con)
        self.digest = hashlib.sha256(b"one-photo").hexdigest()

    def _two_buckets(self):
        for bucket, key in (("Oct", "album-oct"), ("Print", "album-print")):
            album_links.register_bucket(self.con, 1, bucket, bucket, key)

    def test_one_content_two_albums_idempotent(self):
        self._two_buckets()
        album_links.record_content(self.con, self.digest, 123,
                                   "media-1", cloud_verified=True)
        for bucket in ("Oct", "Print", "Print"):
            album_links.register_intent(self.con, self.digest, 1, bucket)
        result = album_links.preview(self.con)
        self.assertEqual(result["unique_media"], 1)
        self.assertEqual(result["intents"], 2)
        self.assertEqual(result["counts"]["ready"], 2)
        self.assertFalse(result["cloud_action_performed"])

    def test_cloud_media_key_alone_does_not_verify(self):
        self._two_buckets()
        album_links.record_content(self.con, self.digest, 123, "media-1")
        album_links.register_intent(self.con, self.digest, 1, "Oct")
        self.assertEqual(album_links.preview(self.con)["counts"]["needs_cloud_verification"], 1)
        with self.assertRaises(MappingError):
            album_links.confirm_linked(self.con, self.digest, 1, "Oct", externally_verified=True)

    def test_linked_requires_external_evidence(self):
        self._two_buckets()
        album_links.record_content(self.con, self.digest, 123, "media-1", cloud_verified=True)
        album_links.register_intent(self.con, self.digest, 1, "Oct")
        with self.assertRaises(MappingError):
            album_links.confirm_linked(self.con, self.digest, 1, "Oct")
        album_links.confirm_linked(self.con, self.digest, 1, "Oct", externally_verified=True)
        self.assertEqual(album_links.preview(self.con)["counts"]["linked"], 1)

    def test_missing_album_key_stays_blocked(self):
        album_links.register_bucket(self.con, 1, "Oct", "October")
        album_links.record_content(self.con, self.digest, 123, "media-1", cloud_verified=True)
        album_links.register_intent(self.con, self.digest, 1, "Oct")
        self.assertEqual(album_links.preview(self.con)["counts"]["needs_album_binding"], 1)

    def test_conflicting_key_and_size_rejected(self):
        self._two_buckets()
        album_links.record_content(self.con, self.digest, 123, "media-1")
        with self.assertRaises(MappingError):
            album_links.record_content(self.con, self.digest, 124, "media-1")
        with self.assertRaises(MappingError):
            album_links.record_content(self.con, self.digest, 123, "different-key")
        with self.assertRaises(MappingError):
            album_links.register_bucket(self.con, 1, "Oct", "New Name", "other-album")

    def test_unknown_targets_rejected(self):
        album_links.record_content(self.con, self.digest, 123)
        with self.assertRaises(MappingError):
            album_links.register_intent(self.con, self.digest, 2, "unknown")

if __name__ == "__main__":
    unittest.main()
