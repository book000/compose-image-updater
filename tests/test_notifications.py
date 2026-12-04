import contextlib
import io
import unittest
from unittest import mock

import requests

from src import send_to_discord
from src.__main__ import notify

WEBHOOK = "https://example.invalid/hook"


def response(status_code: int, text: str = ""):
    return mock.Mock(status_code=status_code, text=text)


class SendToDiscordTest(unittest.TestCase):
    def send(self, post, *args):
        out = io.StringIO()
        with (
            mock.patch("src.requests.post", post),
            mock.patch("src.time.sleep"),
            contextlib.redirect_stdout(out),
        ):
            send_to_discord(WEBHOOK, *args)
        return out.getvalue()

    def test_posts_content_only_without_embed(self):
        post = mock.Mock(return_value=response(204))
        self.send(post, "hello")
        post.assert_called_once_with(
            WEBHOOK,
            headers={"Content-Type": "application/json", "User-Agent": "Bot"},
            json={"content": "hello"},
            timeout=10,
        )

    def test_posts_embed_when_given(self):
        post = mock.Mock(return_value=response(204))
        self.send(post, "", {"title": "t"})
        self.assertEqual(
            post.call_args.kwargs["json"], {"content": "", "embeds": [{"title": "t"}]}
        )

    def test_success_is_logged_with_status_code(self):
        out = self.send(mock.Mock(return_value=response(204)), "hello")
        self.assertEqual(out, "[INFO] Discord notification sent (HTTP 204)\n")

    def test_error_status_is_logged_with_truncated_body_and_not_raised(self):
        out = self.send(mock.Mock(return_value=response(500, "x" * 300)), "hello")
        self.assertEqual(
            out, f"[ERROR] Discord webhook returned HTTP 500: {'x' * 200}\n"
        )

    def test_request_failure_is_logged_without_the_webhook_url(self):
        post = mock.Mock(side_effect=requests.ConnectionError(f"failed for {WEBHOOK}"))
        out = self.send(post, "hello")
        self.assertEqual(
            out, "[ERROR] Failed to send Discord notification: ConnectionError\n"
        )


class NotifyTest(unittest.TestCase):
    def embed_for(self, status, error_log_count=0, title=None):
        with (
            mock.patch.dict("os.environ", {"CIU_DISCORD_WEBHOOK_URL": WEBHOOK}),
            mock.patch(
                "src.__main__.os.uname", return_value=("Linux", "host", "", "", "")
            ),
            mock.patch("src.__main__.send_to_discord") as send,
        ):
            notify(
                "/projects/app/",
                status,
                error_log_count,
                ["web", "my svc"],
                {"app": {"prev": "v1 (aaa)", "current": "v2 (bbb)"}},
                title,
            )
        send.assert_called_once()
        self.assertEqual(send.call_args.args[:2], (WEBHOOK, ""))
        return send.call_args.args[2]

    def test_without_webhook_nothing_is_sent(self):
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            mock.patch("src.__main__.send_to_discord") as send,
        ):
            notify("/projects/app", "SUCCESS", 0, ["web"], {})
        send.assert_not_called()

    def test_success_reports_error_count_only_when_there_are_errors(self):
        clean = self.embed_for("SUCCESS")
        noisy = self.embed_for("SUCCESS", 3)
        self.assertEqual(clean["title"], "Docker image updated and restarted (app)")
        self.assertEqual(clean["description"], "Target directory: /projects/app/")
        self.assertEqual(noisy["title"], clean["title"])
        self.assertEqual(
            noisy["description"],
            "But after restarted found error: 3\nTarget directory: /projects/app/",
        )

    def test_failed_restart_asks_for_manual_check(self):
        embed = self.embed_for("FAILED (UP)")
        self.assertEqual(
            embed["title"], "Docker image updated but FAILED to restart (app)"
        )
        self.assertTrue(
            embed["description"].startswith("Please check the project manually")
        )
        self.assertTrue(
            embed["description"].endswith("Target directory: /projects/app/")
        )

    def test_not_restartable_shows_the_scoped_apply_command(self):
        embed = self.embed_for("NOT-RESTARTABLE")
        self.assertEqual(embed["title"], "Docker image updated (app)")
        self.assertEqual(
            embed["description"],
            "Please apply the update with "
            "`docker compose up --no-deps --pull never -d web 'my svc'`.\n"
            "Target directory: /projects/app/",
        )

    def test_each_outcome_has_its_own_colour(self):
        colours = [
            self.embed_for("SUCCESS")["color"],
            self.embed_for("SUCCESS", 3)["color"],
            self.embed_for("FAILED (UP)")["color"],
            self.embed_for("NOT-RESTARTABLE")["color"],
        ]
        self.assertEqual(len(set(colours)), 4)

    def test_embed_lists_each_image_and_the_host(self):
        embed = self.embed_for("SUCCESS")
        self.assertEqual(
            embed["fields"],
            [
                {
                    "name": "app",
                    "value": "prev: v1 (aaa)\ncurrent: v2 (bbb)",
                    "inline": True,
                }
            ],
        )
        self.assertEqual(embed["footer"], {"text": "Hostname: host"})

    def test_custom_title_replaces_the_default(self):
        embed = self.embed_for("SUCCESS", title="Custom (%s)")
        self.assertEqual(embed["title"], "Custom (app)")


if __name__ == "__main__":
    unittest.main()
