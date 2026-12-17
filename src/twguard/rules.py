# SPDX-License-Identifier: GPL-3.0-or-later
"""Einstufung eines Update-Plans: Routine (automatisch) oder Freigabe nötig."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

from .i18n import tr, trn
from .zypper import Plan, Solvable

MAX_CONFLICT_LINES = 3
# Ab so vielen Paketen mit demselben Grund steht der Grund als eine Zeile mit Anzahl und den ersten Namen da
# (z. B. 54 Downgrades bei einem Wechsel des PHP-Builds); die vollständige Liste zeigt /details
GROUP_AT = 4
GROUP_NAMES = 3
CONFLICT_LINE_LIMIT = 200


@dataclass
class Rules:
    # Jede Änderung braucht Freigabe: Bootloader, Netzwerk, SSH (Aussperrgefahr bei headless)
    block: list[str] = field(default_factory=lambda: [
        "grub2", "grub2-*", "shim", "systemd-boot", "dracut",
        "openssh-server*", "wicked*", "NetworkManager", "systemd-network", "firewalld",
    ])
    # Freigabe bei Versionssprung, außerdem bei neu hinzukommenden oder entfernten Paketen
    # dieses Musters. "muster:2" vergleicht die ersten zwei Versionsteile (z. B. PHP 8.4 → 8.5).
    # Typische Serverdienste; Muster ohne Treffer schaden nicht.
    watch: list[str] = field(default_factory=lambda: [
        # Basis
        "systemd", "glibc", "openssl", "mdadm", "python3[0-9][0-9]",
        # Web und Datenbanken
        "apache2", "php8*:2", "mariadb:2", "redis", "postgresql*", "nginx", "nextcloud",
        "roundcubemail:2", "forgejo",
        # Mail und DNS
        "postfix", "dovecot*:2", "amavisd-new", "spamassassin", "clamav:2", "bind:2",
        # Sonstige Dienste
        "bareos-filedaemon", "samba:2", "docker", "containerd", "podman", "syncthing",
        "snapd", "fail2ban:2",
    ])
    # Freigabe für einen neueren Kernel-Zweig als den laufenden ("muster:2": 7.3 → 7.4, nicht 7.3.1 → 7.3.2).
    # Er ist nach dem Einspielen Standard im Bootmenü und startet bei jedem, auch ungeplanten, Neustart.
    kernel: list[str] = field(default_factory=lambda: ["kernel-default:2", "kernel-longterm:2"])
    # Nur zur Information: Diese Pakete ziehen einen Neustart nach sich
    reboot: list[str] = field(default_factory=lambda: ["kernel-default", "kernel-longterm"])
    # Entfernungen, die bei Tumbleweed normal sind (alte Bibliotheksversionen u. Ä.)
    routine_removals: list[str] = field(default_factory=lambda: ["lib*", "*-lang", "typelib-*"])
    max_removals: int = 20
    # 0 = keine Grenze; große Rebuilds sind bei Tumbleweed normal
    max_packages: int = 0


@dataclass
class Verdict:
    auto: bool
    reasons: list[str]
    approvable: bool = True
    reboot_expected: bool = False


def _matches(name: str, patterns: list[str]) -> bool:
    return any(fnmatchcase(name, p.split(":", 1)[0]) for p in patterns)


def _watch_depth(name: str, patterns: list[str]) -> int | None:
    for p in patterns:
        pattern, _, depth = p.partition(":")
        if fnmatchcase(name, pattern):
            return int(depth) if depth else 1
    return None


def version_key(edition: str, depth: int) -> tuple[str, ...]:
    """Die ersten `depth` Zahlen der Version, ohne Epoch und Release ("1:17.4-2.1" → ("17",))."""
    version = edition.split(":", 1)[-1].split("-", 1)[0]
    return tuple(re.findall(r"\d+", version)[:depth])


def _conflict_lines(problems: list[str]) -> list[str]:
    """Je Konflikt eine Zeile für die Meldung; den vollständigen Text samt Lösungen zeigt /details."""
    lines = []
    for problem in problems[:MAX_CONFLICT_LINES]:
        details = [line.strip() for line in problem.splitlines() if line.strip().startswith("- ")]
        line = (details or problem.splitlines())[0].removeprefix("- ")
        lines.append(line if len(line) <= CONFLICT_LINE_LIMIT else line[:CONFLICT_LINE_LIMIT] + " …")
    if len(problems) > MAX_CONFLICT_LINES:
        lines.append(tr("… und {n} weitere (/details)", n=len(problems) - MAX_CONFLICT_LINES))
    return lines


def _grouped(found: list[tuple[str, Solvable, str]]) -> list[str]:
    """Je Grund die einzelnen Zeilen, ab GROUP_AT gleichen eine Zeile mit Anzahl und den ersten Namen.

    Reihenfolge wie gefunden; dasselbe Paket mit demselben Grund zählt einmal.
    """
    by_title: dict[str, list[tuple[Solvable, str]]] = {}
    for title, s, line in found:
        entries = by_title.setdefault(title, [])
        if line not in (known for _, known in entries):
            entries.append((s, line))
    lines = []
    for title, entries in by_title.items():
        if len(entries) < GROUP_AT:
            lines += [line for _, line in entries]
        else:
            names = ", ".join(s.name for s, _ in entries[:GROUP_NAMES])
            lines.append(tr("{title}: {n} Pakete ({names}, …)", title=title, n=len(entries), names=names))
    return lines


# Art der Versionsänderung, nur zur Anzeige neben einem Freigabegrund (Entwurf Freigabehilfen, Hannes 2026-12-17).
# Beschreibt die Versionsnummer, nicht das Risiko; die Einstufung hängt nicht davon ab
CHANGE_KINDS = {"rebuild": "nur Neubau", "small": "kleine Änderung", "minor": "Nebenversion", "major": "Hauptversion"}
_GIT_ID = re.compile(r"g[0-9a-f]{7,}")
# Version als Datum (20261026): ein neuer Stand, keine Hauptversion
_DATE = re.compile(r"(19|20)\d{6}")


def _version_parts(version: str) -> list[str]:
    """Teile der Version ohne Git-Kennungen (z. B. 112+suse.62.g1b64cef → 112, suse, 62)."""
    return [part for part in re.split(r"[.+_~^-]", version) if part and not _GIT_ID.fullmatch(part)]


def _newer(old: str, new: str) -> bool:
    if old.isdigit() and new.isdigit():
        return int(new) > int(old)
    return new > old


def change_kind(old: str, new: str) -> str:
    """„rebuild“, „small“, „minor“ oder „major“; leer, wenn nicht erkennbar oder älter (Downgrade).

    Version und Release trennt der letzte Bindestrich, ein Epoch („1:“) zählt nicht. Gleiche Version, anderes Release:
    nur neu gebaut. Sonst entscheidet die Stelle des ersten Unterschieds.
    """
    if not old or not new or old == new:
        return ""
    old_version, new_version = (edition.split(":", 1)[-1].rsplit("-", 1)[0] for edition in (old, new))
    if old_version == new_version:
        return "rebuild"
    a, b = _version_parts(old_version), _version_parts(new_version)
    for index, (x, y) in enumerate(zip(a, b)):
        if x != y:
            if not _newer(x, y):
                return ""
            if index == 0 and _DATE.fullmatch(x) and _DATE.fullmatch(y):
                return "small"
            return ("major", "minor")[index] if index < 2 else "small"
    # Gleicher Anfang, eine Seite länger (1.2 → 1.2.1): eine kleine Änderung, wenn sie neuer ist
    return "small" if len(b) > len(a) else ""


def with_kind(s: Solvable, line: str) -> str:
    """Zeile eines Freigabegrunds mit der Art der Versionsänderung in Klammern, wenn erkennbar."""
    kind = change_kind(s.edition_old, s.edition)
    return f"{line} ({tr(CHANGE_KINDS[kind])})" if kind else line


def _branch(edition: str, depth: int) -> tuple[int, ...]:
    return tuple(int(part) for part in version_key(edition, depth))


def classify(plan: Plan, rules: Rules, running_kernel: str | None = None) -> Verdict:
    """`running_kernel` wie `uname -r`, ohne Angabe der laufende."""
    if plan.problems:
        return Verdict(
            auto=False,
            reasons=[tr("Solver-Konflikt, nur per SSH lösbar:"), *_conflict_lines(plan.problems)],
            approvable=False,
        )

    # Gründe je Art gesammelt: (Titel, Paket, vollständige Zeile); viele gleiche fasst `_grouped` zusammen
    found: list[tuple[str, Solvable, str]] = []

    def add(title: str, s: Solvable, line: str) -> None:
        found.append((title, s, line))

    for section, text in (
        ("to-downgrade", "Downgrade"),
        ("to-change-arch", "Architekturwechsel"),
        ("to-change-vendor", "Anbieterwechsel"),
    ):
        for s in plan.get(section):
            add(tr(text), s, f"{tr(text)}: {s.label()}")

    installs = plan.get("to-install")
    upgrades = plan.get("to-upgrade") + plan.get("to-downgrade")
    removals = plan.get("to-remove")
    changed = installs + upgrades + plan.get("to-reinstall")

    for s in changed:
        if _matches(s.name, rules.block):
            add(tr("kritisches Paket"), s, with_kind(s, tr("kritisches Paket: {package}", package=s.label())))
    for s in removals:
        if _matches(s.name, rules.block):
            add(tr("kritisches Paket wird entfernt"), s, tr("kritisches Paket wird entfernt: {package}", package=s.label()))

    for s in upgrades:
        depth = _watch_depth(s.name, rules.watch)
        if not depth:
            continue
        # Ohne Ausgangsversion lässt sich ein Sprung nicht ausschließen
        if not s.edition_old:
            add(tr("Ausgangsversion unbekannt"), s, with_kind(s, tr("Ausgangsversion unbekannt: {package}", package=s.label())))
        elif version_key(s.edition_old, depth) != version_key(s.edition, depth):
            add(tr("Versionssprung"), s, with_kind(s, tr("Versionssprung: {package}", package=s.label())))

    running = os.uname().release if running_kernel is None else running_kernel
    for s in installs + upgrades:
        depth = _watch_depth(s.name, rules.kernel)
        # Ältere Zweige daneben (z. B. longterm) werden nicht Standard im Bootmenü
        if depth and _branch(s.edition, depth) > _branch(running, depth):
            add(tr("neuer Kernel-Zweig"), s,
                tr("neuer Kernel-Zweig: {package} (läuft: {running})", package=s.label(), running=running))

    installed_names = {s.name for s in installs}
    for s in installs:
        if _watch_depth(s.name, rules.watch) and not _matches(s.name, rules.block):
            add(tr("neues Paket"), s, tr("neues Paket: {package}", package=s.label()))

    # Bei mehrfach installierbaren Paketen (Kernel) ersetzt die neue Version die alte
    replaced = [s for s in removals if s.name not in installed_names and not _matches(s.name, rules.block)]
    # watch geht vor routine_removals (z. B. php8-lang passt auf php8* und *-lang)
    for s in replaced:
        if _watch_depth(s.name, rules.watch):
            add(tr("überwachtes Paket wird entfernt"), s,
                tr("überwachtes Paket wird entfernt: {package}", package=s.label()))
        elif not _matches(s.name, rules.routine_removals):
            add(tr("wird entfernt"), s, tr("wird entfernt: {package}", package=s.label()))
    reasons = _grouped(found)
    if len(removals) > rules.max_removals:
        reasons.append(tr("{n} Pakete werden entfernt (Grenze {limit})", n=len(removals), limit=rules.max_removals))
    if rules.max_packages and plan.packages_to_change > rules.max_packages:
        reasons.append(tr("{n} Pakete (Grenze {limit})", n=plan.packages_to_change, limit=rules.max_packages))

    reboot_expected = plan.need_reboot or any(_matches(s.name, rules.reboot) for s in changed)
    return Verdict(auto=not reasons, reasons=reasons, reboot_expected=reboot_expected)


def _first_lines(items: list[Solvable], limit: int) -> list[str]:
    lines = [f"  {s.label()}" for s in items[:limit]]
    if len(items) > limit:
        lines.append("  " + tr("… und {n} weitere", n=len(items) - limit))
    return lines


SECTION_TITLES = {
    "to-install": "Neu",
    "to-upgrade": "Aktualisiert",
    "to-downgrade": "Downgrade",
    "to-reinstall": "Neu installiert",
    "to-remove": "Entfernt",
    "to-change-arch": "Architekturwechsel",
    "to-change-vendor": "Anbieterwechsel",
}


def plan_summary(plan: Plan) -> str:
    return trn("{n} Paket, Download {mb} MB", "{n} Pakete, Download {mb} MB", plan.packages_to_change,
               mb=f"{plan.download_size / 1e6:.0f}")


def describe(plan: Plan, per_section: int = 40) -> str:
    """Lesbare Übersicht des Plans für /details."""
    lines = [plan_summary(plan)]
    for section, title in SECTION_TITLES.items():
        items = plan.get(section)
        if items:
            lines.append(f"{tr(title)} ({len(items)}):")
            lines += _first_lines(items, per_section)
    lines += plan.problems
    return "\n".join(lines)
