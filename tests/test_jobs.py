"""Eigene Prüfungen und vorab definierte Befehle: Konfiguration, Ausführung, Ergebnis."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import testlang  # noqa: F401
from twguard import busy, config, jobs, state
from twguard.config import Check, Command, Config


class ConfigTest(unittest.TestCase):
    def load(self, text, mode=0o600, dir_mode=0o700):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "config.toml")
            path.write_text(text)
            path.chmod(mode)
            Path(tmp).chmod(dir_mode)
            return config.load(path)

    def test_checks_and_commands(self):
        cfg = self.load('[[checks]]\nname = "Apache"\ncommand = ["/usr/sbin/apachectl", "-t"]\nfix = ["/bin/x"]\n'
                        '[[commands]]\nname = "Platz"\ncommand = ["/usr/bin/df", "-h"]\nconfirm = false\n')
        self.assertEqual(cfg.checks, [Check("Apache", ["/usr/sbin/apachectl", "-t"], ["/bin/x"])])
        self.assertEqual(cfg.commands, [Command("Platz", ["/usr/bin/df", "-h"], confirm=False)])
        self.assertEqual(cfg.jobs_error, "")

    def test_wrong_entries_are_refused(self):
        for body in ('command = ["/bin/true"]',                              # ohne Namen
                     'name = "a"',                                           # ohne Befehl
                     'name = "a"\ncommand = "/bin/true"',                    # Text statt Liste: wäre eine Shell-Zeile
                     'name = "a"\ncommand = []',
                     'name = "a"\ncommand = ["true"]',                       # ohne absoluten Pfad
                     'name = "a"\ncommand = ["/bin/true", 1]',
                     'name = "a"\ncommand = ["/bin/true"]\ntimeout = 0',
                     'name = "a"\ncommand = ["/bin/true"]\ntimeout = 9999',
                     'name = "a"\ncommand = ["/bin/true"]\nconfirm = "false"',
                     'name = "a"\ncommand = ["/bin/true"]\nshell = true',
                     f'name = "{"x" * 41}"\ncommand = ["/bin/true"]',
                     'name = "a"\ncommand = ["/bin/true"]\n[[commands]]\nname = "a"\ncommand = ["/bin/true"]'):
            with self.subTest(body=body):
                # Nur die Zusatzfunktion fällt aus, der Rest der Konfiguration gilt (Updates laufen weiter)
                cfg = self.load('[general]\nmode = "auto"\n[[checks]]\nname = "gut"\ncommand = ["/bin/true"]\n[[commands]]\n' + body)
                self.assertIn("[[commands]]", cfg.jobs_error)
                self.assertEqual((cfg.mode, cfg.checks, cfg.commands), ("auto", [], []))
        self.assertIn("doppelten Klammern", self.load('[checks]\nname = "a"\ncommand = ["/bin/true"]').jobs_error)

    def test_number_and_total_time_are_limited(self):
        def checks(n, timeout):
            return "".join(f'[[checks]]\nname = "{i}"\ncommand = ["/bin/true"]\ntimeout = {timeout}\n' for i in range(n))
        self.assertEqual(len(self.load(checks(30, 20)).checks), 30)
        self.assertIn("höchstens 30", self.load(checks(31, 1)).jobs_error)
        self.assertIn("zusammen", self.load(checks(2, 301)).jobs_error)

    def test_file_others_can_change_allows_no_jobs(self):
        entry = '[[commands]]\nname = "a"\ncommand = ["/bin/true"]\n'
        for rights in ({"mode": 0o620}, {"mode": 0o602}, {"dir_mode": 0o777}):
            cfg = self.load(entry, **rights)
            self.assertEqual(cfg.commands, [])
            self.assertIn("nicht nur root", cfg.jobs_error)
        self.assertEqual(len(self.load(entry, mode=0o644, dir_mode=0o755).commands), 1)
        self.assertEqual(self.load("", mode=0o666).jobs_error, "")  # ohne Einträge kein Hinweis

    def test_config_diff_keeps_entries(self):
        text = '[[checks]]\nname = "A"\ncommand = ["/bin/true", "x y"]\n\n[[checks]]\nname = "B"\ncommand = ["/bin/true"]\n'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "config.toml")
            path.write_text(text)
            self.assertEqual(config.to_toml(config.changed_values(path)), text)


class ExecuteTest(unittest.TestCase):
    def python(self, code, timeout=10):
        return jobs.execute([sys.executable, "-c", code], timeout)

    def test_exit_code_and_both_streams(self):
        result = self.python("import sys; print('aus'); print('fehler', file=sys.stderr); sys.exit(3)")
        self.assertEqual(result["rc"], 3)
        self.assertIn("aus", result["output"])
        self.assertIn("fehler", result["output"])
        self.assertFalse(jobs.passed(result))
        self.assertEqual(jobs.outcome(result), "Exit-Code 3")

    def test_no_shell(self):
        result = jobs.execute(["/bin/echo", "$HOME; id | cat"], 5)
        self.assertEqual(result["output"], "$HOME; id | cat")

    def test_bot_environment_is_not_passed_on(self):
        with mock.patch.dict(os.environ, {"GEHEIM": "x"}):
            self.assertEqual(self.python("import os; print('GEHEIM' in os.environ)")["output"], "False")

    def test_timeout_ends_children_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid = Path(tmp, "pid")
            result = jobs.execute(["/bin/sh", "-c", f"sleep 60 & echo $! > {pid}; wait"], 1)
            self.assertIsNone(result["rc"])
            self.assertEqual(jobs.outcome(result), "nach 1 s abgebrochen")
            child = Path("/proc", pid.read_text().strip(), "stat")
            for _ in range(50):
                if not child.exists() or child.read_text().split()[2] == "Z":
                    break
                time.sleep(0.05)
            else:
                self.fail("Kindprozess läuft noch")

    def test_background_process_does_not_block(self):
        start = time.monotonic()
        result = jobs.execute(["/bin/sh", "-c", "sleep 3 & echo fertig"], 10)
        self.assertEqual((result["rc"], result["output"]), (0, "fertig"))
        self.assertLess(time.monotonic() - start, 2.5)

    def test_flood_is_stopped_and_only_the_end_kept(self):
        with mock.patch.object(jobs, "OUTPUT_MAX", 200_000):
            result = jobs.execute(["/usr/bin/yes"], 30)
        self.assertIsNone(result["rc"])
        self.assertLessEqual(len(result["output"]), jobs.OUTPUT_KEEP)

    def test_missing_program(self):
        result = jobs.execute(["/gibt/es/nicht"], 5)
        self.assertIsNone(result["rc"])
        self.assertIn("nicht gestartet", jobs.outcome(result))

    def test_unkillable_process_does_not_block(self):
        p = mock.Mock(pid=2**30, returncode=None)
        p.wait.side_effect = jobs.subprocess.TimeoutExpired("df", 1)
        with mock.patch.object(jobs.subprocess, "Popen", return_value=p):
            result = jobs.execute(["/usr/bin/df"], 0.1)
        self.assertIn("lässt sich nicht beenden", result["error"])

    def test_full_disk_is_a_result(self):
        with mock.patch.object(jobs.tempfile, "TemporaryFile", side_effect=OSError("voll")):
            self.assertIn("voll", jobs.execute(["/bin/true"], 5)["error"])

    def test_colours_and_control_characters_removed(self):
        self.assertEqual(jobs.clean(b"\x1b[31mrot\x1b[0m\r\nneu\x07\xff"), "rot\nneu\ufffd")


class WorkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.flag = Path(self.tmp.name, "kaputt")
        self.cfg = Config(language="de", state_dir=Path(self.tmp.name, "state"),
                          checks=[Check("Apache", ["/usr/bin/test", "!", "-e", str(self.flag)], ["/bin/rm", str(self.flag)])],
                          commands=[Command("Gruß", ["/bin/echo", "hallo"])])

    def work(self, kind, key="*", by=""):
        job = {**state.holder(), "id": "1", "kind": kind, "key": key, "name": "x", "by": by}
        with state.locked(self.cfg.state_dir) as st:
            st.job = job
        with mock.patch.object(jobs.log, "log"), mock.patch.object(jobs.log, "info"):
            jobs.work(self.cfg, job)
        return state.load(self.cfg.state_dir / "state.json")

    def test_failure_is_reported_once_and_goes_away(self):
        key = jobs.key(self.cfg.checks[0])
        st = self.work("checks")
        self.assertEqual((st.check_failures, st.job, st.job_report, st.last_run), ({}, {}, {}, {}))
        self.flag.touch()
        st = self.work("checks")
        self.assertEqual(st.check_failures[key]["rc"], 1)
        self.assertEqual(st.job_report["alert"], [key])
        since = st.check_failures[key]["since"]
        with state.locked(self.cfg.state_dir) as st:
            st.job_report = {}  # der Bot hat es gezeigt
        st = self.work("checks")  # schlägt weiter fehl: kein Ton mehr
        self.assertEqual(st.job_report, {})
        self.assertEqual(st.check_failures[key]["since"], since)
        self.flag.unlink()
        self.assertEqual(self.work("checks").check_failures, {})

    def test_fix_is_followed_by_the_check(self):
        key = jobs.key(self.cfg.checks[0])
        self.flag.touch()
        self.work("checks")
        with state.locked(self.cfg.state_dir) as st:
            st.job_report = {}
        st = self.work("fix", key, by="@admin")
        self.assertFalse(self.flag.exists())
        self.assertEqual(st.check_failures, {})
        self.assertEqual((st.last_run["kind"], st.last_run["after"], st.last_run["by"]), ("fix", "✅ Apache", "@admin"))
        self.assertEqual((st.job_report["alert"], st.job_report["view"]), ([], "result"))

    def test_command_result(self):
        st = self.work("command", jobs.key(self.cfg.commands[0]), by="@admin")
        self.assertEqual((st.last_run["name"], st.last_run["rc"], st.last_run["output"]), ("Gruß", 0, "hallo"))

    def test_unseen_alert_survives_the_next_job(self):
        self.flag.touch()
        self.work("checks")
        st = self.work("command", jobs.key(self.cfg.commands[0]), by="@admin")
        self.assertEqual((st.job_report["alert"], st.job_report["view"]), ([jobs.key(self.cfg.checks[0])], "result"))

    def test_hidden_failure_does_not_ring_later(self):
        self.flag.touch()
        self.work("checks")
        with state.locked(self.cfg.state_dir) as st:
            st.check_failures = {}  # ausgeblendet, bevor der Ton kam
        self.assertEqual(self.work("checks", by="@admin").job_report["alert"], [])

    def test_failed_check_by_hand_has_no_green_mark(self):
        self.flag.touch()
        self.assertFalse(jobs.passed(self.work("checks", by="@admin").last_run))

    def test_job_always_ends(self):
        with mock.patch.object(jobs, "execute", side_effect=RuntimeError("kaputt")), mock.patch.object(jobs.log, "exception"):
            st = self.work("command", jobs.key(self.cfg.commands[0]), by="@admin")
        self.assertEqual(st.job, {})
        self.assertIn("kaputt", st.last_run["error"])

    def test_key_changes_with_the_command(self):
        a = Command("Platz", ["/usr/bin/df"])
        self.assertEqual(jobs.key(a), jobs.key(Command("Platz", ["/usr/bin/df"])))
        self.assertNotEqual(jobs.key(a), jobs.key(Command("Platz", ["/usr/bin/df", "-h"])))
        self.assertNotEqual(jobs.key(Check("Platz", ["/usr/bin/df"])), jobs.key(a))


class BusyTest(unittest.TestCase):
    def test_job_and_system_changes_exclude_each_other(self):
        with mock.patch.object(busy, "shutdown", return_value=busy.Shutdown("none")), \
                mock.patch.object(busy, "check_running", return_value=False), \
                mock.patch.object(busy.zypper, "lock_holder", return_value=""):
            st = state.State(job={**state.holder(), "name": "Platz"})
            for action in ("apply", "reboot", "restart", "update", "run", "auto-checks"):
                self.assertEqual([k for k, _ in busy.blockers(action, st)], [busy.JOB], action)
            self.assertEqual(busy.blockers("approve", st), [])
            st = state.State(applying=state.holder())
            self.assertEqual([k for k, _ in busy.blockers("run", st)], [busy.APPLY])
            for data in ("run:x", "ask:fix:x", "go:fix:x", "recheck:*"):
                self.assertFalse(busy.allowed(data, st), data)
