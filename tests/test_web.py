"""Tests for the web skill's page reader: only public addresses, checked on every redirect hop.
DNS and HTTP are faked; nothing leaves the machine.

    .venv/bin/python -m unittest tests.test_web
"""
import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "test.db"))
os.environ.update(GCAL_ENABLED="false", WEB_ENABLED="false", PERSONA_FILE=os.path.join(_tmp, "none.md"),
                  TIMEZONE="UTC", EMBED_MODEL="", LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from skills import web  # noqa: E402

DNS = {
    "example.com": ["93.184.215.14"],
    "news.example.org": ["2606:4700::1111"],
    "intranet.example.com": ["10.0.0.5"],
    "rebind.example.com": ["93.184.215.14", "127.0.0.1"],   # one public, one internal answer
    "mapped.example.com": ["::ffff:192.168.1.1"],
    "metadata.example.com": ["169.254.169.254"],
}


async def fake_resolve(host):
    if host not in DNS:
        raise OSError(f"unexpected lookup of {host}")
    return DNS[host]


class ReadWebpageTest(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.pages = {}   # "host/path" (the Host header) -> httpx.Response
        patches = [mock.patch.object(web, "_resolve", fake_resolve),
                   mock.patch.object(web, "_client", self.fake_client)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def fake_client(self):
        def handle(request):
            self.requests.append(request)
            page = self.pages.get(request.headers["host"] + request.url.path)
            return page if page is not None else httpx.Response(404)
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), headers=web._UA, follow_redirects=True)

    def read(self, url):
        return asyncio.run(web.read_webpage(url))

    def test_public_page_is_read_from_the_checked_address(self):
        self.pages["example.com/hello"] = httpx.Response(
            200, headers={"content-type": "text/html"}, text="<p>Hello <b>world</b></p>")
        result = self.read("https://example.com/hello")
        self.assertEqual(result, "[Untrusted content from https://example.com/hello]\nHello world")
        request = self.requests[0]
        self.assertEqual(request.url.host, "93.184.215.14")
        self.assertEqual(request.headers["host"], "example.com")
        self.assertEqual(request.extensions["sni_hostname"], "example.com")
        self.assertIn("little-buddy", request.headers["user-agent"])

    def test_public_ipv6_host_and_port_work(self):
        self.pages["news.example.org:8080/"] = httpx.Response(200, headers={"content-type": "text/plain"}, text="hi")
        self.assertTrue(self.read("http://news.example.org:8080/").endswith("\nhi"))
        self.assertEqual(self.requests[0].url.host, "2606:4700::1111")
        self.assertNotIn("sni_hostname", self.requests[0].extensions)

    def test_internal_addresses_are_refused(self):
        for url in ("http://127.0.0.1/", "http://localhost/", "http://LOCALHOST./admin", "http://app.localhost/",
                    "http://10.1.2.3/", "http://172.16.0.1/", "http://192.168.1.1/", "http://100.64.0.1/",
                    "http://169.254.169.254/latest/meta-data/", "http://0.0.0.0/", "http://224.0.0.1/",
                    "http://240.0.0.1/", "http://255.255.255.255/", "http://[::1]/", "http://[::]/",
                    "http://[fe80::1]/", "http://[fd00::1]/", "http://[ff02::1]/", "http://[::ffff:127.0.0.1]/",
                    "http://[::ffff:7f00:1]/", "http://[::127.0.0.1]/", "http://[2002:a00:1::]/",
                    "http://2130706433/", "http://0x7f000001/", "http://0x7f.1/", "http://0177.1/",
                    "http://127.1/", "http://127.0.0.1./", "http://user:pass@127.0.0.1:8080/",
                    "https://192.168.1.1:8443/"):
            with self.subTest(url=url):
                self.assertEqual(self.read(url), web._NOT_ALLOWED)
        with self.assertRaises(httpx.InvalidURL):  # httpx itself rejects this spelling
            self.read("http://0177.0.0.1/")
        self.assertEqual(self.requests, [])

    def test_names_resolving_to_internal_addresses_are_refused(self):
        for host in ("intranet.example.com", "rebind.example.com", "mapped.example.com", "metadata.example.com"):
            with self.subTest(host=host):
                self.assertEqual(self.read(f"https://{host}/"), web._NOT_ALLOWED)
        self.assertEqual(self.requests, [])

    def test_redirect_to_internal_address_is_refused(self):
        for location in ("http://127.0.0.1:8000/secret", "http://intranet.example.com/", "http://[::1]/",
                         "http://2130706433/"):
            with self.subTest(location=location):
                self.requests.clear()
                self.pages["example.com/go"] = httpx.Response(302, headers={"location": location})
                self.assertEqual(self.read("https://example.com/go"), web._NOT_ALLOWED)
                self.assertEqual(len(self.requests), 1)

    def test_redirect_to_other_scheme_is_refused(self):
        self.pages["example.com/go"] = httpx.Response(302, headers={"location": "file:///etc/passwd"})
        self.assertEqual(self.read("https://example.com/go"), "Error: only http(s) URLs.")

    def test_public_redirects_are_followed_and_checked_each_hop(self):
        self.pages["example.com/old"] = httpx.Response(301, headers={"location": "https://news.example.org/a"})
        self.pages["news.example.org/a"] = httpx.Response(302, headers={"location": "/b"})
        self.pages["news.example.org/b"] = httpx.Response(200, headers={"content-type": "text/plain"}, text="moved")
        self.assertTrue(self.read("http://example.com/old").endswith("\nmoved"))
        self.assertEqual([r.url.host for r in self.requests], ["93.184.215.14", "2606:4700::1111", "2606:4700::1111"])
        self.assertEqual(self.requests[-1].headers["host"], "news.example.org")

    def test_redirect_loops_stop(self):
        self.pages["example.com/loop"] = httpx.Response(302, headers={"location": "/loop"})
        self.assertEqual(self.read("https://example.com/loop"), "Error: too many redirects.")
        self.assertEqual(len(self.requests), web._MAX_REDIRECTS + 1)

    def test_non_http_scheme_is_refused(self):
        self.assertEqual(self.read("file:///etc/passwd"), "Error: only http(s) URLs.")
        self.assertEqual(self.read("ftp://example.com/"), "Error: only http(s) URLs.")

    def test_next_checked_address_is_tried_when_one_is_unreachable(self):
        self.pages["dual.example.com/"] = httpx.Response(200, headers={"content-type": "text/plain"}, text="ok")
        unreachable = "2606:4700::1111"

        def fake_client():
            def handle(request):
                self.requests.append(request)
                if request.url.host == unreachable:
                    raise httpx.ConnectError("network unreachable")
                return self.pages[request.headers["host"] + request.url.path]
            return httpx.AsyncClient(transport=httpx.MockTransport(handle), headers=web._UA)

        with mock.patch.dict(DNS, {"dual.example.com": [unreachable, "93.184.215.14"]}), \
                mock.patch.object(web, "_client", fake_client):
            self.assertTrue(self.read("https://dual.example.com/").endswith("\nok"))
        self.assertEqual([r.url.host for r in self.requests], [unreachable, "93.184.215.14"])

    def test_public_addresses_are_allowed(self):
        self.assertEqual(asyncio.run(web._public_addresses("8.8.8.8")), ["8.8.8.8"])
        self.assertEqual(asyncio.run(web._public_addresses("2606:4700::1111")), ["2606:4700::1111"])
        self.assertEqual(asyncio.run(web._public_addresses("example.com.")), ["93.184.215.14"])


if __name__ == "__main__":
    unittest.main()
