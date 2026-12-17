from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from io import BytesIO
from pathlib import Path
from unittest import mock

from bitcade.app import (
    SCREEN_CODE_FAILURE_LIMIT,
    STUDENT_PASS_COOKIE,
    BitcadeApp,
    BitcadeRequestHandler,
    make_bitcade_server,
)

BOUNDARY = "bitcade-test-boundary"
CABINET = "127.0.0.1"
STUDENT_DEVICE = "10.0.4.50"


def p5js_zip() -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("index.html", '<!doctype html><script src="libraries/p5.min.js"></script><script src="sketch.js"></script>')
        archive.writestr("sketch.js", "function setup() { createCanvas(400, 300); }")
        archive.writestr("libraries/p5.min.js", "window.p5 = function() {};")
    return buffer.getvalue()


def multipart(parts: list[tuple[str, str | None, bytes]]) -> bytes:
    body = b""
    for name, filename, content in parts:
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        content_type = "Content-Type: application/zip\r\n" if filename else ""
        body += f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n{content_type}\r\n".encode("utf-8") + content + b"\r\n"
    return body + f"--{BOUNDARY}--\r\n".encode("utf-8")


class NetworkAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = BitcadeApp(
            {
                "BITCADE_DATA_DIR": str(self.root / "data"),
                "BITCADE_DATABASE": str(self.root / "data" / "bitcade.db"),
                "BITCADE_SEED_SAMPLES": False,
                "BITCADE_SECRET_KEY": "test-secret",
                "BITCADE_PORT": 8080,
            }
        )
        self.app.detect_network_addresses = lambda: ["10.0.4.17"]
        mdns = mock.patch("bitcade.app.detect_mdns_name", return_value="")
        mdns.start()
        self.addCleanup(mdns.stop)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def call(
        self,
        path: str,
        *,
        method: str = "GET",
        remote: str = STUDENT_DEVICE,
        body: bytes = b"",
        content_type: str = "",
        cookie: str = "",
        accept: str = "",
        query: str = "",
    ) -> tuple[str, dict[str, str], bytes, BytesIO]:
        captured: dict[str, object] = {}

        def start_response(status: str, headers: list[tuple[str, str]]) -> None:
            captured["status"] = status
            captured["headers"] = dict(headers)

        stream = BytesIO(body)
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REMOTE_ADDR": remote,
            "CONTENT_TYPE": content_type,
            "CONTENT_LENGTH": str(len(body)),
            "HTTP_COOKIE": cookie,
            "HTTP_ACCEPT": accept,
            "wsgi.input": stream,
        }
        response = b"".join(self.app(environ, start_response))
        return str(captured["status"]), captured["headers"], response, stream  # type: ignore[return-value]

    def unlock(self, code: str | None = None, remote: str = STUDENT_DEVICE) -> tuple[str, dict[str, str]]:
        body = f"screen_code={code if code is not None else self.app.current_screen_code()}".encode("utf-8")
        status, headers, _, _ = self.call(
            "/student/unlock",
            method="POST",
            remote=remote,
            body=body,
            content_type="application/x-www-form-urlencoded",
        )
        return status, headers

    def pass_cookie(self) -> str:
        _, headers = self.unlock()
        return headers["Set-Cookie"].split(";", 1)[0]

    def upload(self, parts: list[tuple[str, str | None, bytes]], *, cookie: str = "", accept: str = "application/json"):
        return self.call(
            "/student/upload",
            method="POST",
            body=multipart(parts),
            content_type=f"multipart/form-data; boundary={BOUNDARY}",
            cookie=cookie,
            accept=accept,
        )

    # Server behaviour

    def serve(self, handler_class=BitcadeRequestHandler):
        server = make_bitcade_server("127.0.0.1", 0, self.app)
        server.RequestHandlerClass = handler_class
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            server.shutdown()
            server.server_close()

        self.addCleanup(stop)
        return server.server_port

    def test_idle_connection_does_not_block_other_requests(self) -> None:
        port = self.serve()
        # An idle browser preconnect, and a student upload that stalls halfway.
        idle = socket.create_connection(("127.0.0.1", port))
        stalled = socket.create_connection(("127.0.0.1", port))
        self.addCleanup(idle.close)
        self.addCleanup(stalled.close)
        stalled.sendall(
            b"POST /student/upload HTTP/1.1\r\nHost: bitcade\r\n"
            b"Content-Type: multipart/form-data; boundary=XX\r\nContent-Length: 5000000\r\n\r\n--XX\r\n"
        )

        started = time.monotonic()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
            self.assertEqual(response.status, 200)
        self.assertLess(time.monotonic() - started, 2)

    def test_upload_over_http_responds_without_waiting_for_client_to_hang_up(self) -> None:
        # wsgi.input is the raw socket; reading past Content-Length used to block until the
        # browser gave up, so every upload hung and the game only installed after a disconnect.
        port = self.serve()
        code = self.app.current_screen_code().encode("utf-8")
        body = multipart([("screen_code", None, code), ("package", "Orbit Test.zip", p5js_zip())])
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/student/upload",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", "Accept": "application/json"},
        )

        started = time.monotonic()
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read())
        self.assertTrue(result["ok"])
        self.assertLess(time.monotonic() - started, 3)

    def test_idle_connection_is_closed_after_timeout(self) -> None:
        class QuickTimeoutHandler(BitcadeRequestHandler):
            timeout = 0.3

        port = self.serve(QuickTimeoutHandler)
        idle = socket.create_connection(("127.0.0.1", port))
        self.addCleanup(idle.close)
        idle.settimeout(5)
        self.assertEqual(idle.recv(1), b"")

    # Device upload pass

    def test_unlock_with_wrong_code_sets_no_pass(self) -> None:
        wrong = "000000" if self.app.current_screen_code() != "000000" else "111111"
        status, headers = self.unlock(wrong)

        self.assertEqual(status, "302 Found")
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn("level=error", headers["Location"])

    def test_unlock_with_current_code_sets_scoped_pass_cookie(self) -> None:
        status, headers = self.unlock()

        self.assertEqual(status, "302 Found")
        cookie = headers["Set-Cookie"]
        self.assertTrue(cookie.startswith(f"{STUDENT_PASS_COOKIE}="))
        self.assertIn("Path=/student", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Max-Age=3600", cookie)

    def test_pass_status_reports_valid_tampered_and_expired_passes(self) -> None:
        cookie = self.pass_cookie()
        _, _, body, _ = self.call("/student/pass", cookie=cookie)
        self.assertTrue(json.loads(body)["active"])

        _, _, body, _ = self.call("/student/pass")
        self.assertFalse(json.loads(body)["active"])

        name, value = cookie.split("=", 1)
        nonce, expires, signature = value.split("|")
        tampered = f"{name}={nonce}|{int(expires) + 86400}|{signature}"
        _, _, body, _ = self.call("/student/pass", cookie=tampered)
        self.assertFalse(json.loads(body)["active"])

        past = int(time.time()) - 5
        expired = f"{name}={nonce}|{past}|{self.app.student_pass_signature(nonce, past)}"
        _, _, body, _ = self.call("/student/pass", cookie=expired)
        self.assertFalse(json.loads(body)["active"])

    def test_lab_computer_sees_only_the_code_step_until_unlocked(self) -> None:
        _, _, locked, _ = self.call("/student")
        locked_page = locked.decode("utf-8")
        self.assertIn("Step 1: Enter the cabinet code", locked_page)
        self.assertIn('action="/student/unlock"', locked_page)
        self.assertNotIn('action="/student/upload"', locked_page)
        self.assertNotIn("Build for this Bitcade", locked_page)
        self.assertNotIn("Submission checklist", locked_page)

        _, headers, unlocked, _ = self.call("/student", cookie=self.pass_cookie())
        page = unlocked.decode("utf-8")
        self.assertIn("Step 2: Upload your game", page)
        self.assertIn('id="student-upload-form"', page)
        self.assertNotIn('name="screen_code"', page)
        self.assertIn("unlocked on this computer", page)
        self.assertIn("Submission checklist", page)
        self.assertIn("Build for this Bitcade", page)
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_upload_with_pass_needs_no_code_and_returns_json(self) -> None:
        status, _, body, _ = self.upload([("package", "Orbit Test.zip", p5js_zip()), ("title", None, b"Orbit Test")], cookie=self.pass_cookie())

        self.assertEqual(status, "200 OK")
        result = json.loads(body)
        self.assertTrue(result["ok"])
        self.assertEqual(result["game_id"], "orbit-test")
        self.assertIn("/student/games/orbit-test/preview?token=", result["preview_url"])
        with self.app.connect() as conn:
            row = conn.execute("SELECT status FROM games WHERE id = 'orbit-test'").fetchone()
        self.assertEqual(row["status"], "pending")

    def test_upload_without_pass_is_refused_before_package_is_stored(self) -> None:
        package = p5js_zip() + b"x" * 1_000_000
        # Keep the post-rejection drain small so the test can see that the big body is not read.
        with mock.patch("bitcade.app.MAX_DISCARD_BYTES", 1024):
            status, _, body, stream = self.upload([("package", "Orbit Test.zip", package)])

        self.assertEqual(status, "400 Bad Request")
        result = json.loads(body)
        self.assertFalse(result["ok"])
        self.assertFalse(result["pass_active"])
        self.assertIn("expired", result["error"])
        self.assertLess(stream.tell(), len(package))
        self.assertEqual(list(self.app.uploads_dir.iterdir()), [])
        with self.app.connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM games").fetchone())

    def test_small_rejected_body_is_drained_so_the_error_reaches_the_browser(self) -> None:
        status, _, _, stream = self.upload([("package", "Orbit Test.zip", p5js_zip())])

        self.assertEqual(status, "400 Bad Request")
        self.assertEqual(stream.tell(), len(stream.getvalue()))

    def test_upload_without_pass_redirects_with_message_for_plain_form_posts(self) -> None:
        status, headers, _, _ = self.upload([("package", "Orbit Test.zip", p5js_zip())], accept="text/html")

        self.assertEqual(status, "302 Found")
        self.assertIn("/student?message=", headers["Location"])
        self.assertIn("level=error", headers["Location"])

    def test_upload_with_code_field_still_works_without_pass(self) -> None:
        code = self.app.current_screen_code().encode("utf-8")
        status, _, body, _ = self.upload([("screen_code", None, code), ("package", "Orbit Test.zip", p5js_zip())])

        self.assertEqual(status, "200 OK")
        self.assertTrue(json.loads(body)["ok"])

    def test_repeated_wrong_codes_lock_out_only_that_device(self) -> None:
        wrong = "000000" if self.app.current_screen_code() != "000000" else "111111"
        for _ in range(SCREEN_CODE_FAILURE_LIMIT):
            self.unlock(wrong)

        status, headers = self.unlock()
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn("Too%20many%20wrong%20codes", headers["Location"])

        _, other_headers = self.unlock(remote="10.0.4.51")
        self.assertIn("Set-Cookie", other_headers)

    # Cabinet display

    def test_play_page_shows_code_and_address_only_on_cabinet_display(self) -> None:
        code = self.app.current_screen_code()

        _, headers, cabinet, _ = self.call("/play", remote=CABINET)
        cabinet_page = cabinet.decode("utf-8")
        self.assertIn(code, cabinet_page)
        self.assertIn("http://10.0.4.17:8080/student", cabinet_page)
        self.assertIn("/student/code.json", cabinet_page)
        self.assertEqual(headers["Cache-Control"], "no-store")

        _, _, remote, _ = self.call("/play", remote=STUDENT_DEVICE)
        remote_page = remote.decode("utf-8")
        self.assertNotIn("data-upload-code", remote_page)
        self.assertNotIn("/student/code.json", remote_page)

    def test_play_page_hides_upload_banner_while_cabinet_is_offline(self) -> None:
        # The cabinet usually runs unplugged and joins the network only for upload sessions.
        self.app.detect_network_addresses = lambda: []

        _, _, cabinet, _ = self.call("/play", remote=CABINET)
        page = cabinet.decode("utf-8")
        self.assertIn('data-upload-callout aria-live="polite" hidden', page)
        self.assertIn("/student/code.json", page)

        self.app.detect_network_addresses = lambda: ["10.0.4.17"]
        self.app.network_snapshot = None
        _, _, cabinet, _ = self.call("/play", remote=CABINET)
        self.assertIn('data-upload-callout aria-live="polite">', cabinet.decode("utf-8"))

    def test_play_page_upload_banner_can_be_turned_off(self) -> None:
        self.app.update_branding_settings({"show_student_upload": ["0"]}, {})

        _, _, cabinet, _ = self.call("/play", remote=CABINET)
        self.assertNotIn("data-upload-code", cabinet.decode("utf-8"))
        self.assertFalse(self.app.branding()["show_student_upload"])

    def test_code_json_is_only_served_to_cabinet_display(self) -> None:
        status, _, _, _ = self.call("/student/code.json", remote=STUDENT_DEVICE)
        self.assertEqual(status, "403 Forbidden")

        status, _, body, _ = self.call("/student/code.json", remote=CABINET)
        self.assertEqual(status, "200 OK")
        data = json.loads(body)
        self.assertEqual(data["code"], self.app.current_screen_code())
        self.assertEqual(data["upload_url"], "http://10.0.4.17:8080/student")

    def test_cabinet_student_page_shows_code_and_address_without_forms(self) -> None:
        status, headers, body, _ = self.call("/student", remote=CABINET)
        page = body.decode("utf-8")

        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn(f'data-upload-code>{self.app.current_screen_code()}<', page)
        self.assertIn("<strong>http://10.0.4.17:8080/student</strong>", page)
        self.assertIn("/student/code.json", page)
        self.assertNotIn("<form", page)
        self.assertNotIn("<textarea", page)
        self.assertNotIn('name="package"', page)

    def test_cabinet_student_page_works_with_gamepad_only(self) -> None:
        _, _, body, _ = self.call("/student", remote=CABINET)
        page = body.decode("utf-8")

        body_tag = page[page.index("<body"):page.index(">", page.index("<body")) + 1]
        self.assertNotIn("no-gamepad-nav", body_tag)
        self.assertIn("cabinet-upload-page", body_tag)
        self.assertIn('<a class="button" href="/play" data-nav-start>Back to games</a>', page)
        self.assertIn('data-cabinet-back="/play"', page)

    def test_cabinet_student_page_explains_when_cabinet_is_offline(self) -> None:
        self.app.detect_network_addresses = lambda: []
        _, _, body, _ = self.call("/student", remote=CABINET)
        page = body.decode("utf-8")

        self.assertIn('data-upload-callout aria-live="polite" hidden', page)
        self.assertIn("isn't on the school network", page)
        self.assertNotIn("data-upload-offline hidden", page)

    def test_old_code_page_sends_cabinet_to_student_page(self) -> None:
        status, headers, _, _ = self.call("/student/code", remote=CABINET)
        self.assertEqual(status, "302 Found")
        self.assertEqual(headers["Location"], "/student")

        status, _, _, _ = self.call("/student/code", remote=STUDENT_DEVICE)
        self.assertEqual(status, "403 Forbidden")

    # Address detection

    def test_upload_urls_list_configured_url_then_mdns_name_then_addresses(self) -> None:
        self.app.public_url = "http://bitcade.school.example"
        self.app.port = 80
        with mock.patch("bitcade.app.detect_mdns_name", return_value="bitcade.local"):
            urls = self.app.student_upload_urls()

        self.assertEqual(
            urls,
            [
                "http://bitcade.school.example/student",
                "http://bitcade.local/student",
                "http://10.0.4.17/student",
            ],
        )

    def test_missing_network_address_is_explained_on_admin_page(self) -> None:
        self.app.detect_network_addresses = lambda: []
        self.assertEqual(self.app.student_upload_urls(), [])
        self.assertIn("no network address", self.app.render_network_access_panel())

    # Parallel uploads

    def test_parallel_same_title_uploads_get_separate_games(self) -> None:
        results: list[str] = []
        errors: list[BaseException] = []

        def install() -> None:
            try:
                results.append(self.app.install_uploaded_package(BytesIO(p5js_zip()), "Same Title.zip", student_form={}))
            except BaseException as error:  # pragma: no cover - reported below
                errors.append(error)

        threads = [threading.Thread(target=install) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 4)
        for game_id in results:
            self.assertTrue((self.app.games_dir / game_id / "index.html").is_file())


if __name__ == "__main__":
    unittest.main()
