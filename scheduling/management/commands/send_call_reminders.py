import logging
import time

from django.core.management.base import BaseCommand
from django.db import connections

from contacts.reminders import check_lead_reminders
from messaging.reply_watch import send_due_reply_reminders
from scheduling.call_asks import send_due_call_ask_alerts
from scheduling.reminders import send_due_reminders

logger = logging.getLogger(__name__)

class Command(BaseCommand):
    help = ("Sends due call reminders (heads-up and 'time to call'). The AI worker already does this; "
            "use this when running reminders without the AI worker.")

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true", help="Keep running and check every --interval seconds.")
        parser.add_argument("--interval", type=float, default=15.0, help="Seconds between checks (default 15).")

    def _send_all(self) -> int:
        """Call reminders and reply reminders, each on its own: a failure in one must not hold up the other."""
        count = 0
        for label, check in (("Call", send_due_reminders), ("Reply", send_due_reply_reminders),
                             ("Follow-up", check_lead_reminders), ("Call request", send_due_call_ask_alerts)):
            try:
                count += check()
            except Exception as exc:
                logger.exception("%s reminder check failed: %s", label, exc)
        return count

    def handle(self, *args, **options):
        if not options["loop"]:
            count = self._send_all()
            self.stdout.write(self.style.SUCCESS(f"Sent {count} reminder(s)."))
            return
        self.stdout.write(self.style.SUCCESS(f"Call reminders running (every {options['interval']}s). Ctrl+C to stop."))
        try:
            while True:
                count = self._send_all()
                if count:
                    self.stdout.write(f"Sent {count} reminder(s).")
                connections.close_all()
                time.sleep(options["interval"])
        except KeyboardInterrupt:
            self.stdout.write("Stopped.")
