import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from notifications.jobs import campaigns, nearby_orders, reminders
from notifications.push import send_pending


class Command(BaseCommand):
    help = "Process delivery offers, reminders, approved campaigns and opted-in device alerts."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            for job in (nearby_orders, reminders, campaigns, send_pending):
                try:
                    job(timezone.now())
                except Exception:
                    if not options["loop"]:
                        raise
                    logging.getLogger(__name__).exception("Notification task failed: %s", job.__name__)
            if not options["loop"]:
                return
            close_old_connections()
            time.sleep(30)
