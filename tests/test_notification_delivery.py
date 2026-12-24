#!/usr/bin/env python3
"""Exercise notification delivery without contacting external services."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from email.parser import HeaderParser
import io
import os
from pathlib import Path
import smtplib
import socket
import ssl
import subprocess
import tempfile
import unittest

if __package__:
    from . import smtp_sink
else:
    import smtp_sink


REPO_ROOT = Path(__file__).resolve().parents[1]
SMTP_TO = "secret-recipient@example.invalid"
SMTP_PASSWORD = "smtp-password-must-not-leak"
TELEGRAM_TOKEN = "123456789:telegram-token-must-not-leak"
TELEGRAM_CHAT_ID = "@notification_selftest"


def write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o700)


def notification_environment(root: Path) -> dict[str, str]:
    write_executable(root / "timeout", 'test "$*" = "-k 5 45 msmtp -t" || exit 98\nshift 3\nexec "$@"\n')
    write_executable(root / "msmtp", 'cat > "$MESSAGE_FILE"\nprintf "%s" "$MAIL_STDERR" >&2\nexit "$MAIL_EXIT"\n')
    write_executable(root / "curl", r"""
printf '%s\n' "$@" > "$CURL_ARGS_FILE"
case " $* " in *" --fail "*) ;; *) printf '%s' "${RETRY_BODY:-}" ;; esac
printf '%b\nHTTP_STATUS=%s\n' "$CURL_BODY" "$CURL_STATUS"
exit "$CURL_EXIT"
""")
    (root / "tmp").mkdir()
    return {
        "PATH": f"{root}:{os.environ['PATH']}",
        "TMPDIR": str(root / "tmp"),
        "RESTIC_LOG_DIR": str(root / "logs"),
        "FLY_APP_NAME": "notification-test-app",
        "SMTP_HOST": "smtp.example.invalid",
        "SMTP_USERNAME": "smtp-user@example.invalid",
        "SMTP_PASSWORD": SMTP_PASSWORD,
        "SMTP_TO": SMTP_TO,
        "TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN,
        "TELEGRAM_CHAT_ID": TELEGRAM_CHAT_ID,
        "MESSAGE_FILE": str(root / "message"),
        "MAIL_EXIT": "0",
        "MAIL_STDERR": "",
        "CURL_ARGS_FILE": str(root / "curl-args"),
        "CURL_BODY": '{"ok":true}',
        "CURL_EXIT": "0",
        "CURL_STATUS": "200",
    }


class NotificationDeliveryTest(unittest.TestCase):
    def run_notify_test(self, expected: int, **settings: str | None) -> str:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment = {k: v for k, v in (notification_environment(root) | settings).items() if v is not None}
            result = subprocess.run(
                ["bash", "scripts/container/restic.sh", "notify-test"],
                cwd=REPO_ROOT, env=environment, capture_output=True, text=True, timeout=15,
            )
            output = result.stderr + result.stdout
            logs = "".join(path.read_text(encoding="utf-8") for path in (root / "logs").glob("*.log"))
            for key, value in environment.items():
                if value and key.startswith(("SMTP_", "TELEGRAM_")):
                    self.assertFalse(value in output or value in logs, f"{key} leaked")
            self.assertEqual(result.returncode, expected)
            self.assertFalse(any((root / "tmp").iterdir()), "notification left scratch files")
            mail, curl = root / "message", root / "curl-args"
            if expected == 2:
                self.assertFalse(mail.exists() or curl.exists(), "delivery started before validation")
                return output

            subject = "[notification-test-app] Notification test"
            msg = HeaderParser().parsestr(mail.read_text(encoding="utf-8"))
            self.assertEqual(msg.get_all("Subject"), [subject])
            self.assertEqual(msg.get_all("To"), [SMTP_TO])
            self.assertEqual(msg.get_payload().strip(), "Notification test")
            curl_args = curl.read_text(encoding="utf-8").splitlines()
            self.assertIn(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", curl_args)
            for flag, value in (("--retry", "2"), ("--retry-max-time", "20"), ("-m", "10")):
                self.assertIn((flag, value), zip(curl_args, curl_args[1:]))
            for field in (f"chat_id={TELEGRAM_CHAT_ID}", f"text={subject}", "disable_web_page_preview=true"):
                self.assertIn(("--data-urlencode", field), zip(curl_args, curl_args[1:]))
            self.assertEqual("Notification test passed" in output, expected == 0)
            self.assertEqual("Notification test failed" in output, expected == 1)
            return output

    def test_notify_test_delivers_both_channels_and_cleans_scratch_files(self) -> None:
        output = self.run_notify_test(0, RETRY_BODY='{"ok":false}', CURL_BODY='{"result":{},"ok":true}')
        self.assertIn("Alert email sent", output)
        self.assertIn("Telegram notification sent", output)

    def test_each_required_setting_is_checked_before_delivery(self) -> None:
        for key in ("SMTP_HOST", "SMTP_TO", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            for value in ("", None):
                with self.subTest(missing=key, unset=value is None):
                    output = self.run_notify_test(2, **{key: value})
                    self.assertIn(key, output)
                    self.assertIn("not configured" if key.startswith("SMTP_") else "must be set together", output)

    def test_missing_channels_are_reported_together(self) -> None:
        for mail_to in (SMTP_TO, ""):
            with self.subTest(mail_configured=bool(mail_to)):
                output = self.run_notify_test(2, SMTP_TO=mail_to, TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
                self.assertEqual("SMTP_TO is not configured" in output, not mail_to)
                self.assertIn("must both be configured", output)

    def test_invalid_headers_stop_both_deliveries(self) -> None:
        for key, value in (("SMTP_TO", SMTP_TO + "\nCc: extra"), ("FLY_APP_NAME", "app\rBcc: extra")):
            self.assertIn("Invalid mail header", self.run_notify_test(2, **{key: value}))

    def test_malformed_telegram_credentials_fail_before_delivery(self) -> None:
        for key, value in (("TELEGRAM_BOT_TOKEN", "123456:"), ("TELEGRAM_CHAT_ID", "@invalid-id")):
            with self.subTest(invalid=key):
                self.assertIn(f"{key} has an invalid format", self.run_notify_test(2, **{key: value}))

    def test_mail_failure_fails_the_command_and_redacts_secrets(self) -> None:
        for code in (47, 124):
            with self.subTest(exit_code=code):
                output = self.run_notify_test(
                    1, MAIL_EXIT=str(code), MAIL_STDERR=f"private relay diagnostic {SMTP_PASSWORD} for {SMTP_TO}\n",
                )
                self.assertIn(f"Alert email failed (exit {code})", output)
                self.assertNotIn("private relay diagnostic", output)
                self.assertNotIn("Alert email sent", output)
                self.assertIn("Telegram notification sent", output)

    def assert_telegram_failure(self, reason: str, **settings: str) -> None:
        output = self.run_notify_test(1, **settings)
        self.assertIn("Alert email sent", output)
        self.assertIn(f"Telegram notification failed ({reason})", output)
        self.assertNotIn("Telegram notification sent", output)

    def test_transport_errors_override_the_response_and_hide_diagnostics(self) -> None:
        self.assert_telegram_failure("curl exit 28", CURL_EXIT="28")
        self.assert_telegram_failure("curl exit 7", CURL_EXIT="7", CURL_STATUS="000", CURL_BODY=TELEGRAM_TOKEN)
        self.assert_telegram_failure("no HTTP response", CURL_STATUS="000")

    def test_telegram_response_limit_is_independent_of_log_size(self) -> None:
        body = '{"ok":true}'.rjust(65536)
        for valid in ('{"result":"' + 'x' * 100 + '","ok":true}', body):
            self.run_notify_test(0, CURL_BODY=valid, RESTIC_LOG_MAX_BYTES="64")
        for invalid in ("x" + body[-128:], " " + body, r'{"ok":tr\000ue}', r'{"ok":true}\036', r'{"ok":true}\037'):
            self.assert_telegram_failure("HTTP 200", CURL_BODY=invalid, RESTIC_LOG_MAX_BYTES="64")

    def test_telegram_rejection_fails_the_command_and_redacts_secrets(self) -> None:
        body = f'{{"ok":false,"description":"rejected {TELEGRAM_TOKEN} for {TELEGRAM_CHAT_ID}"}}'
        self.assert_telegram_failure("HTTP 500", CURL_STATUS="500", CURL_BODY=body)
        self.assert_telegram_failure("HTTP 500", CURL_STATUS="500")
        self.assert_telegram_failure("HTTP 429", CURL_EXIT="22", CURL_STATUS="429", CURL_BODY="")
        self.assert_telegram_failure("curl exit 22", CURL_EXIT="22")

    def test_only_one_top_level_boolean_can_confirm_delivery(self) -> None:
        for body in ('{"ok":false,"result":{"ok":true}}', '{"ok":true,', '{"ok":true,"ok":false}',
                     '{"ok":1}', '{"ok":"true"}', '{"ok":true} extra', ''):
            self.assert_telegram_failure("HTTP 200", CURL_BODY=body)


class SmtpSinkBindingTest(unittest.TestCase):
    def test_the_test_sink_binds_to_loopback_by_default(self) -> None:
        self.assertEqual(smtp_sink.parse_args("--cert cert --key key --out message --ready port".split()).bind, "127.0.0.1")
        self.assertEqual(smtp_sink.create_tls_context().minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_only_the_first_valid_message_over_starttls_is_saved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cert, key, output = root / "cert.pem", root / "key.pem", root / "message"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-keyout", key, "-out", cert, "-subj", "/CN=localhost",
                "-addext", "subjectAltName=IP:127.0.0.1",
            ], capture_output=True, check=True, timeout=10)
            server_tls = smtp_sink.create_tls_context()
            server_tls.load_cert_chain(cert, key)
            client_tls = ssl.create_default_context(cafile=cert)
            with socket.create_server(("127.0.0.1", 0)) as server, ThreadPoolExecutor(1) as pool:
                server.settimeout(5)
                delivery = pool.submit(smtp_sink.serve, server, server_tls, output)
                with smtplib.SMTP(*server.getsockname(), local_hostname="localhost", timeout=5) as client:
                    self.check_delivery(client, client_tls, output)
                delivery.result(timeout=5)
            expected = "To: other@example.com, ops@example.com\nSubject: alert\n\n.first\n"
            self.assertEqual(output.read_text(encoding="utf-8"), expected)

    def check_delivery(self, client: smtplib.SMTP, context: ssl.SSLContext, output: Path) -> None:
        client.ehlo()
        self.assertTrue(client.has_extn("starttls"))
        self.assertFalse(client.has_extn("auth"))
        for command in ("AUTH PLAIN", "MAIL FROM:<from@example.com>", "RCPT TO:<ops@example.com>", "DATA"):
            self.assertEqual(client.docmd(command)[0], 530)
        self.assertFalse(output.exists())
        client.starttls(context=context)
        client.ehlo()
        self.assertFalse(client.has_extn("starttls"))
        self.assertTrue(client.has_extn("auth"))
        for command in ("STARTTLS", "DATA"):
            self.assertEqual(client.docmd(command)[0], 503)
        self.assertEqual(client.mail("from@example.com")[0], 530)
        self.assertEqual(client.docmd("AUTH PLAIN")[0], 334)
        self.assertEqual(client.docmd("invalid")[0], 535)
        with self.assertRaises(smtplib.SMTPAuthenticationError):
            client.login("other", "secret")
        self.assertEqual(client.mail("from@example.com")[0], 530)
        self.assertFalse(output.exists())
        client.login("user", "secret")
        self.assertEqual(client.docmd("AUTH PLAIN")[0], 503)
        self.assertEqual(client.mail("from@example.com")[0], 250)
        self.assertEqual(client.rset()[0], 250)
        self.assertEqual(client.rcpt("ops@example.com")[0], 503)
        address, other = "ops@example.com", "other@example.com"
        message = f"To: {address}\r\nSubject: alert\r\n\r\n.first"
        repeated = message.replace(address, f"{address}, {address}")
        for envelope, invalid in (
            (address, "missing headers"), (address, message.replace(address, other)),
            (address, message.replace("alert", "")), (address, message.replace(".first", "")),
            (address, message.replace("alert", "alert\r\nSubject: second")),
            ([address, address], message), (address, f"To: {address}\r\n{message}"),
            (address, repeated), ([address, address], repeated),
            ([address, other], f"To: {other}\r\n{message}"),
        ):
            with self.assertRaises(smtplib.SMTPDataError) as error:
                client.sendmail("from@example.com", envelope, invalid)
            self.assertEqual(error.exception.smtp_code, 554)
            self.assertFalse(output.exists())
        valid = message.replace(address, f"{other}, {address}")
        self.assertEqual(client.sendmail("from@example.com", [address, other], valid), {})
        for command in ("MAIL FROM:<from@example.com>", "RCPT TO:<ops@example.com>", "DATA"):
            self.assertEqual(client.docmd(command)[0], 503)

    def test_message_terminator_and_exact_limits_are_accepted(self) -> None:
        self.assertEqual(smtp_sink.read_message(io.BytesIO(b".\r\n")), "")

        line = b"x" * (smtp_sink.MAX_LINE_BYTES - 2) + b"\r\n"
        count = smtp_sink.MAX_MESSAGE_BYTES // len(line)
        message = smtp_sink.read_message(io.BytesIO(line * count + b".\r\n"))
        self.assertEqual(message, "\n".join([line[:-2].decode()] * count))

    def test_incomplete_lines_are_rejected(self) -> None:
        for reader in (io.BytesIO(b""), io.BytesIO(b"x")):
            with self.subTest(reader=reader.getvalue()), self.assertRaises(EOFError):
                smtp_sink.read_message(reader)

    def test_message_limits_reject_oversized_data(self) -> None:
        line = b"x" * 1024 + b"\r\n"
        cases = (
            (b"x" * (smtp_sink.MAX_LINE_BYTES + 1) + b"\r\n.\r\n", "line exceeds"),
            (line * (smtp_sink.MAX_MESSAGE_BYTES // len(line) + 1) + b".\r\n", "message exceeds"),
            (b"x\r\n" * (smtp_sink.MAX_MESSAGE_LINES + 1) + b".\r\n", "too many lines"),
        )
        for payload, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                smtp_sink.read_message(io.BytesIO(payload))


if __name__ == "__main__":
    unittest.main()
