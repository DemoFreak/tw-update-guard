import tomllib
import unittest
from pathlib import Path

import testlang  # noqa: F401
from twguard.config import Config
from twguard.rules import Rules, change_kind, classify, version_key
from twguard.zypper import Plan, Solvable, parse_plan


def plan(**sections) -> Plan:
    p = Plan(sections={k.replace("_", "-"): v for k, v in sections.items()})
    p.packages_to_change = sum(len(v) for v in sections.values())
    return p


def up(name, old, new):
    return Solvable(name, new, "x86_64", edition_old=old)


def pkg(name, edition="1.0-1.1"):
    return Solvable(name, edition, "x86_64")


class ClassifyTest(unittest.TestCase):
    def setUp(self):
        self.rules = Rules()

    def test_routine_upgrades(self):
        v = classify(plan(to_upgrade=[up("bash", "5.3.2-1.1", "5.3.3-1.1"), up("vim", "9.1-1", "9.1-2")]), self.rules)
        self.assertTrue(v.auto)
        self.assertEqual(v.reasons, [])

    def test_many_packages_with_the_same_reason_become_one_line(self):
        # Fund vom 2026-11-19: 54 Downgrades (Wechsel des PHP-Builds) füllten die Zustandsnachricht
        names = ["apache2-mod_php8", "php8", "php8-bcmath", *[f"php8-ext{i}" for i in range(51)]]
        downgrades = [up(n, "8.5.12-3.1", "8.5.12-2.1") for n in names]
        v = classify(plan(to_downgrade=downgrades, to_upgrade=[up("dracut", "112-62.1", "112-63.1")]), self.rules)
        self.assertFalse(v.auto)
        self.assertEqual(v.reasons, [
            "Downgrade: 54 Pakete (apache2-mod_php8, php8, php8-bcmath, …)",
            "kritisches Paket: dracut 112-62.1 → 112-63.1 (nur Neubau)",
        ])

    def test_few_packages_with_the_same_reason_stay_single_lines(self):
        downgrades = [up(n, "2.0-1", "1.9-1") for n in ("a", "b", "c")]
        v = classify(plan(to_downgrade=downgrades), self.rules)
        self.assertEqual(len(v.reasons), 3)
        self.assertTrue(all(r.startswith("Downgrade: ") for r in v.reasons))

    def test_change_kind_from_real_editions(self):
        # Entwurf Freigabehilfen (Hannes, 2026-12-17): nur Anzeige, beschreibt die Versionsnummer
        cases = [
            ("112+suse.62.g1b64cef-1.1", "112+suse.63.g62ea8ea-1.1", "small"),  # dracut, Git-Kennung zählt nicht
            ("2.12-60.1", "2.12-61.1", "rebuild"),                              # grub2, nur Release
            ("2.3.2-3.1", "2.5.2-1.1", "minor"),                                # firewalld
            ("3.5.1-1.1", "4.0.0-1.1", "major"),                                # openssl
            ("7.3.6-2.1", "7.3.8-1.1", "small"),                                # Kernel-Patch
            ("2.8.12-66.20", "2.10.3-1.1", "minor"),                            # zweistellig: 8 < 10
            ("20261026-4371.1", "20261027-4373.1", "small"),                    # Datum als Version
            ("1:2.3-1", "1:2.4-1", "minor"),                                    # Epoch zählt nicht
            ("1.2-1", "1.2.1-1", "small"),
            ("8.5.12-3.1", "8.5.12-2.1", "rebuild"),                            # Release zurück: Downgrade-Grund
            ("2.5.2-1.1", "2.3.2-3.1", ""),                                     # älter
            ("", "1.0-1", ""),                                                  # neu installiert
        ]
        for old, new, kind in cases:
            with self.subTest(old=old, new=new):
                self.assertEqual(change_kind(old, new), kind)

    def test_reason_line_names_the_kind(self):
        v = classify(plan(to_upgrade=[up("firewalld", "2.3.2-3.1", "2.5.2-1.1")]), self.rules)
        self.assertEqual(v.reasons, ["kritisches Paket: firewalld 2.3.2-3.1 → 2.5.2-1.1 (Nebenversion)"])

    def kernel_plan(self, new, name="kernel-default"):
        return plan(to_install=[pkg(name, new)], to_remove=[pkg(name, "7.3.0-1.1")])

    def test_kernel_patch_is_routine_but_needs_reboot(self):
        v = classify(self.kernel_plan("7.3.2-1.1"), self.rules, running_kernel="7.3.0-1-default")
        self.assertTrue(v.auto)
        self.assertTrue(v.reboot_expected)

    def test_new_kernel_branch_needs_approval(self):
        v = classify(self.kernel_plan("7.4.0-1.1"), self.rules, running_kernel="7.3.0-1-default")
        self.assertFalse(v.auto)
        self.assertEqual(v.reasons, ["neuer Kernel-Zweig: kernel-default 7.4.0-1.1 (läuft: 7.3.0-1-default)"])

    def test_new_kernel_branch_compared_with_running_kernel(self):
        # Ohne Neustart nach 7.4 läuft noch 7.3: auch der nächste 7.4-Kernel braucht Freigabe
        v = classify(plan(to_install=[pkg("kernel-default", "7.4.1-1.1")]), self.rules,
                     running_kernel="7.3.0-1-default")
        self.assertFalse(v.auto)
        v = classify(plan(to_install=[pkg("kernel-default", "7.4.1-1.1")]), self.rules,
                     running_kernel="7.4.0-1-default")
        self.assertTrue(v.auto)

    def test_older_kernel_branch_is_routine(self):
        # Ein longterm-Kernel neben dem laufenden neueren wird nicht Standard im Bootmenü
        v = classify(self.kernel_plan("6.12.7-1.1", "kernel-longterm"), self.rules, running_kernel="7.3.0-1-default")
        self.assertTrue(v.auto)

    def test_kernel_upgrade_without_multiversion(self):
        v = classify(plan(to_upgrade=[up("kernel-default", "7.3.0-1.1", "8.0.0-1.1")]), self.rules,
                     running_kernel="7.3.0-1-default")
        self.assertFalse(v.auto)

    def test_kernel_rule_can_be_switched_off(self):
        self.rules.kernel = []
        v = classify(self.kernel_plan("7.4.0-1.1"), self.rules, running_kernel="7.3.0-1-default")
        self.assertTrue(v.auto)

    def test_blocked_package(self):
        v = classify(plan(to_upgrade=[up("grub2-x86_64-efi", "2.12-59.1", "2.12-60.1")]), self.rules)
        self.assertFalse(v.auto)
        self.assertIn("kritisches Paket", v.reasons[0])

    def test_major_jump(self):
        v = classify(plan(to_upgrade=[up("systemd", "258.4-2.1", "259.1-1.1")]), self.rules)
        self.assertFalse(v.auto)
        self.assertIn("Versionssprung", v.reasons[0])

    def test_unknown_old_version_of_watched_package(self):
        v = classify(plan(to_upgrade=[up("mariadb", "", "12.0.1-1.1")]), self.rules)
        self.assertFalse(v.auto)
        self.assertIn("Ausgangsversion unbekannt", v.reasons[0])
        # Bei nicht überwachten Paketen spielt sie keine Rolle
        self.assertTrue(classify(plan(to_upgrade=[up("vim", "", "9.1-2")]), self.rules).auto)

    def test_minor_step_of_watched_package_is_routine(self):
        v = classify(plan(to_upgrade=[up("systemd", "258.3-1.1", "258.4-1.1")]), self.rules)
        self.assertTrue(v.auto)

    def test_watch_depth_two(self):
        v = classify(plan(to_upgrade=[up("php8-fpm", "8.4.12-1.1", "8.5.0-1.1")]), self.rules)
        self.assertFalse(v.auto)
        v = classify(plan(to_upgrade=[up("php8-fpm", "8.4.12-1.1", "8.4.13-1.1")]), self.rules)
        self.assertTrue(v.auto)

    def test_new_watched_package(self):
        v = classify(plan(to_install=[pkg("postgresql18-server", "18.1-1.1")]), self.rules)
        self.assertFalse(v.auto)
        self.assertIn("neues Paket", v.reasons[0])

    def test_routine_removals(self):
        p = plan(to_install=[pkg("libfoo3")], to_remove=[pkg("libfoo2"), pkg("bar-lang")])
        self.assertTrue(classify(p, self.rules).auto)

    def test_unexpected_removal(self):
        v = classify(plan(to_remove=[pkg("python311-requests")]), self.rules)
        self.assertFalse(v.auto)
        self.assertIn("wird entfernt", v.reasons[0])

    def test_watched_removal_beats_routine_removals(self):
        # php8-lang passt auf php8* (watch) und *-lang (routine_removals)
        v = classify(plan(to_remove=[pkg("php8-lang", "8.4.1-1.1")]), self.rules)
        self.assertFalse(v.auto)
        self.assertEqual(v.reasons, ["überwachtes Paket wird entfernt: php8-lang 8.4.1-1.1"])

    def test_watched_lib_removal(self):
        rules = Rules(watch=["libvirt*"])
        v = classify(plan(to_remove=[pkg("libvirt-daemon"), pkg("libfoo2")]), rules)
        self.assertFalse(v.auto)
        self.assertEqual(v.reasons, ["überwachtes Paket wird entfernt: libvirt-daemon 1.0-1.1"])

    def test_watched_removal_without_routine_match(self):
        v = classify(plan(to_remove=[pkg("postfix", "3.11.7-3.1")]), self.rules)
        self.assertFalse(v.auto)
        self.assertEqual(v.reasons, ["überwachtes Paket wird entfernt: postfix 3.11.7-3.1"])

    def test_watched_multiversion_replacement_is_routine(self):
        # Neue Version desselben Pakets ersetzt die alte (mehrfach installierbar)
        rules = Rules(watch=["kernel-default"], kernel=[])
        v = classify(plan(to_install=[pkg("kernel-default", "7.3.2-1.1")],
                          to_remove=[pkg("kernel-default", "7.3.0-1.1")]), rules)
        self.assertNotIn("überwachtes Paket wird entfernt: kernel-default 7.3.0-1.1", v.reasons)

    def test_too_many_removals(self):
        v = classify(plan(to_remove=[pkg(f"lib{i}") for i in range(25)]), self.rules)
        self.assertFalse(v.auto)

    def test_vendor_change(self):
        v = classify(plan(to_change_vendor=[up("ffmpeg-7", "7.1-1", "7.1-2")]), self.rules)
        self.assertFalse(v.auto)
        self.assertTrue(v.approvable)

    def test_conflict_not_approvable(self):
        p = plan()
        p.problems = ["Problem: 1: ..."]
        v = classify(p, self.rules)
        self.assertFalse(v.auto)
        self.assertFalse(v.approvable)

    def test_conflict_message_is_short(self):
        p = parse_plan((Path(__file__).parent / "fixtures" / "conflict-real.xml").read_text(), exit_code=4)
        v = classify(p, self.rules)
        self.assertEqual(len(v.reasons), 2)
        self.assertIn("postfix", v.reasons[1])
        self.assertIn("conflicts with", v.reasons[1])
        self.assertNotIn("Solution", "\n".join(v.reasons))

    def test_many_conflicts_are_capped(self):
        p = plan()
        p.problems = [f"Problem: {i}: Detailed information:\n- a{i} conflicts with b" + "x" * 500 for i in range(5)]
        v = classify(p, self.rules)
        self.assertEqual(len(v.reasons), 5)  # Überschrift, drei Konflikte, Hinweis auf den Rest
        self.assertLess(len(v.reasons[1]), 210)
        self.assertIn("2 weitere", v.reasons[4])

    def test_dovecot_switch_23_to_24(self):
        # dovecot 2.3 → 2.4 braucht eine neue Konfiguration
        p = plan(to_install=[pkg("dovecot24", "2.4.2-1.1")], to_remove=[pkg("dovecot23", "2.3.21.1-1.1")])
        v = classify(p, self.rules)
        self.assertFalse(v.auto)
        self.assertIn("neues Paket: dovecot24", v.reasons[0])
        self.assertTrue(any("wird entfernt: dovecot23" in r for r in v.reasons))

    def test_mariadb_minor_jump(self):
        v = classify(plan(to_upgrade=[up("mariadb", "13.0.2-1.1", "13.1.0-1.1")]), self.rules)
        self.assertFalse(v.auto)
        v = classify(plan(to_upgrade=[up("mariadb", "13.0.2-1.1", "13.0.3-1.1")]), self.rules)
        self.assertTrue(v.auto)

    def test_new_python_interpreter(self):
        v = classify(plan(to_install=[pkg("python314", "3.14.2-1.1")]), self.rules)
        self.assertFalse(v.auto)
        v = classify(plan(to_install=[pkg("python314-requests", "2.33-1.1")]), self.rules)
        self.assertTrue(v.auto)

    def test_forgejo_major(self):
        v = classify(plan(to_upgrade=[up("forgejo", "17.0.0-1.1", "18.0.0-1.1")]), self.rules)
        self.assertFalse(v.auto)
        v = classify(plan(to_upgrade=[up("forgejo", "17.0.0-1.1", "17.0.1-1.1")]), self.rules)
        self.assertTrue(v.auto)

    def test_version_key(self):
        self.assertEqual(version_key("1:17.4-2.1", 1), ("17",))
        self.assertEqual(version_key("10.0p2-1.1", 2), ("10", "0"))
        self.assertEqual(version_key("8.4.12-1.1", 2), ("8", "4"))


class ExampleConfigTest(unittest.TestCase):
    def test_example_rules_match_defaults(self):
        # config.example.toml soll die eingebauten Regeln wiedergeben
        with open(Path(__file__).parent.parent / "config.example.toml", "rb") as f:
            data = tomllib.load(f)
        self.assertEqual(Rules(**data["rules"]), Rules())

    def test_example_language_matches_default(self):
        with open(Path(__file__).parent.parent / "config.example.toml", "rb") as f:
            data = tomllib.load(f)
        self.assertEqual(data["general"]["language"], Config.language)

    def test_example_error_limit_matches_default(self):
        with open(Path(__file__).parent.parent / "config.example.toml", "rb") as f:
            data = tomllib.load(f)
        self.assertEqual(data["telegram"]["max_errors_per_hour"], Config.max_errors_per_hour)


if __name__ == "__main__":
    unittest.main()
