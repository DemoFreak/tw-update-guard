# SPDX-License-Identifier: GPL-3.0-or-later
"""Eigene Prüfungen (`[[checks]]`) und vorab definierte Befehle (`[[commands]]`) ausführen.

Was läuft, steht nur in der Konfigurationsdatei: als Liste ohne Shell, mit absolutem Pfad. Aus dem Chat kommt nie
ein Befehl oder ein Argument, nur die Kennung eines Eintrags (`key`). Gestartet wird im Hintergrund, damit der Bot
ansprechbar bleibt; immer nur eines zur Zeit (`State.job`, siehe `busy`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time

from . import state
from .config import Check, Command, Config
from .i18n import tr

log = logging.getLogger(__name__)

# Vom Ende der Ausgabe so viel behalten; mehr zeigt die Nachricht ohnehin nicht
OUTPUT_KEEP = 6000
# Wer mehr schreibt, wird abgebrochen (z. B. ein Programm in einer Endlosschleife)
OUTPUT_MAX = 10 * 1024 * 1024
POLL_SECONDS = 0.1
KILL_WAIT = 3
ENVIRONMENT = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
               "SYSTEMD_PAGER": "", "PAGER": "cat", "TERM": "dumb"}
_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b.")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def key(entry: Check | Command) -> str:
    """Kennung eines Eintrags für die Schaltflächen: Ein Knopf gilt nur für genau diesen Befehl, nicht für einen
    inzwischen geänderten gleichen Namens."""
    parts = [type(entry).__name__, entry.name, entry.command, getattr(entry, "fix", [])]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:16]


def find(entries: list, wanted: str) -> Check | Command | None:
    return next((entry for entry in entries if key(entry) == wanted), None)


def clean(raw: bytes) -> str:
    """Ausgabe als Text ohne Farbcodes und Steuerzeichen, gekürzt auf das Ende."""
    text = _ESCAPES.sub("", raw.decode("utf-8", "replace")).replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", text).strip()[-OUTPUT_KEEP:]


def _kill(p: subprocess.Popen) -> bool:
    """Den Befehl samt seinen Kindprozessen beenden (eigene Sitzung, siehe `execute`).

    False, wenn er nicht endet: Ein Prozess, der im Kernel hängt (z. B. auf einem toten Netzlaufwerk), überlebt auch
    SIGKILL. Darauf zu warten sperrte über die Reservierung Einspielen und Neustart.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            pass
        try:
            p.wait(KILL_WAIT)
        except subprocess.TimeoutExpired:
            continue
    return p.returncode is not None


def execute(command: list[str], timeout: float) -> dict:
    """Einen Befehl ausführen: {"rc", "output", "seconds", "error"}; `rc` ist None, wenn er nicht zu Ende lief.

    Wirft nichts: Kann er nicht laufen, ist das ein Ergebnis wie jedes andere (z. B. /tmp voll).
    """
    try:
        return _execute(command, timeout)
    except (OSError, ValueError) as e:
        return {"rc": None, "output": "", "seconds": 0.0, "error": tr("nicht gestartet: {error}", error=e)}


def _execute(command: list[str], timeout: float) -> dict:
    """Die Ausgabe geht in eine Datei statt in eine Pipe: Ein zurückgelassener Hintergrundprozess, der sie offen
    hält, blockiert so nicht."""
    start = time.monotonic()
    error, rc = "", None
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, cwd="/",
                             env=ENVIRONMENT, start_new_session=True)
        while rc is None and not error:
            try:
                rc = p.wait(POLL_SECONDS)
            except subprocess.TimeoutExpired:
                if time.monotonic() - start > timeout:
                    error = tr("nach {n} s abgebrochen", n=f"{timeout:.0f}")
                elif os.fstat(out.fileno()).st_size > OUTPUT_MAX:
                    error = tr("abgebrochen, zu viel Ausgabe")
        if error and not _kill(p):
            error += ", " + tr("Prozess {pid} lässt sich nicht beenden", pid=p.pid)
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - 4 * OUTPUT_KEEP))
        output = clean(out.read())
    return {"rc": rc, "output": output, "seconds": round(time.monotonic() - start, 1), "error": error}


def passed(result: dict) -> bool:
    return result.get("rc") == 0


def outcome(result: dict) -> str:
    """Kurz, wie es ausging: „Exit-Code 1“ oder der Grund des Abbruchs."""
    return result.get("error") or tr("Exit-Code {rc}", rc=result.get("rc"))


def _run_check(check: Check) -> dict:
    result = execute(check.command, check.timeout)
    log.log(logging.INFO if passed(result) else logging.WARNING, tr("Prüfung %s: %s"), check.name, outcome(result))
    return result


def _note_check(st: state.State, check: Check, result: dict, now: float) -> bool:
    """Ergebnis einer Prüfung eintragen; True, wenn sie neu fehlschlägt."""
    known = st.check_failures.get(key(check))
    if passed(result):
        st.check_failures.pop(key(check), None)
        return False
    st.check_failures[key(check)] = {**result, "name": check.name, "at": now, "since": (known or {}).get("since", now)}
    return known is None


def work(cfg: Config, job: dict) -> None:
    """Den reservierten Auftrag abarbeiten und das Ergebnis in den Zustand schreiben (läuft im Hintergrund).

    `job_report` sagt dem Bot, dass etwas zu zeigen ist: mit Ton (`alert`, Kennungen der Prüfungen) und in
    welcher Ansicht. Er löscht es erst,
    wenn es angekommen ist (`Bot.pump`).
    """
    report: dict = {}
    last: dict = {}
    failures: list[tuple[Check, dict]] = []
    try:
        kind = job["kind"]
        if kind == "command":
            entry = find(cfg.commands, job["key"])
            result = execute(entry.command, entry.timeout)
            log.info(tr("Befehl %s: %s nach %s s"), entry.name, outcome(result), result["seconds"])
            last = {**result, "name": entry.name}
            report = {"view": "result"}
        else:
            checks = [c for c in cfg.checks if job["key"] in ("*", key(c))]
            fixed = None
            if kind == "fix":
                fixed = execute(checks[0].fix, checks[0].fix_timeout)
                log.info(tr("Abhilfe für %s: %s nach %s s"), checks[0].name, outcome(fixed), fixed["seconds"])
            failures = [(c, _run_check(c)) for c in checks]
            if job.get("by"):  # von Hand: das Ergebnis zeigen, auch wenn alles in Ordnung ist
                lines = [f"{'✅' if passed(r) else '🔴'} {c.name}" + ("" if passed(r) else f": {outcome(r)}")
                         for c, r in failures]
                last = {"name": checks[0].name if len(checks) == 1 else tr("Vordefinierte Prüfungen"),
                        "rc": 0 if all(passed(r) for _, r in failures) else 1, "error": "",
                        "seconds": sum(r["seconds"] for _, r in failures), "output": "\n".join(lines)}
                if fixed:
                    last = {**fixed, "name": checks[0].name, "after": lines[0]}
                report = {"view": "result"}
    except Exception as e:
        log.exception(tr("Auftrag fehlgeschlagen"))
        last = {"name": job.get("name", ""), "rc": None, "error": str(e), "output": "", "seconds": 0.0}
        report = {"view": "result"} if job.get("by") else {}
    finally:
        now = time.time()
        with state.locked(cfg.state_dir) as st:
            # Kennungen, für die der Ton noch aussteht; ausgeblendete und behobene zählen nicht mehr
            alert = [k for k in st.job_report.get("alert") or [] if k in st.check_failures]
            for c, r in failures:
                # Von Hand gestartet sieht man das Ergebnis gerade; mit Ton nur, was ungefragt auffällt
                if _note_check(st, c, r, now) and not job.get("by"):
                    alert.append(key(c))
            if st.job.get("id") == job["id"]:
                st.job = {}
            if last:
                st.last_run = {**last, "kind": job["kind"], "key": job["key"], "by": job.get("by", ""), "at": now}
            # Was der Bot vom vorigen Auftrag noch nicht zeigen konnte, bleibt stehen
            view = report.get("view") or st.job_report.get("view", "")
            st.job_report = {"view": view, "alert": alert, "at": now} if view or alert else {}


def start(cfg: Config, job: dict) -> threading.Thread:
    thread = threading.Thread(target=work, args=(cfg, job), name="twguard-job", daemon=True)
    thread.start()
    return thread
