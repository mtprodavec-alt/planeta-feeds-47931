import io
import os
import unittest
from unittest.mock import patch

from tools.start_import import accepted_job, main

DEST = ("https://mtprodavec-alt.github.io/planeta-feeds-47931/feed.xml", "47931", "34503")


class ImportTests(unittest.TestCase):
    def test_ack(self):
        self.assertEqual(accepted_job({"id": 454545, "process": 1, "response": -1}, "34503"), "454545")

    def test_source_id_is_not_an_ack(self):
        for d in ({"id": 34503, "response": -1, "process": 0},
                  {"id": "34503", "process": 1}, {"id": 454545, "process": 0},
                  {"id": 454545}, {"id": True, "process": 1}, [], None):
            self.assertIsNone(accepted_job(d, "34503"))

    @patch.dict(os.environ, {"PRICECREATOR_UUID": "placeholder"})
    @patch("tools.start_import.urlopen")
    def test_no_retry_or_server_text_on_error(self, send):
        send.side_effect = [TimeoutError("private"), io.BytesIO(b'private'),
                            io.BytesIO(b'{"id":34503,"process":0,"message":"private"}')]
        for i in range(3):
            with self.assertRaises(SystemExit) as err:
                main(*DEST)
            self.assertNotIn("private", str(err.exception))
            self.assertEqual(send.call_count, i+1)

    @patch("tools.start_import.urlopen")
    def test_foreign_destination(self, send):
        for k in range(3):
            args = list(DEST)
            args[k] = "1234"
            with self.assertRaisesRegex(SystemExit, "target"):
                main(*args)
        send.assert_not_called()
