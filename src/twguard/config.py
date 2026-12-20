# SPDX-License-Identifier: GPL-3.0-or-later
"""Konfiguration aus /etc/twguard/config.toml."""

from __future__ import annotations

import json
import os
import socket
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .i18n import LANGUAGES, tr
from .rules import Rules

DEFAULT_PATH = Path("/etc/twguard/config.toml")
DEFAULT_STATE_DIR = Path("/var/lib/twguard")


@dataclass
class Escalation:
    # Keine Erinnerungen in diesem Zeitraum (Ortszeit); leer = immer
    quiet_hours: str = "22:00-08:00"
    # Stufen [ab Alter in Stunden, Abstand in Stunden]
    ladder: list[list[float]] = field(default_factory=lambda: [[0, 24], [48, 8], [120, 3], [240, 1]])
    # Für vorübergehende Fehler (Repo nicht erreichbar): erst nach einem Tag melden
    ladder_error: list[list[float]] = field(default_factory=lambda: [[24, 24], [72, 6]])
    max_snoozes: int = 2
    max_snooze_hours: int = 72
    stale_after_hours: int = 72


@dataclass
class Update:
    # Git-Arbeitskopie auf dem Server, aus der /update den neuen Stand holt; leer = abgeschaltet
    repo: str = ""
    branch: str = "main"


@dataclass
class Briefing:
    # Uhrzeit (Ortszeit, bis 18:00) der täglichen Zusammenfassung; leer = keine
    at: str = "08:00"
    # Ohne Ton senden, solange nichts offen ist
    silent: bool = True


@dataclass
class Services:
    # Diese Dienste bietet twguard nicht zum Neustart an (Muster); ["*"] schaltet das Angebot ab
    exclude: list[str] = field(default_factory=lambda: [
        "dbus*", "systemd-*", "user@*", "getty@*", "serial-getty@*", "display-manager*",
        "NetworkManager*", "wicked*", "network*", "auditd"])
    # Diese Dienste starten bei „Alle“ zuerst neu; die übrigen, sobald deren Neustart ein Ergebnis hat (auch bei
    # einem Fehler, die Meldung nennt ihn). Dienste, die eine
    # Datenbank nutzen, ohne systemd das mit After= zu sagen, finden sie so beim Start vor (Muster)
    first: list[str] = field(default_factory=lambda: [
        "mariadb*", "mysql*", "postgresql*", "redis*", "memcached*"])


@dataclass
class Check:
    """Eigene Prüfung `[[checks]]`: Exit-Code 0 heißt in Ordnung; `fix` ist eine Abhilfe, nur auf Knopfdruck."""

    name: str
    command: list[str]
    fix: list[str] = field(default_factory=list)
    timeout: int = 20
    fix_timeout: int = 60


@dataclass
class Command:
    """Vorab definierter Befehl `[[commands]]` für /run; `confirm = false` nur für Befehle, die nichts ändern."""

    name: str
    command: list[str]
    timeout: int = 60
    confirm: bool = True


NAME_MAX = 40
TIMEOUT_MAX = 600  # auch für alle Prüfungen zusammen: so lange warten Einspielen und Neustarts höchstens darauf
JOBS_MAX = 30

MODES = ("observe", "auto")


def trusted(fd: int, path: Path) -> bool:
    """Kann nur root (bzw. der eigene Benutzer) bestimmen, was in der Konfigurationsdatei steht?

    Sonst könnte jemand, der sie oder ihr Verzeichnis ändern darf, über den Bot Befehle als root ausführen.
    """
    return all(s.st_uid in (0, os.geteuid()) and not s.st_mode & 0o022 for s in (os.fstat(fd), path.resolve().parent.stat()))


@dataclass
class Config:
    token: str = ""
    chat_id: int = 0
    allowed_user_ids: list[int] = field(default_factory=list)
    # /help an alle: nur dieser Bot schickt die ganze Befehlsliste, die übrigen eine Zeile
    help_full: bool = False
    # Warnung im Journal, wenn mehr Abruf- und Sendefehler je Stunde auftreten; 0 = nie
    max_errors_per_hour: int = 10
    hostname: str = field(default_factory=socket.gethostname)
    dup_args: list[str] = field(default_factory=list)
    report_routine: bool = True
    # observe: nur prüfen und melden; auto: Routine-Updates einspielen
    mode: str = "observe"
    # Sprache der Telegram-Ausgabe (i18n.LANGUAGES)
    language: str = "en"
    state_dir: Path = DEFAULT_STATE_DIR
    rules: Rules = field(default_factory=Rules)
    escalation: Escalation = field(default_factory=Escalation)
    update: Update = field(default_factory=Update)
    briefing: Briefing = field(default_factory=Briefing)
    services: Services = field(default_factory=Services)
    checks: list[Check] = field(default_factory=list)
    commands: list[Command] = field(default_factory=list)
    # Warum eigene Prüfungen und Befehle abgeschaltet sind (Eintrag fehlerhaft, Datei nicht nur von root änderbar)
    jobs_error: str = ""

    @property
    def observe(self) -> bool:
        return self.mode != "auto"


def resolve_path(path: str | Path | None = None) -> Path:
    return Path(path or os.environ.get("TWGUARD_CONFIG") or DEFAULT_PATH)


def _defaults() -> dict[str, dict]:
    """Die Vorgaben im Programm, gegliedert wie die Konfigurationsdatei."""
    cfg = Config()
    return {
        "telegram": {"token": cfg.token, "chat_id": cfg.chat_id, "allowed_user_ids": cfg.allowed_user_ids,
                     "help_full": cfg.help_full, "max_errors_per_hour": cfg.max_errors_per_hour},
        "general": {"hostname": cfg.hostname, "dup_args": cfg.dup_args, "report_routine": cfg.report_routine,
                    "mode": cfg.mode, "language": cfg.language, "state_dir": str(cfg.state_dir)},
        "rules": asdict(cfg.rules),
        "escalation": asdict(cfg.escalation),
        "update": asdict(cfg.update),
        "briefing": asdict(cfg.briefing),
        "services": asdict(cfg.services),
    }


def changed_values(path: str | Path | None = None) -> dict[str, dict]:
    """Was in der Datei steht und von den Vorgaben abweicht; alles Übrige kann entfallen."""
    with open(resolve_path(path), "rb") as f:
        data = tomllib.load(f)
    defaults = _defaults()
    changed = {}
    for section, values in data.items():
        if isinstance(values, list):  # [[checks]], [[commands]]: dafür gibt es keine Vorgaben
            if values:
                changed[section] = values
            continue
        known = defaults.get(section, {})
        different = {k: v for k, v in values.items() if k not in known or v != known[k]}
        if different:
            changed[section] = different
    return changed


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def to_toml(sections: dict[str, dict]) -> str:
    blocks = []
    for section, values in sections.items():
        tables = [(f"[[{section}]]", v) for v in values] if isinstance(values, list) else [(f"[{section}]", values)]
        for header, table in tables:
            blocks.append("\n".join([header, *(f"{key} = {_toml_value(value)}" for key, value in table.items())]))
    return "\n\n".join(blocks) + "\n" if blocks else ""


def _jobs(path: Path, section: str, kind: type, entries) -> list:
    """`[[checks]]` bzw. `[[commands]]` lesen und streng prüfen: Hier stehen Befehle, die als root laufen."""
    def wrong(name, problem: str) -> ValueError:
        return ValueError(tr("{path}: [[{section}]] {name}: {problem}", path=path, section=section, name=name or "?",
                             problem=problem))

    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise wrong("", tr("muss mit doppelten Klammern stehen"))
    found = []
    for values in entries:
        name = values.get("name")
        try:
            entry = kind(**values)
        except TypeError as e:
            raise wrong(name, str(e)) from e
        if not isinstance(name, str) or not name.strip() or len(name) > NAME_MAX or not name.isprintable():
            raise wrong(name, tr("name fehlt oder ist länger als {n} Zeichen", n=NAME_MAX))
        if name in (e.name for e in found):
            raise wrong(name, tr("name ist doppelt"))
        for key in ("command", "fix"):
            command = getattr(entry, key, [])
            if key == "fix" and command == []:
                continue
            if (not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command)
                    or not command[0].startswith("/") or any("\0" in part for part in command)):
                raise wrong(name, tr("{key} muss eine Liste sein, zuerst das Programm mit absolutem Pfad", key=key))
        for key in ("timeout", "fix_timeout"):
            value = getattr(entry, key, 1)
            if type(value) is not int or not 1 <= value <= TIMEOUT_MAX:
                raise wrong(name, tr("{key} muss zwischen 1 und {n} liegen", key=key, n=TIMEOUT_MAX))
        if type(getattr(entry, "confirm", True)) is not bool:
            raise wrong(name, tr("confirm muss true oder false sein"))
        found.append(entry)
    if len(found) > JOBS_MAX:
        raise wrong("", tr("höchstens {n} Einträge", n=JOBS_MAX))
    if kind is Check and sum(c.timeout for c in found) > TIMEOUT_MAX:
        raise wrong("", tr("timeout aller Prüfungen zusammen höchstens {n}", n=TIMEOUT_MAX))
    return found


def _load_jobs(path: Path, data: dict, safe: bool) -> tuple[list[Check], list[Command], str]:
    """Prüfungen, Befehle und warum sie abgeschaltet sind. Ein Fehler hier schaltet nur sie ab: Updates, Meldungen
    und das OTA-Update dürfen an einem Tippfehler in einer Zusatzfunktion nicht scheitern."""
    checks, commands = data.get("checks", []), data.get("commands", [])
    if not checks and not commands:
        return [], [], ""
    if not safe:
        return [], [], tr("nicht nur root kann {path} oder ihr Verzeichnis ändern", path=path)
    try:
        return _jobs(path, "checks", Check, checks), _jobs(path, "commands", Command, commands), ""
    except ValueError as e:
        return [], [], str(e)


def load(path: str | Path | None = None) -> Config:
    path = resolve_path(path)
    with open(path, "rb") as f:
        data = tomllib.load(f)
        safe = trusted(f.fileno(), path)
    checks, commands, jobs_error = _load_jobs(path, data, safe)
    tg = data.get("telegram", {})
    general = data.get("general", {})
    try:
        cfg = Config(
            token=tg.get("token", ""),
            chat_id=int(tg.get("chat_id", 0)),
            allowed_user_ids=[int(x) for x in tg.get("allowed_user_ids", [])],
            help_full=bool(tg.get("help_full", False)),
            max_errors_per_hour=int(tg.get("max_errors_per_hour", Config.max_errors_per_hour)),
            hostname=general.get("hostname") or socket.gethostname(),
            dup_args=list(general.get("dup_args", [])),
            report_routine=bool(general.get("report_routine", True)),
            mode=general.get("mode", "observe"),
            language=general.get("language", "en"),
            state_dir=Path(os.environ.get("TWGUARD_STATE_DIR") or general.get("state_dir") or DEFAULT_STATE_DIR),
            rules=Rules(**data.get("rules", {})),
            escalation=Escalation(**data.get("escalation", {})),
            update=Update(**data.get("update", {})),
            briefing=Briefing(**data.get("briefing", {})),
            services=Services(**data.get("services", {})),
            checks=checks,
            commands=commands,
            jobs_error=jobs_error,
        )
    except TypeError as e:
        raise SystemExit(tr("{path}: unbekannter Eintrag ({error})", path=path, error=e)) from e
    if cfg.mode not in MODES:
        raise SystemExit(tr("{path}: {key} muss einer von {allowed} sein, nicht {value}", path=path, key="mode",
                            allowed=", ".join(MODES), value=repr(cfg.mode)))
    if cfg.language not in LANGUAGES:
        raise SystemExit(tr("{path}: {key} muss einer von {allowed} sein, nicht {value}", path=path, key="language",
                            allowed=", ".join(LANGUAGES), value=repr(cfg.language)))
    return cfg
