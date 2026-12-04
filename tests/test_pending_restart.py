import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.__main__ import (
    ImageUpdates,
    clear_pending_restart,
    main,
    pending_restart_path,
    read_pending_restart,
    retry_pending_restart,
    write_pending_restart,
)

CWD = "/projects/app"
UPDATES = ImageUpdates({"app": {"prev": "old", "current": "new"}}, ["web", "db"])
INVALID_SERVICES = "services must be a non-empty list of strings"
INVALID_MARKERS = (
    (b"not json", "not valid JSON"),
    (b"[]", "not a JSON object"),
    (b"{}", INVALID_SERVICES),
    (b'{"services": []}', INVALID_SERVICES),
    (b'{"services": [1]}', INVALID_SERVICES),
    (b'{"services": "web"}', INVALID_SERVICES),
)


class PendingRestartTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = os.path.join(temp.name, "pending_restarts")
        patcher = mock.patch("src.__main__.PENDING_RESTARTS_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = pending_restart_path(CWD)


class PendingRestartHelpersTest(PendingRestartTestCase):
    def test_path_depends_on_absolute_path_only(self):
        self.assertNotEqual(
            pending_restart_path("/a/app"), pending_restart_path("/b/app")
        )
        self.assertEqual(
            pending_restart_path("/a/app"), pending_restart_path("/a/app/")
        )
        self.assertEqual(os.path.dirname(pending_restart_path("/a/app")), self.dir)

    def test_write_then_read_round_trips_services(self):
        write_pending_restart("/a/app", ["web", "db"])
        self.assertEqual(read_pending_restart("/a/app"), ["web", "db"])
        self.assertEqual(
            os.listdir(self.dir), [Path(pending_restart_path("/a/app")).name]
        )

    def test_read_missing_file_returns_none(self):
        self.assertIsNone(read_pending_restart("/a/app"))

    def test_retry_without_marker_succeeds_without_restarting(self):
        with mock.patch("src.__main__.up_containers") as upper:
            self.assertTrue(retry_pending_restart(CWD))
        upper.assert_not_called()

    def test_invalid_content_is_rejected_with_path_and_reason(self):
        os.makedirs(self.dir)
        cases = INVALID_MARKERS + ((b"\xff\xfe", "not valid JSON"),)
        for content, reason in cases:
            with self.subTest(content=content):
                Path(self.path).write_bytes(content)
                with self.assertRaises(ValueError) as raised:
                    read_pending_restart(CWD)
                self.assertEqual(
                    str(raised.exception),
                    f"Invalid pending restart file {self.path}: {reason}",
                )
                self.assertEqual(Path(self.path).read_bytes(), content)

    def test_unreadable_marker_is_rejected_like_invalid_content(self):
        os.makedirs(self.path)
        with self.assertRaises(ValueError) as raised:
            read_pending_restart(CWD)
        self.assertTrue(
            str(raised.exception).startswith(
                f"Invalid pending restart file {self.path}: cannot be read: "
            ),
            str(raised.exception),
        )

    def test_clear_removes_file_and_ignores_missing_file(self):
        write_pending_restart(CWD, ["web"])
        clear_pending_restart(CWD)
        self.assertFalse(os.path.exists(self.path))
        clear_pending_restart(CWD)

    def test_failed_write_leaves_no_files(self):
        with (
            mock.patch("src.__main__.os.replace", side_effect=OSError("boom")),
            self.assertRaises(OSError),
        ):
            write_pending_restart(CWD, ["web"])
        self.assertEqual(os.listdir(self.dir), [])


class MainPendingRestartTest(PendingRestartTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("sys.argv", ["src", CWD])
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, *, update=None, restartable=True, up=True, webhook=True):
        env = {"CIU_DISCORD_WEBHOOK_URL": "https://example.invalid/hook"}
        out = io.StringIO()
        with (
            mock.patch.dict("os.environ", env if webhook else {}, clear=True),
            mock.patch("src.__main__.update_images", return_value=update) as updater,
            mock.patch("src.__main__.is_restartable_project", return_value=restartable),
            mock.patch("src.__main__.up_containers", return_value=up) as upper,
            mock.patch("src.__main__.get_error_log_count", return_value=0),
            mock.patch("src.__main__.time.sleep"),
            mock.patch("src.__main__.send_to_discord") as notify,
            contextlib.redirect_stdout(out),
        ):
            status = main()
        titles = [call.args[2]["title"] for call in notify.call_args_list]
        return status, upper, updater, titles, out.getvalue()

    def write_marker(self, content: bytes):
        os.makedirs(self.dir, exist_ok=True)
        Path(self.path).write_bytes(content)

    def test_failed_restart_leaves_marker_with_exact_services(self):
        status, upper, _, _, _ = self.run_main(update=UPDATES, up=False)
        self.assertEqual(status, 1)
        upper.assert_called_once_with(CWD, ["web", "db"])
        self.assertEqual(read_pending_restart(CWD), ["web", "db"])

    def test_successful_restart_leaves_no_marker(self):
        status, _, _, titles, _ = self.run_main(update=UPDATES, up=True)
        self.assertEqual(status, 0)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(titles, ["Docker image updated and restarted (app)"])

    def test_non_restartable_project_never_writes_marker(self):
        status, upper, _, _, _ = self.run_main(update=UPDATES, restartable=False)
        self.assertEqual(status, 0)
        upper.assert_not_called()
        self.assertFalse(os.path.exists(self.dir))

    def test_retry_success_clears_marker_notifies_and_continues(self):
        for webhook in (True, False):
            with self.subTest(webhook=webhook):
                write_pending_restart(CWD, ["web"])
                status, upper, updater, titles, _ = self.run_main(webhook=webhook)
                self.assertEqual(status, 0)
                upper.assert_called_once_with(CWD, ["web"])
                updater.assert_called_once_with(CWD)
                self.assertFalse(os.path.exists(self.path))
                self.assertEqual(
                    titles,
                    ["Pending restart retried and succeeded (app)"] if webhook else [],
                )

    def test_retry_failure_keeps_marker_notifies_and_stops(self):
        write_pending_restart(CWD, ["web"])
        before = Path(self.path).read_bytes()
        status, upper, updater, titles, _ = self.run_main(up=False)
        self.assertEqual(status, 1)
        upper.assert_called_once_with(CWD, ["web"])
        updater.assert_not_called()
        self.assertEqual(Path(self.path).read_bytes(), before)
        self.assertEqual(titles, ["Pending restart retried but FAILED (app)"])

    def test_marker_of_non_restartable_project_is_ignored(self):
        write_pending_restart(CWD, ["web"])
        before = Path(self.path).read_bytes()
        status, upper, updater, titles, _ = self.run_main(restartable=False)
        self.assertEqual(status, 0)
        upper.assert_not_called()
        updater.assert_called_once_with(CWD)
        self.assertEqual(Path(self.path).read_bytes(), before)
        self.assertEqual(titles, [])

    def test_invalid_marker_fails_without_restart_or_change(self):
        for content, reason in INVALID_MARKERS:
            with self.subTest(content=content):
                self.write_marker(content)
                status, upper, updater, titles, out = self.run_main()
                self.assertEqual(status, 1)
                upper.assert_not_called()
                updater.assert_not_called()
                self.assertEqual(
                    out,
                    f"[ERROR] Invalid pending restart file {self.path}: {reason}\n",
                )
                self.assertEqual(Path(self.path).read_bytes(), content)
                self.assertEqual(titles, [])

    def test_marker_write_failure_warns_and_still_restarts(self):
        with mock.patch(
            "src.__main__.write_pending_restart", side_effect=OSError("disk")
        ):
            status, upper, _, _, out = self.run_main(update=UPDATES)
        self.assertEqual(status, 0)
        upper.assert_called_once_with(CWD, ["web", "db"])
        self.assertIn(
            f"[WARN] Failed to record pending restart in {self.path}: disk; "
            "a failed restart will not be retried\n",
            out,
        )

    def test_marker_removal_failure_warns_and_keeps_status_and_notification(self):
        warning = f"[WARN] Failed to remove pending restart file {self.path}: busy\n"
        write_pending_restart(CWD, ["web"])
        with mock.patch(
            "src.__main__.clear_pending_restart", side_effect=OSError("busy")
        ):
            status, _, _, titles, out = self.run_main()
        self.assertEqual(status, 0)
        self.assertEqual(titles, ["Pending restart retried and succeeded (app)"])
        self.assertIn(warning, out)
        os.remove(self.path)
        with mock.patch(
            "src.__main__.clear_pending_restart", side_effect=OSError("busy")
        ):
            status, _, _, titles, out = self.run_main(update=UPDATES)
        self.assertEqual(status, 0)
        self.assertEqual(titles, ["Docker image updated and restarted (app)"])
        self.assertIn(warning, out)


if __name__ == "__main__":
    unittest.main()
