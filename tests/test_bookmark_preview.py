import unittest

from bookmark_preview import preview_titles


class BookmarkPreviewTests(unittest.TestCase):
    def test_owner_sees_her_private_title(self):
        self.assertEqual(preview_titles("Alice"), ("Alice's private trip notes",))

    def test_signed_out_viewer_sees_no_titles(self):
        self.assertEqual(preview_titles(None), ())
