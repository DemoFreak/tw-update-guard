# SPDX-License-Identifier: GPL-3.0-or-later
"""Aufrufe von zypper und Auswertung der XML-Ausgabe (--xmlout)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .i18n import tr

log = logging.getLogger(__name__)

# Abschnitte von <install-summary>, in der Reihenfolge der zypper-Ausgabe
SECTIONS = (
    "to-install",
    "to-upgrade",
    "to-downgrade",
    "to-reinstall",
    "to-remove",
    "to-change-arch",
    "to-change-vendor",
)

# Exit-Codes laut zypper(8), die einen erfolgreichen Lauf bedeuten
EXIT_REBOOT_NEEDED = 102
EXIT_RESTART_NEEDED = 103
OK_CODES = {0, EXIT_REBOOT_NEEDED, EXIT_RESTART_NEEDED}
# Eigener Code für „abgebrochen, weil keine Antwort“ (zypper selbst nutzt nur positive)
EXIT_TIMEOUT = -1
# „System management is locked“: ein anderes Programm hält die Sperre von libzypp
EXIT_ZYPP_LOCKED = 7
# Sperrdatei von libzypp mit der PID des Besitzers, leer, wenn frei
LOCK_FILE = Path("/run/zypp.pid")
SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@\\-]*")
# Laufen nur kurz und enden von selbst; twguard-check meldet sich sonst nach jedem Update selbst
OWN_UNITS = {"twguard-check", "twguard-update"}

# Zeitlimits: Abfragen im Bot dürfen ihn nicht blockieren; refresh und Probelauf brauchen
# mit Debug- und Quell-Repos länger. Das Einspielen bekommt bewusst keins, ein Abbruch
# mitten in der Installation wäre schlimmer als ein hängender Prüflauf.
QUERY_TIMEOUT = 120
CHECK_TIMEOUT = 1800


@dataclass(frozen=True)
class Solvable:
    name: str
    edition: str
    arch: str = ""
    edition_old: str = ""
    arch_old: str = ""
    repository: str = ""

    def label(self) -> str:
        if self.edition_old and self.edition_old != self.edition:
            return f"{self.name} {self.edition_old} → {self.edition}"
        return f"{self.name} {self.edition}"


@dataclass
class Plan:
    """Was `zypper dup` tun würde (aus dem Probelauf)."""

    sections: dict[str, list[Solvable]] = field(default_factory=dict)
    packages_to_change: int = 0
    download_size: int = 0
    need_reboot: bool = False
    problems: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    exit_code: int = 0
    # Unveränderte XML-Ausgabe des Probelaufs (wird zur Nachverfolgung gesichert)
    raw: str = field(default="", repr=False)

    def get(self, section: str) -> list[Solvable]:
        return self.sections.get(section, [])

    @property
    def empty(self) -> bool:
        return not any(self.sections.values()) and not self.problems

    @property
    def failed(self) -> bool:
        # Ein Solver-Konflikt ist kein Fehler des Laufs, sondern ein Fall für die Einstufung
        return self.exit_code not in OK_CODES and not self.problems

    def fingerprint(self) -> str:
        """Kennung des Plans; eine Freigabe gilt nur für genau diesen Stand.

        Ausgangsstand und Quelle gehören dazu: 8.4.0 → 8.4.1 ist Routine, 7.4.0 → 8.4.1 nicht.
        """
        h = hashlib.sha256()
        for entry in sorted(_identities(self)):
            h.update("|".join(entry).encode() + b"\n")
        return h.hexdigest()[:16]


def _identity(section: str, s: Solvable) -> tuple[str, ...]:
    """Alles, was ein Paket im Plan ausmacht; Fingerabdruck und Abgleich nutzen dieselben Felder."""
    return (section, s.name, s.edition, s.arch, s.edition_old, s.arch_old, s.repository)


def _identities(plan: Plan) -> dict[tuple[str, ...], tuple[str, Solvable]]:
    return {_identity(section, s): (section, s) for section in SECTIONS for s in plan.get(section)}


def parse_plan(xml_text: str, exit_code: int = 0) -> Plan:
    plan = Plan(exit_code=exit_code)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        plan.errors.append(tr("zypper-Ausgabe nicht lesbar: {error}", error=e))
        if plan.exit_code in OK_CODES:
            plan.exit_code = -1
        return plan

    for msg in root.iter("message"):
        if msg.get("type") == "error" and msg.text:
            plan.errors.append(msg.text.strip())

    summary = root.find("install-summary")
    if summary is not None:
        plan.packages_to_change = int(summary.get("packages-to-change", "0"))
        plan.download_size = int(summary.get("download-size", "0"))
        plan.need_reboot = summary.get("need-reboot") == "1"
        for section in SECTIONS:
            node = summary.find(section)
            if node is None:
                continue
            plan.sections[section] = [
                Solvable(
                    name=s.get("name", ""),
                    edition=s.get("edition", ""),
                    arch=s.get("arch", ""),
                    edition_old=s.get("edition-old", ""),
                    arch_old=s.get("arch-old", ""),
                    repository=s.get("repository", ""),
                )
                for s in node.findall("solvable")
                if s.get("type", "package") == "package"
            ]

    # Solver-Konflikte kommen als Rückfrage, deren Beschreibung mit "Problem" beginnt
    for prompt in root.iter("prompt"):
        desc = (prompt.findtext("description") or "").strip()
        if desc.startswith("Problem"):
            plan.problems.append(desc)
    return plan


def _run(args: list[str], xml: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
    cmd = ["zypper", "--non-interactive"]
    if xml:
        cmd.append("--xmlout")
    cmd += args
    env = dict(os.environ, LC_ALL="C.UTF-8")
    log.info(tr("starte: %s"), " ".join(cmd))
    try:
        return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        log.error(tr("%s: keine Antwort nach %d s, abgebrochen"), " ".join(cmd), timeout)
        return subprocess.CompletedProcess(cmd, EXIT_TIMEOUT, "", tr("keine Antwort nach {n} s, abgebrochen", n=f"{timeout:.0f}"))


class Locked(Exception):
    """Die Paketverwaltung ist belegt, z. B. von purge-kernels kurz nach dem Boot."""

    def __init__(self, holder: str):
        super().__init__(holder)
        self.holder = holder


def lock_holder() -> str:
    """Wer die Paketverwaltung gerade sperrt, z. B. "purge-kernels.service (zypper, PID 707)"; leer, wenn frei."""
    try:
        pid = int(LOCK_FILE.read_text().strip())
        name = Path(f"/proc/{pid}/comm").read_text().strip()
    except (OSError, ValueError):
        # Leer, unlesbar oder Prozess beendet (eine verwaiste Sperre übernimmt libzypp selbst)
        return ""
    unit = ""
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            last = line.rpartition("/")[2]
            if last.endswith(".service"):
                unit = last
    except OSError:
        pass
    return f"{unit} ({name}, PID {pid})" if unit else f"{name} (PID {pid})"


def _check_lock(p: subprocess.CompletedProcess) -> None:
    if p.returncode == EXIT_ZYPP_LOCKED:
        log.info("%s", p.stderr.strip())
        raise Locked(lock_holder() or tr("ein anderes Programm"))


def refresh() -> list[str]:
    """Repos auffrischen. Gibt Fehlermeldungen zurück, leer heißt erfolgreich; `Locked` bei belegter Paketverwaltung."""
    p = _run(["refresh"], timeout=CHECK_TIMEOUT)
    _check_lock(p)
    if p.returncode == 0:
        return []
    if p.returncode == EXIT_TIMEOUT:
        return [f"zypper refresh: {p.stderr}"]
    errors = parse_plan(p.stdout, p.returncode).errors
    return errors or [tr("zypper refresh: Exit-Code {rc}", rc=p.returncode), p.stderr.strip()]


def dry_run(dup_args: list[str]) -> Plan:
    p = _run(["--no-refresh", "dup", "--dry-run", "--details", *dup_args], timeout=CHECK_TIMEOUT)
    _check_lock(p)
    if p.returncode == EXIT_TIMEOUT:
        return Plan(exit_code=EXIT_TIMEOUT, errors=[f"zypper dup --dry-run: {p.stderr}"])
    plan = parse_plan(p.stdout, p.returncode)
    plan.raw = p.stdout
    if plan.failed and not plan.errors:
        plan.errors.append(tr("zypper dup --dry-run: Exit-Code {rc} {stderr}", rc=p.returncode, stderr=p.stderr.strip()))
    return plan


def apply(dup_args: list[str]) -> tuple[int, str, Plan]:
    """Einspielen. Rückgabe: Exit-Code, Meldungen und der Plan, den zypper tatsächlich ausgeführt hat.

    zypper kann keinen vorher geprüften Plan ausführen, sondern rechnet neu. Ändert sich zwischen
    Probelauf und Einspielen etwas (fremder Refresh, Paketoperation), weicht der Plan ab; das
    lässt sich nicht verhindern, aber hinterher am ausgegebenen Plan erkennen. Bei belegter
    Paketverwaltung `Locked`, dann ist nichts eingespielt.
    """
    # --no-refresh: derselbe Repo-Stand wie im Probelauf, sonst passt der Fingerabdruck nicht
    p = _run(["--no-refresh", "dup", "--details", "--auto-agree-with-licenses", *dup_args])
    _check_lock(p)
    return p.returncode, message_text(p.stdout) + p.stderr, parse_plan(p.stdout, p.returncode)


def message_text(xml_text: str) -> str:
    """Lesbare Meldungen aus der XML-Ausgabe; ist sie nicht lesbar, unverändert."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return xml_text
    return "".join(f"{m.text.strip()}\n" for m in root.iter("message") if m.text and m.text.strip())


def diff_plans(checked: Plan, applied: Plan) -> list[str]:
    """Was beim Einspielen anders war als im geprüften Plan, je Zeile ein Paket."""
    def line(section: str, s: Solvable) -> str:
        arch = f"{s.arch_old} → {s.arch}" if s.arch_old and s.arch_old != s.arch else s.arch
        return f"{section}: {s.label()} ({', '.join(x for x in (arch, s.repository) if x)})"

    a, b = _identities(checked), _identities(applied)
    return ([f"+ {line(*b[k])}" for k in sorted(b.keys() - a.keys())]
            + [f"− {line(*a[k])}" for k in sorted(a.keys() - b.keys())])


def needs_rebooting() -> bool | None:
    """True/False laut `zypper needs-rebooting`, None wenn es nicht feststellbar war."""
    rc = _run(["needs-rebooting"], xml=False, timeout=QUERY_TIMEOUT).returncode
    if rc == EXIT_REBOOT_NEEDED:
        return True
    if rc == 0:
        return False
    if rc == EXIT_ZYPP_LOCKED:
        log.info(tr("zypper needs-rebooting: Paketverwaltung belegt durch %s"), lock_holder() or tr("ein anderes Programm"))
        return None
    log.warning(tr("zypper needs-rebooting: Exit-Code %s"), rc)
    return None


@dataclass(frozen=True)
class Proc:
    """Ein Prozess eines Dienstes, der gelöschte Dateien festhält (Zeile von `zypper ps -ss`)."""

    pid: int
    user: str
    command: str
    service: str


def processes_needing_restart() -> list[Proc] | None:
    """Prozesse von Diensten, die gelöschte Dateien festhalten; None, wenn es nicht feststellbar war.

    `-ss` zeigt nur Prozesse mit Dienst, ohne die Dateien. Kopfzeile und Hinweise sind übersetzt, die
    Zeilen der Tabelle (PID | PPID | UID | User | Command | Service) nicht. Weicht eine Zeile von diesem
    Aufbau ab, ist das Ergebnis unbekannt, nicht leer.
    """
    p = _run(["ps", "-ss"], xml=False, timeout=QUERY_TIMEOUT)
    if p.returncode == EXIT_ZYPP_LOCKED:
        log.info(tr("zypper ps: Paketverwaltung belegt durch %s"), lock_holder() or tr("ein anderes Programm"))
        return None
    if p.returncode not in OK_CODES:
        log.warning(tr("zypper ps: %s"), p.stderr)
        return None
    procs, heads = [], 0
    for line in p.stdout.splitlines():
        if "|" not in line:
            continue
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) == 6 and cells[0].isdigit():
            if cells[5] and SERVICE_NAME.fullmatch(cells[5]) and cells[5] not in OWN_UNITS:
                procs.append(Proc(int(cells[0]), cells[3], cells[4], cells[5]))
            continue
        heads += 1
        if len(cells) != 6 or heads > 1:
            log.warning(tr("zypper ps: unerwartete Zeile: %s"), line)
            return None
    return procs


# rpm-Datenbank: sqlite (ältere Installationen) oder ndb (frisches Tumbleweed), je an einem der beiden Orte
RPMDB_PATHS = tuple(Path(d, f) for f in ("rpmdb.sqlite", "Packages.db") for d in ("/usr/lib/sysimage/rpm", "/var/lib/rpm"))


def rpmdb_mtime() -> float:
    """Letzte Änderung der rpm-Datenbank; 0, wenn keine gefunden."""
    for path in RPMDB_PATHS:
        try:
            return path.stat().st_mtime
        except FileNotFoundError:
            continue
    return 0.0


# Rückweg über Snapper (Entwurf Freigabehilfen, Hannes 2026-12-17): Auf Tumbleweed mit btrfs legt das zypp-Plugin vor und
# nach jeder Transaktion einen Snapshot an. twguard zeigt nur, dass und welcher; zurückrollen bleibt eine Handlung per SSH
SNAPPER_PLUGIN = Path("/usr/lib/zypp/plugins/commit/snapper-zypp-plugin")
SNAPPER_ROOT_CONFIG = Path("/etc/snapper/configs/root")
SNAPPER_TIMEOUT = 30


def snapper_active() -> bool:
    """Legt zypper vor dem Einspielen einen Snapshot des Wurzeldateisystems an? Ohne Abfrage, nur vorhandene Dateien."""
    return SNAPPER_PLUGIN.exists() and SNAPPER_ROOT_CONFIG.exists()


def snapshots() -> list[dict] | None:
    """Snapshots der Konfiguration root laut `snapper --jsonout list`; None ohne Auskunft (kein snapper, kein root)."""
    try:
        p = subprocess.run(["snapper", "--jsonout", "-c", "root", "list"], capture_output=True, text=True,
                           timeout=SNAPPER_TIMEOUT)
        data = json.loads(p.stdout) if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    entries = data.get("root") if isinstance(data, dict) else None
    return [e for e in entries if isinstance(e, dict) and isinstance(e.get("number"), int)] if isinstance(entries, list) else None


def latest_snapshot() -> int | None:
    """Höchste Snapshot-Nummer vor dem Einspielen; None ohne Auskunft."""
    found = snapshots()
    return max((e["number"] for e in found), default=0) if found is not None else None


def snapshot_before_apply(previous: int | None) -> int | None:
    """Der Snapshot, den das zypp-Plugin vor dem eben abgeschlossenen Einspielen angelegt hat: der erste vom Typ
    „pre“ mit Beschreibung „zypp(…)“ nach `previous`. None, wenn nicht feststellbar."""
    if previous is None:
        return None
    found = snapshots() or []
    numbers = [e["number"] for e in found if e["number"] > previous and e.get("type") == "pre"
               and str(e.get("description", "")).startswith("zypp(")]
    return min(numbers) if numbers else None
