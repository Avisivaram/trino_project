import email
import socket
import threading
import time
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase, override_settings

from . import notifications, runner, transfer
from .models import System, TableName, TableRun
from .test_scheduler import make_table


def wait_for(run, statuses, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run.refresh_from_db()
        if run.status in statuses and (run.mail_result or run.status not in ("completed", "failed")):
            return run
        time.sleep(0.02)
    raise AssertionError(f"run stayed {run.status!r} (mail_result={run.mail_result!r})")


class SMTPSink:
    """A minimal SMTP server that records what it is sent."""

    def __init__(self):
        self.messages = []  # (mail_from, [rcpts], raw bytes)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.sock.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        f = conn.makefile("rwb")

        def send(text):
            f.write(text.encode() + b"\r\n")
            f.flush()

        send("220 sink ready")
        mail_from, rcpts = None, []
        while True:
            line = f.readline()
            if not line:
                break
            cmd = line.decode().strip()
            verb = cmd[:4].upper()
            if verb in ("EHLO", "HELO"):
                send("250 sink")
            elif verb == "MAIL":
                mail_from, rcpts = cmd.split(":", 1)[1].strip("<> "), []
                send("250 ok")
            elif verb == "RCPT":
                rcpts.append(cmd.split(":", 1)[1].strip("<> "))
                send("250 ok")
            elif verb == "DATA":
                send("354 go")
                data = b""
                while True:
                    chunk = f.readline()
                    if chunk in (b".\r\n", b""):
                        break
                    data += chunk
                self.messages.append((mail_from, rcpts, data))
                send("250 queued")
            elif verb == "QUIT":
                send("221 bye")
                break
            else:
                send("250 ok")
        conn.close()


def finished_run(status, **table_kw):
    table = make_table(**table_kw)
    run = TableRun.objects.create(table_name=table, status=status, success_status="Success")
    run.end_datetime = run.start_datetime
    run.save()
    return run


class BuildMessageTests(TestCase):
    def test_completed_mails_to_and_cc(self):
        run = finished_run("completed", mail_to="a@x.com; b@x.com", mail_cc="c@x.com", error_mail_to="err@x.com")
        msg = notifications.build_message(run)
        self.assertEqual(msg.to, ["a@x.com", "b@x.com"])
        self.assertEqual(msg.cc, ["c@x.com"])
        self.assertIn("completed", msg.subject)
        self.assertIn("sys / t", msg.subject)
        self.assertIn("src.s", msg.body)
        self.assertNotIn("err@x.com", msg.to + msg.cc)

    def test_failed_mails_only_the_error_address_with_the_error_text(self):
        run = finished_run("failed", mail_to="a@x.com", mail_cc="c@x.com", error_mail_to="err@x.com")
        run.success_status = "ValueError: boom"
        run.save()
        msg = notifications.build_message(run)
        self.assertEqual((msg.to, msg.cc), (["err@x.com"], []))
        self.assertIn("FAILED", msg.subject)
        self.assertIn("ValueError: boom", msg.body)

    def test_nothing_for_stopped_or_without_recipients(self):
        self.assertIsNone(notifications.build_message(finished_run("stopped", mail_to="a@x.com")))
        self.assertIsNone(notifications.build_message(finished_run("completed", name="n2")))
        self.assertIsNone(notifications.build_message(finished_run("failed", name="n3", mail_to="a@x.com")))

    def test_cc_only_is_still_sent(self):
        msg = notifications.build_message(finished_run("completed", mail_cc="c@x.com"))
        self.assertEqual((msg.to, msg.cc), ([], ["c@x.com"]))


@override_settings(CONDITION_RECHECK_SECONDS=0.05, DEFAULT_FROM_EMAIL="bot@example.com")
class RunMailTests(TransactionTestCase):
    """Mails sent by real runs (Django's in-memory outbox)."""

    def patch(self, **fns):
        for name, fn in fns.items():
            p = mock.patch.object(transfer, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def test_completed_run_sends_success_mail(self):
        self.patch(run_transfer=lambda t, h: None)
        run = runner.start_run(make_table(mail_to="a@x.com", mail_cc="c@x.com", error_mail_to="err@x.com"))
        run = wait_for(run, ["completed"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["a@x.com"])
        self.assertEqual(mail.outbox[0].cc, ["c@x.com"])
        self.assertEqual(mail.outbox[0].from_email, "bot@example.com")
        self.assertEqual(run.mail_result, "Sent to a@x.com (cc c@x.com)")

    def test_failed_run_sends_error_mail(self):
        def boom(table, handle):
            raise RuntimeError("destination unreachable")

        self.patch(run_transfer=boom)
        run = runner.start_run(make_table(mail_to="a@x.com", error_mail_to="err@x.com"))
        run = wait_for(run, ["failed"])
        self.assertEqual([m.to for m in mail.outbox], [["err@x.com"]])
        self.assertIn("RuntimeError: destination unreachable", mail.outbox[0].body)
        self.assertEqual(run.mail_result, "Sent to err@x.com")

    def test_condition_timeout_counts_as_an_error(self):
        self.patch(check_condition=lambda t: False)
        run = runner.start_run(make_table(conditions="x", wait_hours="0.00002", error_mail_to="err@x.com"))
        wait_for(run, ["failed"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("not met within", mail.outbox[0].body)

    def test_stopped_run_sends_nothing(self):
        inside = threading.Event()

        def slow(table, handle):
            inside.set()
            handle.stop_event.wait(5)

        self.patch(run_transfer=slow)
        table = make_table(mail_to="a@x.com", error_mail_to="err@x.com")
        run = runner.start_run(table)
        inside.wait(5)
        runner.stop_runs(table)
        time.sleep(0.4)
        run.refresh_from_db()
        self.assertEqual(run.status, "stopped")
        self.assertEqual(mail.outbox, [])
        self.assertEqual(run.mail_result, "")

    def test_no_recipients_means_no_mail(self):
        self.patch(run_transfer=lambda t, h: None)
        wait_for_run = runner.start_run(make_table())
        deadline = time.time() + 5
        while time.time() < deadline:
            wait_for_run.refresh_from_db()
            if wait_for_run.status == "completed":
                break
            time.sleep(0.02)
        time.sleep(0.2)
        self.assertEqual(mail.outbox, [])

    def test_a_mail_failure_never_breaks_the_run(self):
        self.patch(run_transfer=lambda t, h: None)
        with mock.patch("core.notifications.EmailMessage.send", side_effect=OSError("smtp down")):
            run = runner.start_run(make_table(mail_to="a@x.com"))
            run = wait_for(run, ["completed"])
        self.assertEqual(run.status, "completed")
        self.assertEqual(run.success_status, "Success")
        self.assertTrue(run.mail_result.startswith("Mail failed: OSError: smtp down"))


class RealSMTPTests(TestCase):
    """Send through Django's SMTP backend to a local sink server."""

    def setUp(self):
        self.sink = SMTPSink()
        self.addCleanup(self.sink.close)
        overrides = override_settings(
            EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
            EMAIL_HOST="127.0.0.1",
            EMAIL_PORT=self.sink.port,
            EMAIL_HOST_USER="",
            EMAIL_HOST_PASSWORD="",
            EMAIL_USE_TLS=False,
            EMAIL_USE_SSL=False,
            EMAIL_TIMEOUT=5,
            DEFAULT_FROM_EMAIL="bot@example.com",
        )
        overrides.enable()
        self.addCleanup(overrides.disable)

    def test_run_notification_reaches_the_smtp_server(self):
        run = finished_run("completed", mail_to="a@x.com", mail_cc="c@x.com")
        result = notifications.notify_run_finished(run.pk)
        self.assertEqual(result, "Sent to a@x.com (cc c@x.com)")
        self.assertEqual(len(self.sink.messages), 1)
        mail_from, rcpts, raw = self.sink.messages[0]
        self.assertEqual(mail_from, "bot@example.com")
        self.assertEqual(sorted(rcpts), ["a@x.com", "c@x.com"])  # cc is a real recipient too
        msg = email.message_from_bytes(raw)
        self.assertEqual(msg["To"], "a@x.com")
        self.assertEqual(msg["Cc"], "c@x.com")
        self.assertIn("completed", msg["Subject"])
        run.refresh_from_db()
        self.assertEqual(run.mail_result, result)

    def test_unreachable_server_is_recorded_not_raised(self):
        self.sink.close()
        run = finished_run("failed", error_mail_to="err@x.com")
        result = notifications.notify_run_finished(run.pk)
        self.assertTrue(result.startswith("Mail failed:"), result)
        run.refresh_from_db()
        self.assertEqual(run.status, "failed")

    def test_send_test_mail_command(self):
        out = StringIO()
        call_command("send_test_mail", "me@x.com", "you@x.com", stdout=out)
        self.assertIn("Sent.", out.getvalue())
        self.assertEqual(sorted(self.sink.messages[0][1]), ["me@x.com", "you@x.com"])
        self.sink.close()
        with self.assertRaises(CommandError):
            call_command("send_test_mail", "me@x.com", stdout=StringIO())
