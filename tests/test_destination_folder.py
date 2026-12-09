# -*- coding: utf-8 -*-

import os
import tempfile
import unittest
from types import SimpleNamespace

from quasarr.providers import shared_state, utils


class DestinationFolderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        saved = shared_state.values, shared_state.lock
        shared_state.values = {"dbfile": os.path.join(tmp.name, "Quasarr.db")}
        shared_state.lock = None

        def restore():
            shared_state.values, shared_state.lock = saved
            tmp.cleanup()

        self.addCleanup(restore)

    def test_arr_categories_get_their_folder_and_the_rest_quasarr(self):
        for package_id, folder in (
            ("Quasarr_movies_0123abcd", "radarr/<jd:packagename>"),
            ("Quasarr_tv_0123abcd", "sonarr/<jd:packagename>"),
            ("Quasarr_docs_0123abcd", "Quasarr/<jd:packagename>"),
            ("Quasarr_music_0123abcd", "Quasarr/<jd:packagename>"),
            ("not-a-quasarr-id", "Quasarr/<jd:packagename>"),
            (None, "Quasarr/<jd:packagename>"),
        ):
            with self.subTest(package_id):
                self.assertEqual(folder, utils.destination_folder(package_id))

    def test_download_package_sends_the_folder_and_nothing_else_changes(self):
        sent = []
        device = SimpleNamespace(
            linkgrabber=SimpleNamespace(
                add_links=lambda params: sent.extend(params) or True
            )
        )
        state = SimpleNamespace(
            run_device_request=lambda name, fn, default=None: fn(device)
        )
        self.assertTrue(
            utils.download_package(
                ["https://hoster.invalid/f"],
                "Synthetic.Show.S01E01",
                "pw",
                "Quasarr_tv_0123abcd",
                state,
            )
        )
        self.assertEqual(
            {
                "autostart": False,
                "links": '["https://hoster.invalid/f"]',
                "packageName": "Synthetic.Show.S01E01",
                "extractPassword": "pw",
                "priority": "DEFAULT",
                "downloadPassword": "pw",
                "destinationFolder": "sonarr/<jd:packagename>",
                "comment": "Quasarr_tv_0123abcd",
                "overwritePackagizerRules": True,
            },
            sent[0],
        )


if __name__ == "__main__":
    unittest.main()
