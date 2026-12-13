"""buddyctl error reporting, with urllib faked: no server needed."""
import io
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import buddyctl  # noqa: E402


def http_error(body: bytes, code: int = 400, reason: str = "Bad Request") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x/tickets/1/continue", code, reason, {}, io.BytesIO(body))


class CallErrorTest(unittest.TestCase):
    def failure(self, error: urllib.error.HTTPError) -> str:
        with mock.patch.object(buddyctl, "settings", return_value=("http://x", "t")), \
                mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(SystemExit) as raised:
                buddyctl.call("POST", "/tickets/1/continue", {})
        return str(raised.exception)

    def test_shows_the_servers_error_field(self):
        self.assertEqual(self.failure(http_error(b'{"error": "unknown ticket"}', 404, "Not Found")),
                         "error 404: unknown ticket")

    def test_shows_the_servers_message_field(self):
        self.assertEqual(self.failure(http_error(b'{"message": "ticket 3 is still running"}')),
                         "error 400: ticket 3 is still running")

    def test_empty_body_falls_back_to_the_reason(self):
        self.assertEqual(self.failure(http_error(b"")), "error 400: Bad Request")

    def test_non_json_body_falls_back_to_the_reason(self):
        self.assertEqual(self.failure(http_error(b"<html>oops</html>", 502, "Bad Gateway")),
                         "error 502: Bad Gateway")


if __name__ == "__main__":
    unittest.main()
