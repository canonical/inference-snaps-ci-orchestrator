import email.utils
import http.client
import io
import math
import socket
import ssl
import time
import unittest
import urllib.error
from unittest import mock

import github_client
import orchestrator


def http_error(code, headers=None, body=b""):
    return urllib.error.HTTPError("https://x", code, "err", headers, io.BytesIO(body))


class RetryTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("github_client.time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_get_retries_remote_disconnect_then_succeeds(self):
        client = github_client.GitHub("t")
        results = [http.client.RemoteDisconnected("closed"), http_error(502), ({"ok": 1}, "")]

        def send(_request):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(github_client.GitHub, "_send", side_effect=send):
            self.assertEqual(client.get("/x"), {"ok": 1})
        self.assertEqual(self.sleep.call_count, 2)

    def test_get_gives_up_after_max_attempts(self):
        client = github_client.GitHub("t")
        with mock.patch.object(github_client.GitHub, "_send", side_effect=http_error(502)) as send:
            with self.assertRaises(urllib.error.HTTPError):
                client.get("/x")
        self.assertEqual(send.call_count, github_client.REQUEST_ATTEMPTS)

    def test_client_errors_are_not_retried(self):
        client = github_client.GitHub("t")
        with mock.patch.object(github_client.GitHub, "_send", side_effect=http_error(404)) as send:
            with self.assertRaises(urllib.error.HTTPError):
                client.get("/x")
        self.assertEqual(send.call_count, 1)

    def test_writes_are_not_retried(self):
        client = github_client.GitHub("t")
        with mock.patch.object(github_client.GitHub, "_send", side_effect=http_error(502)) as send:
            with self.assertRaises(urllib.error.HTTPError):
                client.post("/x", {})
        self.assertEqual(send.call_count, 1)

    def test_get_honours_retry_after(self):
        client = github_client.GitHub("t")
        results = [http_error(503, {"Retry-After": "7"}), ({"ok": 1}, "")]

        def send(_request):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(github_client.GitHub, "_send", side_effect=send):
            self.assertEqual(client.get("/x"), {"ok": 1})
        self.sleep.assert_called_once_with(7.0)

    def test_get_retries_primary_rate_limit_until_reset(self):
        client = github_client.GitHub("t")
        reset = str(int(time.time()) + 10)
        limited = http_error(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset})
        results = [limited, ({"ok": 1}, "")]

        def send(_request):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(github_client.GitHub, "_send", side_effect=send):
            self.assertEqual(client.get("/x"), {"ok": 1})
        self.assertAlmostEqual(self.sleep.call_args[0][0], 11, delta=2)

    def test_get_does_not_wait_longer_than_the_cap(self):
        client = github_client.GitHub("t")
        error = http_error(429, {"Retry-After": str(int(github_client.MAX_RETRY_WAIT) + 1)})
        with mock.patch.object(github_client.GitHub, "_send", side_effect=error) as send:
            errors = orchestrator.Orchestrator(client).run(["a/b", "a/c"])
        self.assertEqual(errors, 0)
        self.assertEqual(send.call_count, 1)
        self.sleep.assert_not_called()

    def test_exhausted_short_rate_limit_stops_scan(self):
        error = http_error(429, {"Retry-After": "1"})
        with mock.patch.object(github_client.GitHub, "_send", side_effect=error) as send:
            errors = orchestrator.Orchestrator(github_client.GitHub("t")).run(["a/b", "a/c"])
        self.assertEqual(errors, 0)
        self.assertEqual(send.call_count, github_client.REQUEST_ATTEMPTS)
        self.assertTrue(all(call.args[0].full_url.endswith("/repos/a/b/pulls?state=open&per_page=100")
                            for call in send.call_args_list))

    def test_rate_limit_without_timing_defers_without_waiting(self):
        headers = http.client.HTTPMessage()
        headers["X-RateLimit-Remaining"] = "0"  # No reset header.
        for error in (http_error(429), http_error(403, headers),
                      http_error(403, body=b'{"message":"You have exceeded a secondary rate limit."}')):
            with self.subTest(error=error), mock.patch.object(
                github_client.GitHub, "_send", side_effect=error
            ) as send:
                self.sleep.reset_mock()
                with self.assertRaises(github_client.RateLimitDeferred):
                    github_client.GitHub("t").get("/x")
                send.assert_called_once()
                self.sleep.assert_not_called()

    def test_body_only_secondary_limit_on_write_defers_without_retry(self):
        error = http_error(403, body=b'{"message":"You have exceeded a secondary rate limit."}')
        with mock.patch.object(github_client.GitHub, "_send", side_effect=error) as send:
            with self.assertRaises(github_client.RateLimitDeferred):
                github_client.GitHub("t").post("/repos/a/b/issues/1/labels", {"labels": ["trigger-tests"]})
        send.assert_called_once()
        self.sleep.assert_not_called()

    def test_write_is_retried_only_when_never_sent(self):
        client = github_client.GitHub("t")
        refused = urllib.error.URLError(ConnectionRefusedError())
        results = [refused, socket_gaierror(), ({"id": 1}, "")]

        def send(_request):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(github_client.GitHub, "_send", side_effect=send):
            self.assertEqual(client.post("/x", {}), {"id": 1})

    def test_graphql_rate_limit_in_success_response_defers_scan(self):
        client = github_client.GitHub("t")
        for error in (
            {"type": "RATE_LIMITED", "message": "Quota exhausted"},
            {"message": "API rate limit exceeded for user."},
            {"message": "You have exceeded a secondary rate limit."},
        ):
            response = {"data": None, "errors": [{"message": "Another error"}, error]}
            with self.subTest(error=error), mock.patch.object(client, "_send", return_value=(response, "")) as send:
                with self.assertRaisesRegex(github_client.RateLimitDeferred, "POST https://api.github.com/graphql"):
                    client.graphql("query { viewer { login } }", {})
                send.assert_called_once()
                self.sleep.assert_not_called()

    def test_other_graphql_errors_do_not_defer_scan(self):
        client = github_client.GitHub("t")
        response = {"errors": [{"type": "FORBIDDEN", "message": "Permission denied"}]}
        with mock.patch.object(client, "_send", return_value=(response, "")):
            with self.assertRaisesRegex(ValueError, "GitHub GraphQL: Permission denied"):
                client.graphql("query { viewer { login } }", {})

    def test_write_timeout_is_not_retried(self):
        client = github_client.GitHub("t")
        with mock.patch.object(github_client.GitHub, "_send", side_effect=TimeoutError()) as send:
            with self.assertRaises(TimeoutError):
                client.post("/x", {})
        self.assertEqual(send.call_count, 1)

    def test_final_error_names_the_failed_request(self):
        client = github_client.GitHub("t")
        with mock.patch.object(github_client.GitHub, "_send", side_effect=http_error(502)):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                client.get("/repos/a/b/pulls/1")
        self.assertIn("GET https://api.github.com/repos/a/b/pulls/1", github_client.describe(caught.exception))

    def test_retry_after_http_date_is_parsed_and_capped(self):
        client = github_client.GitHub("t")
        future = email.utils.formatdate(time.time() + 120, usegmt=True)
        error = http_error(503, {"Retry-After": future})
        with mock.patch.object(github_client.GitHub, "_send", side_effect=error) as send:
            with self.assertRaises(urllib.error.HTTPError):
                client.get("/x")
        self.assertEqual(send.call_count, 1)

    def test_retry_after_http_date_sets_the_delay(self):
        future = email.utils.formatdate(time.time() + 30, usegmt=True)
        delay = github_client.server_wait(http_error(503, {"Retry-After": future}))
        self.assertAlmostEqual(delay, 30, delta=2)

    def test_garbage_retry_after_falls_back_to_backoff(self):
        self.assertIsNone(github_client.server_wait(http_error(503, {"Retry-After": "soon"})))

    def test_non_finite_delays_fall_back_to_backoff(self):
        for value in ("NaN", "inf", "-inf"):
            self.assertIsNone(github_client.server_wait(http_error(503, {"Retry-After": value})), value)
            limited = http_error(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": value})
            self.assertIsNone(github_client.server_wait(limited), value)

    def test_nan_retry_after_still_retries(self):
        client = github_client.GitHub("t")
        results = [http_error(503, {"Retry-After": "NaN"}), ({"ok": 1}, "")]

        def send(_request):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(github_client.GitHub, "_send", side_effect=send):
            self.assertEqual(client.get("/x"), {"ok": 1})
        self.assertTrue(math.isfinite(self.sleep.call_args[0][0]))

    def test_certificate_errors_are_permanent(self):
        cert = ssl.SSLCertVerificationError("certificate verify failed")
        self.assertFalse(github_client.is_transient(urllib.error.URLError(cert)))
        self.assertFalse(github_client.is_transient(cert))
        client = github_client.GitHub("t")
        with mock.patch.object(github_client.GitHub, "_send", side_effect=urllib.error.URLError(cert)) as send:
            with self.assertRaises(urllib.error.URLError):
                client.get("/x")
        self.assertEqual(send.call_count, 1)

    def test_invalid_url_is_permanent(self):
        self.assertFalse(github_client.is_transient(http.client.InvalidURL("bad url")))
        errors = self.run_with(http.client.InvalidURL("bad url"))
        self.assertEqual(errors, 1)

    def run_with(self, error):
        github = mock.Mock()
        github.get_all.side_effect = error
        return orchestrator.Orchestrator(github).run(["a/b c"])

    def test_every_5xx_is_transient(self):
        for code in (500, 501, 502, 503, 504, 520, 524, 599):
            self.assertTrue(github_client.is_transient(http_error(code)), code)
        self.assertFalse(github_client.is_transient(http_error(404)))

    def test_rate_limit_is_transient(self):
        self.assertTrue(github_client.is_transient(http_error(429)))
        self.assertTrue(github_client.is_transient(http_error(403, {"Retry-After": "5"})))
        self.assertFalse(github_client.is_transient(http_error(403)))


def socket_gaierror():
    return urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))


class RunTests(unittest.TestCase):
    def make(self, process_error, prs):
        github = mock.Mock()
        github.get_all.return_value = [{"number": n} for n in range(prs)]
        run = orchestrator.Orchestrator(github)
        run.process = mock.Mock(side_effect=process_error)
        return run

    def test_few_transient_errors_do_not_fail_the_run(self):
        errors = self.make(http.client.RemoteDisconnected("closed"), 1).run(["a/b"])
        self.assertEqual(errors, 0)

    def test_many_transient_errors_fail_the_run(self):
        errors = self.make(http_error(502), orchestrator.MAX_TRANSIENT_ERRORS + 1).run(["a/b"])
        self.assertGreater(errors, 0)

    def test_permanent_errors_fail_the_run(self):
        self.assertEqual(self.make(http_error(404), 1).run(["a/b"]), 1)


if __name__ == "__main__":
    unittest.main()
