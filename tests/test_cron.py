"""`setup_cron`, against a stand-in crontab: these tests never touch the real one."""
import json
import os
import subprocess
import sys
import tempfile
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from prblm_mailer.management.commands import setup_cron
from prblm_mailer.scheduler import environment

OTHER = "0 3 * * *  /usr/bin/backup --all"


class SetupCronTests(TestCase):
    def setUp(self):
        self.folder = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(lambda: (os.remove(self.script), os.rmdir(self.folder)))
        self.script = os.path.join(self.folder, "manage.py")
        open(self.script, "w").close()
        self.table = OTHER + "\n"
        self.read_error = None
        self.answer = (0, json.dumps(environment()), "")
        for patch in (
            mock.patch.object(sys, "argv", [self.script]),
            mock.patch.object(setup_cron.shutil, "which", lambda name: "/usr/bin/crontab"),
            mock.patch.object(setup_cron, "crontab", self.crontab),
            mock.patch.object(setup_cron.subprocess, "run", self.shell),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def crontab(self, *args, text=None):
        if args == ("-",):
            self.table = text
        elif self.read_error:
            return subprocess.CompletedProcess(args, 1, "", self.read_error)
        return subprocess.CompletedProcess(args, 0, self.table, "")

    def shell(self, args, **kwargs):
        self.tried, self.tried_env = args[-1], kwargs["env"]
        return subprocess.CompletedProcess(args, *self.answer)

    def run_command(self, *args):
        out = StringIO()
        call_command("setup_cron", *args, stdout=out)
        return out.getvalue()

    def test_adds_one_job_and_keeps_the_others(self):
        self.run_command()
        self.assertIn("Already set up", self.run_command())
        lines = self.table.splitlines()
        self.assertEqual((len(lines), lines[0]), (2, OTHER))
        self.assertTrue(lines[1].startswith(f"*/5 * * * *  cd {self.folder} && "))
        self.assertIn("manage.py send_scheduled", lines[1])

    def test_the_trial_run_sends_nothing_and_has_no_shell_variables(self):
        with mock.patch.dict(os.environ, {"SECRET_THING": "x"}):
            self.run_command()
        self.assertTrue(self.tried.endswith("send_scheduled --check"))
        self.assertNotIn("SECRET_THING", self.tried_env)
        self.assertNotIn("SECRET_THING", self.table)

    def test_nothing_is_added_when_the_job_would_fail_or_differ(self):
        for answer in ((1, "", "KeyError: 'DATABASE_URL'"),
                       (0, json.dumps({**environment(), "database": "other"}), "")):
            self.answer = answer
            with self.assertRaisesMessage(CommandError, "Nothing was added"):
                self.run_command()
        self.assertEqual(self.table, OTHER + "\n")

    def test_unreadable_crontab_is_never_overwritten(self):
        self.read_error = "crontab: permission denied"
        with self.assertRaisesMessage(CommandError, "nothing was changed"):
            self.run_command()
        self.read_error = "no crontab for someone"
        self.run_command()
        self.assertEqual(len(self.table.splitlines()), 1)

    def test_status_print_and_remove(self):
        self.assertIn("No cron job", self.run_command("--status"))
        self.assertIn("send_scheduled", self.run_command("--print"))
        self.assertEqual(self.table, OTHER + "\n")
        self.run_command()
        self.assertIn(self.folder, self.run_command("--status"))
        self.run_command("--remove")
        self.assertEqual(self.table, OTHER + "\n")

    def test_a_job_added_by_hand_is_left_alone(self):
        self.table = f"*/5 * * * * cd {self.folder} && python manage.py send_scheduled\n"
        before = self.table
        self.assertIn("added by hand", self.run_command())
        self.assertIn("crontab -e", self.run_command("--remove"))
        self.assertEqual(self.table, before)

    def test_without_cron_it_says_what_to_run_instead(self):
        with mock.patch.object(setup_cron.shutil, "which", lambda name: None):
            with self.assertRaisesMessage(CommandError, "no cron"):
                self.run_command()

    def test_check_sends_nothing(self):
        out = StringIO()
        with mock.patch("prblm_mailer.scheduler.run") as run:
            call_command("send_scheduled", "--check", stdout=out)
        run.assert_not_called()
        self.assertEqual(json.loads(out.getvalue()), environment())
