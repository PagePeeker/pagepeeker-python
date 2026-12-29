import base64
import hashlib
import hmac
import json
import pathlib
import re
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from pagepeeker import PagePeeker, PagePeekerError, __version__  # noqa: E402

KEY = "pp_live_abcdefghijklmnopqrstuvwxyz"
ID = "a" * 32
QUEUED = {"id": ID, "status": "queued"}
DONE = {"id": ID, "status": "done", "title": "Example"}
RATE_LIMITED = {"error": {"code": "rate_limited", "message": "Slow down"}}
NO_RESPONSE = {"error": {"code": "test_error", "message": "The test queued no response for this request."}}


class FakeApi(BaseHTTPRequestHandler):
    """Records each request and replies with the next queued response."""

    requests = []
    responses = []

    def reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        FakeApi.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": dict(self.headers),
                "body": json.loads(body) if body else None,
            }
        )
        response = FakeApi.responses.pop(0) if FakeApi.responses else (500, NO_RESPONSE)
        status, payload, headers = (response + ({},))[:3]
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write((payload if isinstance(payload, str) else json.dumps(payload)).encode())

    do_GET = do_POST = reply

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
BASE_URL = f"http://127.0.0.1:{server.server_address[1]}"


def setUpModule():
    threading.Thread(target=server.serve_forever, daemon=True).start()


def tearDownModule():
    server.shutdown()
    server.server_close()


class PagePeekerTest(unittest.TestCase):
    def setUp(self):
        FakeApi.requests = []
        FakeApi.responses = []

    def client(self, **options):
        settings = {"api_key": KEY, "signing_secret": "secret", "base_url": BASE_URL, "poll_interval": 0.01}
        return PagePeeker(**{**settings, **options})

    def test_screenshot_returns_a_render_that_is_done_at_once(self):
        FakeApi.responses.append((200, DONE))
        shot = self.client().screenshot("https://example.com", width=480)

        self.assertEqual(shot["title"], "Example")
        request = FakeApi.requests[0]
        self.assertEqual(f"{request['method']} {request['path']}", "POST /shot")
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(request["headers"]["User-Agent"], f"pagepeeker-python/{__version__}")
        self.assertEqual(request["body"], {"url": "https://example.com", "width": 480, "wait": 60})

    def test_screenshot_polls_a_queued_render_until_it_is_done(self):
        FakeApi.responses += [(202, QUEUED), (202, QUEUED), (200, DONE)]
        shot = self.client().screenshot("example.com", inline=True)

        self.assertEqual(shot["status"], "done")
        self.assertEqual(
            [f"{request['method']} {request['path']}" for request in FakeApi.requests],
            ["POST /shot", f"GET /shot/{ID}?inline=true", f"GET /shot/{ID}?inline=true"],
        )

    def test_screenshot_raises_a_failed_render_with_its_reason(self):
        failed = {
            "id": ID,
            "status": "failed",
            "reason": "navigation_failed",
            "message": "No response",
            "reason_url": "https://r",
        }
        FakeApi.responses.append((200, failed))

        with self.assertRaises(PagePeekerError) as caught:
            self.client().screenshot("example.com")
        self.assertEqual(caught.exception.code, "navigation_failed")
        self.assertEqual(caught.exception.reason_url, "https://r")
        self.assertEqual(caught.exception.id, ID)

    def test_screenshot_times_out_with_the_render_id(self):
        FakeApi.responses += [(202, QUEUED)] * 20

        with self.assertRaises(PagePeekerError) as caught:
            self.client(timeout=0.03).screenshot("example.com")
        self.assertEqual((caught.exception.code, caught.exception.id), ("timeout", ID))
        self.assertEqual(FakeApi.requests[0]["body"]["wait"], 0)

    def test_api_errors_carry_their_code_status_and_fields(self):
        error = {"code": "invalid_option", "message": "Bad width", "fields": {"width": "16 to 3840"}}
        FakeApi.responses.append((400, {"error": error}))

        with self.assertRaises(PagePeekerError) as caught:
            self.client().create_shot("example.com", width=1)
        self.assertEqual(caught.exception.code, "invalid_option")
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.fields, {"width": "16 to 3840"})

    def test_a_429_is_retried_after_retry_after(self):
        FakeApi.responses.append((429, RATE_LIMITED, {"Retry-After": "1"}))
        FakeApi.responses.append((200, {"renders_used": 3}))

        self.assertEqual(self.client().usage()["renders_used"], 3)
        self.assertEqual(len(FakeApi.requests), 2)

    def test_a_429_is_raised_when_retry_after_is_past_the_timeout(self):
        FakeApi.responses.append((429, RATE_LIMITED, {"Retry-After": "30"}))

        with self.assertRaises(PagePeekerError) as caught:
            self.client(timeout=1).usage()
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, 30)

    def test_a_response_that_is_not_json_is_invalid_response(self):
        FakeApi.responses.append((502, "<html>Bad gateway</html>"))

        with self.assertRaises(PagePeekerError) as caught:
            self.client().usage()
        self.assertEqual((caught.exception.code, caught.exception.status), ("invalid_response", 502))

    def test_a_missing_key_is_raised_without_a_request(self):
        with self.assertRaises(PagePeekerError) as caught:
            PagePeeker(api_key="", base_url=BASE_URL).usage()
        self.assertEqual(caught.exception.code, "missing_key")
        self.assertEqual(FakeApi.requests, [])

    def test_a_connection_failure_is_network_error(self):
        with self.assertRaises(PagePeekerError) as caught:
            PagePeeker(api_key=KEY, base_url="http://127.0.0.1:1").usage()
        self.assertEqual(caught.exception.code, "network_error")

    def test_reasons_and_ips_need_no_key(self):
        FakeApi.responses += [(200, {"reasons": [{"code": "x"}]}), (200, {"ips": ["1.2.3.4"]})]
        pagepeeker = PagePeeker(api_key="", base_url=BASE_URL)

        self.assertEqual(pagepeeker.reasons(), [{"code": "x"}])
        self.assertEqual(pagepeeker.ips(), ["1.2.3.4"])
        self.assertNotIn("Authorization", FakeApi.requests[0]["headers"])

    def test_get_shot_returns_a_failed_render_as_it_is(self):
        FakeApi.responses.append((200, {"id": ID, "status": "failed", "reason": "x"}))

        self.assertEqual(self.client().get_shot(ID)["status"], "failed")
        self.assertEqual(FakeApi.requests[0]["path"], f"/shot/{ID}")

    def test_download_decodes_image_base64_or_fetches_the_url(self):
        pagepeeker = self.client()
        self.assertEqual(pagepeeker.download({"id": ID, "image_base64": base64.b64encode(b"abc").decode()}), b"abc")

        FakeApi.responses.append((200, "xyz"))
        self.assertEqual(pagepeeker.download({"id": ID, "url": f"{BASE_URL}/files/x.jpeg"}), b"xyz")

    def test_signed_url_matches_the_javascript_sdk(self):
        url = self.client().signed_url("https://www.example.com/a b", width=480, height=360, full_page=False)

        query = f"url=https%3A%2F%2Fwww.example.com%2Fa%20b&width=480&height=360&full_page=false&key_id={KEY[:8]}"
        signature = hmac.new(b"secret", query.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(url, f"{BASE_URL}/shot?{query}&signature={signature}")

    def test_signed_url_encodes_a_selector(self):
        url = self.client().signed_url("example.com", selector="#a > .b", device="iphone-17")

        query = "url=example.com&selector=%23a%20%3E%20.b&device=iphone-17&key_id="
        self.assertTrue(url.startswith(f"{BASE_URL}/shot?{query}"), url)

    def test_screenshot_returns_a_pdf_without_width_and_height(self):
        pdf = {**DONE, "url": f"{BASE_URL}/files/x.pdf", "content_type": "application/pdf", "width": None, "height": None}
        FakeApi.responses += [(200, pdf), (200, "%PDF-1.4")]
        shot = self.client().screenshot("example.com", format="pdf", pdf_paper="a3", pdf_landscape=True)

        self.assertIsNone(shot["width"])
        body = {"url": "example.com", "format": "pdf", "pdf_paper": "a3", "pdf_landscape": True, "wait": 60}
        self.assertEqual(FakeApi.requests[0]["body"], body)
        self.assertEqual(self.client().download(shot), b"%PDF-1.4")

    def test_signed_url_refuses_wait_fresh_and_inline_and_needs_a_signing_secret(self):
        with self.assertRaises(PagePeekerError) as caught:
            self.client().signed_url("example.com", fresh=True)
        self.assertEqual(caught.exception.code, "unknown_option")

        with self.assertRaises(PagePeekerError) as caught:
            self.client(signing_secret="").signed_url("example.com")
        self.assertEqual(caught.exception.code, "missing_signing_secret")

    def test_version_matches_pyproject(self):
        pyproject = (ROOT / "pyproject.toml").read_text()
        self.assertEqual(re.search(r'^version = "(.+)"$', pyproject, re.M).group(1), __version__)


if __name__ == "__main__":
    unittest.main()
