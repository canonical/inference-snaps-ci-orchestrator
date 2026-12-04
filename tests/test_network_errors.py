import http.client
import io
import unittest
import urllib.error
from unittest import mock

import orchestrator


def http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b""))


class RetryTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("orchestrator.time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_get_retries_remote_disconnect_then_succeeds(self):
        client = orchestrator.GitHub("t")
        results = [http.client.RemoteDisconnected("closed"), http_error(502), ({"ok": 1}, "")]

        def send(_request):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(orchestrator.GitHub, "_send", side_effect=send):
            self.assertEqual(client.get("/x"), {"ok": 1})
        self.assertEqual(self.sleep.call_count, 2)

    def test_get_gives_up_after_max_attempts(self):
        client = orchestrator.GitHub("t")
        with mock.patch.object(orchestrator.GitHub, "_send", side_effect=http_error(502)) as send:
            with self.assertRaises(urllib.error.HTTPError):
                client.get("/x")
        self.assertEqual(send.call_count, orchestrator.REQUEST_ATTEMPTS)

    def test_client_errors_are_not_retried(self):
        client = orchestrator.GitHub("t")
        with mock.patch.object(orchestrator.GitHub, "_send", side_effect=http_error(404)) as send:
            with self.assertRaises(urllib.error.HTTPError):
                client.get("/x")
        self.assertEqual(send.call_count, 1)

    def test_writes_are_not_retried(self):
        client = orchestrator.GitHub("t")
        with mock.patch.object(orchestrator.GitHub, "_send", side_effect=http_error(502)) as send:
            with self.assertRaises(urllib.error.HTTPError):
                client.post("/x", {})
        self.assertEqual(send.call_count, 1)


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
