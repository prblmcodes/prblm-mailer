"""Add the cron job that runs `send_scheduled` for this site, once per site:

    python manage.py setup_cron            add it (safe to run again)
    python manage.py setup_cron --status   show it, and when it last ran
    python manage.py setup_cron --print    only show the line, to add by hand
    python manage.py setup_cron --remove   take it out again

Cron starts commands with almost none of your shell's environment. A site configured by
environment variables could then run against the wrong database, or none, so the job is
tried in a cron-like environment before it is added.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from prblm_mailer.models import SchedulerState
from prblm_mailer.scheduler import environment

MARKER = "# prblm-mailer:"
EVERY = "*/5 * * * *"
DOCS = "https://github.com/prblmcodes/prblm-mailer/blob/main/docs/campaigns.md#set-up-the-scheduler"


def project_dir():
    script = os.path.abspath(sys.argv[0])
    if os.path.basename(script) != "manage.py" or not os.path.exists(script):
        raise CommandError("Run this through your site's own manage.py.")
    return logical(os.path.dirname(script))


def logical(path):
    """Prefer the path the shell shows (`/srv/site/current`) over the folder a link points
    at, or the job would keep running an old release after the next deploy."""
    real, shown = os.getcwd(), os.environ.get("PWD", "")
    if shown and shown != real and os.path.isdir(shown) and os.path.samefile(shown, real):
        if path == real or path.startswith(real + os.sep):
            return shown + path[len(real):]
    return path


def job_command(folder, env_file=None, check=False):
    q = shlex.quote
    parts = [f"cd {q(folder)}"]
    if env_file:
        parts.append(f"set -a && . {q(env_file)} && set +a")
    module = os.environ.get("DJANGO_SETTINGS_MODULE", "")
    prefix = f"DJANGO_SETTINGS_MODULE={q(module)} " if module else ""
    parts.append(f"{prefix}{q(logical(sys.executable))} manage.py send_scheduled"
                 + (" --check" if check else ""))
    return " && ".join(parts)


def cron_line(folder, env_file=None):
    # Cron reads a bare % as a newline.
    return f"{EVERY}  {job_command(folder, env_file)}  {MARKER} {folder}".replace("%", r"\%")


def crontab(*args, text=None):
    return subprocess.run(["crontab", *args], input=text, capture_output=True, text=True,
                          env={**os.environ, "LC_ALL": "C"})


def read_crontab():
    if not shutil.which("crontab"):
        raise CommandError(
            "This machine has no cron, which is normal for containers and managed platforms. "
            "Nothing was changed.\nRun this every 5 minutes with your platform's scheduler "
            f"instead:\n\n    python manage.py send_scheduled\n\nHow, for each kind of hosting: {DOCS}")
    result = crontab("-l")
    if result.returncode == 0:
        return result.stdout
    # Every cron says "none yet" with an error code. Anything else must not be mistaken for
    # an empty crontab: writing would then wipe the jobs we couldn't read.
    if "no crontab" in result.stderr.lower():
        return ""
    raise CommandError(f"Couldn't read the crontab, so nothing was changed: {result.stderr.strip()}")


def write_crontab(lines):
    result = crontab("-", text="".join(f"{line}\n" for line in lines))
    if result.returncode:
        raise CommandError(f"Couldn't save the crontab: {result.stderr.strip()}")


class Command(BaseCommand):
    help = "Add, show or remove the cron job that sends scheduled newsletters and campaigns."

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--status", action="store_true", help="Show the job and its last run.")
        action.add_argument("--print", action="store_true", dest="print_only",
                            help="Only show the line, to add by hand.")
        action.add_argument("--remove", action="store_true", help="Remove this site's job.")
        parser.add_argument("--env-file", help="A shell-style file of environment variables "
                                               "to load before each run.")

    def handle(self, *args, **options):
        folder = project_dir()
        env_file = options["env_file"]
        if env_file:
            env_file = logical(os.path.abspath(env_file))
            if not os.path.isfile(env_file):
                raise CommandError(f"There is no file at {env_file}.")
        line = cron_line(folder, env_file)
        if options["print_only"]:
            self.stdout.write(line)
            return

        lines = read_crontab().splitlines()
        marker = f"{MARKER} {folder}".replace("%", r"\%")
        ours = [entry for entry in lines if entry.endswith(marker)]
        by_hand = [entry for entry in lines
                   if entry not in ours and not entry.lstrip().startswith("#")
                   and "send_scheduled" in entry and folder in entry]

        if options["status"]:
            return self.show_status(ours + by_hand)
        if options["remove"]:
            return self.remove(lines, ours, by_hand)
        if by_hand:
            self.stdout.write("This site already has a job that was added by hand, so nothing "
                              f"was changed:\n\n    {by_hand[0]}")
            return
        details = self.try_like_cron(folder, env_file)
        if ours == [line]:
            self.stdout.write("Already set up; nothing to change.")
        else:
            write_crontab([entry for entry in lines if entry not in ours] + [line])
            self.stdout.write(self.style.SUCCESS("Added. It runs every 5 minutes:"))
            self.stdout.write(f"\n    {line}\n")
        self.stdout.write(f"It uses the database “{details['database']}” and the "
                          f"“{details['delivery']}” delivery mode.")
        self.stdout.write("In a few minutes, check that it has run: python manage.py setup_cron --status")

    def try_like_cron(self, folder, env_file):
        keep = {key: os.environ[key] for key in ("HOME", "LOGNAME", "USER") if key in os.environ}
        try:
            result = subprocess.run(
                ["/bin/sh", "-c", job_command(folder, env_file, check=True)], timeout=120,
                env={**keep, "PATH": "/usr/bin:/bin", "SHELL": "/bin/sh"},
                capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            raise CommandError("Nothing was added: a test run took longer than two minutes.")
        advice = ("\n\nCron doesn't see variables set in your shell, service or container. If "
                  "yours are in a file, add --env-file /path/to/file. "
                  f"More: {DOCS}")
        if result.returncode:
            last = (result.stderr.strip().splitlines() or ["no error was shown"])[-1]
            raise CommandError(f"Nothing was added: the job fails when started the way cron "
                               f"starts it.\n\n    {last}{advice}")
        try:
            found = json.loads(result.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            raise CommandError("Nothing was added: the test run gave an answer this command "
                               f"couldn't read.{advice}")
        # With an env file, that file is the truth; this shell may well lack it.
        if not env_file and found != environment():
            wrong = ", ".join(key.replace("_", " ") for key, value in environment().items()
                              if found.get(key) != value)
            raise CommandError("Nothing was added: under cron this site gets different "
                               f"settings ({wrong}).{advice}")
        return found

    def show_status(self, entries):
        if entries:
            self.stdout.write("Set up:\n")
            for entry in entries:
                self.stdout.write(f"    {entry}")
        else:
            self.stdout.write("No cron job for this site in this user's crontab.")
        last = SchedulerState.objects.filter(pk=1).values_list("last_run_at", flat=True).first()
        if last:
            local = timezone.localtime(last) if settings.USE_TZ else last
            minutes = int((timezone.now() - last).total_seconds() // 60)
            self.stdout.write(f"Last run: {local:%d %b %Y, %H:%M} ({minutes} minutes ago).")
        else:
            self.stdout.write("It has never run.")

    def remove(self, lines, ours, by_hand):
        if ours:
            write_crontab([entry for entry in lines if entry not in ours])
            self.stdout.write(self.style.SUCCESS("Removed. Scheduled emails no longer go out."))
        elif by_hand:
            self.stdout.write("This site's job was added by hand, so remove it with "
                              f"`crontab -e`:\n\n    {by_hand[0]}")
        else:
            self.stdout.write("There was no job to remove.")
