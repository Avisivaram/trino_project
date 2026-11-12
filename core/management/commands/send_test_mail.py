from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.notifications import send_test_mail


class Command(BaseCommand):
    help = "Send a test email with the configured SMTP settings."

    def add_arguments(self, parser):
        parser.add_argument("recipients", nargs="+", help="One or more email addresses")

    def handle(self, *args, **options):
        host = settings.EMAIL_HOST or "(console backend - no EMAIL_HOST set)"
        self.stdout.write(f"Sending via {host}:{settings.EMAIL_PORT} as {settings.DEFAULT_FROM_EMAIL} ...")
        try:
            send_test_mail(options["recipients"])
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"{type(exc).__name__}: {exc}") from exc
        self.stdout.write(self.style.SUCCESS("Sent."))
