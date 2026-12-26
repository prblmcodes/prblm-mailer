"""Send every newsletter and campaign email that is due. Run it from cron, which
`setup_cron` can arrange:

    */5 * * * *  cd /path/to/site && /path/to/venv/bin/python manage.py send_scheduled

Safe to run as often as you like: overlapping runs step aside, and nobody can be sent
the same email twice.
"""
import json

from django.core.management.base import BaseCommand

from prblm_mailer import scheduler
from prblm_mailer.models import SchedulerState


class Command(BaseCommand):
    help = "Send scheduled newsletters and campaign emails that are due."

    def add_arguments(self, parser):
        parser.add_argument("--check", action="store_true",
                            help="Send nothing; show which database and delivery mode it would use.")

    def handle(self, *args, **options):
        if options["check"]:
            SchedulerState.objects.exists()  # fails here if the database isn't usable
            self.stdout.write(json.dumps(scheduler.environment()))
            return
        if not scheduler.run():
            self.stdout.write("Another run is still busy; leaving it to finish.")
