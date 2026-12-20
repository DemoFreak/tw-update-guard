# SPDX-License-Identifier: GPL-3.0-or-later
"""Zustandsnachricht und Ereignisse.

Je Server gibt es genau eine Zustandsnachricht (Thema "state"): alle offenen Punkte, was gerade läuft,
Hinweise, und als einzige Nachricht Schaltflächen. `render` baut sie aus dem Zustand neu auf und fragt
dabei nichts ab (kein Telegram, zypper oder systemctl); was der Bot dafür wissen muss (logind,
Sperrbesitzer), legt er vorher im Zustand ab.

Ereignisse (`event`) sind kurze Zeilen ohne Schaltflächen, die nachvollziehbar machen, was geschah.
Prüflauf und Update schreiben sie nur in den Zustand; gesendet wird alles vom Bot.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import time
from dataclasses import dataclass
from html import escape, unescape
from typing import Sequence

from . import busy, details, jobs, state
from .config import Config
from .i18n import tr, trn
from .notify import (ICONS, UNVERIFIED, clip, ladder_for, level, lingering_line, mode_value, service_buttons,
                     single_service_buttons,
                     shutdown_planned, stamp, title)
from .state import Issue, PendingPlan, State, pending_plan
from .telegram import Buttons

TOPIC = "state"
# Telegram erlaubt 4096 Zeichen; HTML-Auszeichnungen zählen hier mit, das lässt Reserve
TEXT_LIMIT = 3800
DETAIL_LIMIT = 1200
UPDATE_COMMITS = 5


@dataclass(frozen=True)
class Panel:
    text: str
    buttons: Buttons
    # Inhalt ohne die Uhrzeit „Stand“: Ändert er sich, muss die Nachricht nachgeführt werden
    digest: str
    # Dasselbe für die Übersicht, auch wenn gerade Details gezeigt werden
    overview: str


def event(st: State, text: str, loud: bool = False, chat_id: int | None = None, now: float | None = None) -> None:
    """Ereignis zur Zustellung vormerken; mit `loud` kommt es mit Ton (etwas ist schiefgegangen).

    Jedes Ereignis passt allein in eine Nachricht. Ein zu langes wird als Klartext gekürzt, nicht im
    HTML: so bleibt kein Tag offen.
    """
    now = now or time.time()
    if len(text) > TEXT_LIMIT:
        plain = unescape(re.sub(r"<[^>]*>", "", text))
        text = clip_escaped(plain, TEXT_LIMIT - 200) + "\n" + tr("(gekürzt, siehe journalctl)")
    st.outbox.append({"id": f"{now:.6f}-{os.getpid()}-{len(st.outbox)}", "chat_id": chat_id, "message_id": None,
                      "at": now, "text": text, "loud": loud})


def clip_escaped(plain: str, limit: int) -> str:
    """Klartext für HTML maskieren und so kürzen, dass das Ergebnis höchstens `limit` Zeichen hat.

    Erst maskieren, dann kürzen: Maskieren verlängert den Text („<“ wird „&lt;“). Gekürzt wird an einer
    Zeilengrenze, sonst ohne ein angeschnittenes Entity.
    """
    text = escape(plain)
    if len(text) <= limit:
        return text
    cut = text[:limit - 2]
    if "\n" in cut:
        cut = cut.rsplit("\n", 1)[0]
    return re.sub(r"&[^;\s]*$", "", cut) + "\n…"


def clip_tail(plain: str, limit: int) -> str:
    """Wie `clip_escaped`, behält aber das Ende: Dort steht bei Befehlen meist die Ursache."""
    text = escape(plain)
    if len(text) <= limit:
        return text
    cut = text[-(limit - 2):]
    newline = cut.find("\n")
    # An einer nahen Zeilengrenze, sonst ohne den Rest eines angeschnittenen Entity
    cut = cut[newline + 1:] if 0 <= newline < 300 else re.sub(r"^[#\w]{0,5};", "", cut)
    return "…\n" + cut


def line(host: str, icon: str, text: str) -> str:
    """Ereigniszeile: Symbol, Server, Text."""
    return f"{icon} <b>{escape(host)}</b>: {text}"


def _digest(text: str, buttons: Buttons) -> str:
    return hashlib.sha256(json.dumps([text, buttons], ensure_ascii=False).encode()).hexdigest()[:16]


def _issue_block(st: State, issue: Issue, now: float, cfg: Config) -> list[str]:
    current = level((now - issue.since) / 3600, ladder_for(issue.kind, cfg.escalation)) or 0
    head = f"{ICONS[min(current, len(ICONS) - 1)]} <b>{title(issue.kind)}</b> " + tr("seit {when}", when=stamp(issue.since))
    if issue.snoozed_until > now:
        head += " · " + tr("aufgeschoben bis {when}", when=stamp(issue.snoozed_until))
    lines = [head]
    if issue.kind == "services":
        lines.append(escape(clip(", ".join(st.restart_services), 600)))
    elif issue.kind == "manual":
        lines += _plan_lines(pending_plan(st), st.snapshots)
    elif issue.kind == "apply-failed":
        lines.append(escape(clip(issue.detail, 600)))
        lines.append(tr("Bitte per SSH nachsehen (journalctl -u twguard-check), danach „Behoben“."))
    # Rückweg nach dem eigenen Einspielen, solange es darauf ankommt (Freigabehilfe, Hannes 2026-12-17)
    if issue.kind in ("apply-failed", "reboot") and st.last_snapshot.get("number"):
        lines.append(tr("↩️ Snapshot vor dem Einspielen: #{n}. Zurück: <code>snapper rollback {n}</code>, danach neu "
                        "starten (nur das System; /var, /home, /srv bleiben).", n=st.last_snapshot["number"]))
    elif issue.kind in ("error", "stale"):
        lines.append(escape(clip(issue.detail, 600)))
    return lines


def _plan_lines(plan: PendingPlan | None, rollback: bool = False) -> list[str]:
    """Inhalt zu einem ausstehenden Plan, gleich ob er Freigabe braucht oder nur beobachtet wird."""
    if plan is None:
        return []
    lines = [escape(clip(plan.summary, 300))] if plan.summary else []
    if plan.reasons:
        lines.append(escape(clip(plan.reasons, DETAIL_LIMIT)))
    if plan.needs_approval and not plan.approvable:
        lines.append(tr("Bitte per SSH lösen (zypper dup). „Details“ zeigt den Konflikt."))
    if rollback and plan.approvable:
        # Freigabehilfe (Hannes, 2026-12-17): der Weg zurück, wenn etwas schiefgeht
        lines.append("↩️ " + tr("Vor dem Einspielen legt snapper einen Snapshot an; das System lässt sich zurückrollen."))
    return lines


def _plan_buttons(plan: PendingPlan) -> list[tuple[str, str]]:
    row = [("📋 Details", "details")]
    if plan.approvable:
        label = tr("✅ Freigeben") if plan.needs_approval else tr("▶️ Diesmal einspielen")
        row.insert(0, (label, f"approve:{plan.fingerprint}"))
    return row


CHECK_PHASES = {
    "queued": lambda d: tr("🔄 Prüfung startet …"),
    "refresh": lambda d: tr("🔄 Prüfung läuft: Repos auffrischen"),
    "dry-run": lambda d: tr("🔄 Prüfung läuft: Probelauf"),
    "wait-zypp": lambda d: tr("⏳ Prüfung wartet auf die Paketverwaltung: {holder}", holder=escape(d)),
    "wait-restart": lambda d: tr("⏳ Einspielen wartet: {reason}", reason=escape(d)),
    "apply": lambda d: tr("⏳ Spielt ein: {summary}", summary=escape(d)),
}


def _running_lines(st: State) -> list[str]:
    """Was gerade läuft; mit Schaltfläche nur der geplante Neustart (Abbrechen)."""
    lines = []
    check = st.activity.get("check")
    if check:
        lines.append(CHECK_PHASES.get(check.get("phase"), CHECK_PHASES["queued"])(check.get("detail", "")))
        if check.get("phase") == "queued" and st.approved_fingerprint:
            lines[-1] = tr("⏳ Freigegeben, Prüfung und Einspielen starten …")
    if st.restart_request:
        lines.append(tr("🔁 Dienste werden neu gestartet: {services}",
                        services=escape(", ".join(st.restart_request.get("services", [])))))
        if st.restart_request.get("later"):
            lines[-1] += " " + tr("(danach: {services})", services=escape(", ".join(st.restart_request["later"])))
        if st.restart_request.get("overdue"):
            lines[-1] += " " + tr("(dauert ungewöhnlich lange, systemd arbeitet noch daran)")
    if st.update_request:
        # Ohne die Frist wirkt ein Bot, der nicht startet, bis zum Zurückrollen einfach tot
        request = st.update_request
        lines.append(tr("⬆️ Update von twguard auf {commit} läuft, der Bot antwortet so lange nicht. Tests und "
                        "Installation dauern einige Minuten, danach wartet twguard bis zu {seconds} s auf den neuen "
                        "Bot. Meldet er sich nicht oder schlägt die Installation fehl, wird die ursprüngliche Version "
                        "wiederhergestellt.", commit=escape(request.get("label") or request.get("commit", "")[:12]),
                        seconds=request.get("wait", 90)))
    if state.alive(st.job):
        lines.append("⚙️ " + tr("Läuft: {name}", name=escape(st.job.get("name", ""))))
    if st.shutdown:
        lines.append(("🔁 " if shutdown_planned(st) else "❔ ") + busy.planned_text(st.shutdown))
    # Der eigene Prüflauf steht schon mit seiner Phase da; als „belegt“ wirkte er, als warte er auf sich selbst
    if st.zypp_holder and not busy.own_holder(st.zypp_holder) and (check or {}).get("phase") != "wait-zypp":
        lines.append(tr("🔒 Paketverwaltung belegt: {holder}. Prüfen und Einspielen warten darauf.",
                        holder=escape(st.zypp_holder)))
    return lines


def _hint_lines(cfg: Config, st: State, configured_mode: str) -> list[str]:
    lines = []
    if st.unverified:
        lines.append("❔ " + tr("Seit dem Boot noch nicht abgefragt: {what} (zypper gibt noch keine Auskunft)",
                               what=", ".join(UNVERIFIED[k]() for k in st.unverified if k in UNVERIFIED)))
    lines += [lingering_line(name, procs) for name, procs in st.lingering.items()]
    lines += [("🔴 " + tr("{service} läuft nach dem Neustart nicht ({state})", service=escape(name),
                          state=escape(s["state"]))) if s.get("state") else
              ("⚠️ " + tr("{service} schreibt seit dem Neustart Fehler ({after} in {seconds} s, davor {before})",
                          service=escape(name), after=s.get("after", 0), seconds=s.get("seconds", 0),
                          before=s.get("before", 0))) for name, s in st.restart_suspects.items()]
    lines += ["🔴 " + tr("Prüfung „{name}“ fehlgeschlagen ({outcome})", name=escape(f["name"]),
                          outcome=escape(clip(jobs.outcome(f), 200))) for f in st.check_failures.values()]
    if cfg.jobs_error:
        lines.append("⚠️ " + tr("Vordefinierte Prüfungen und Befehle sind aus: {reason}", reason=escape(clip(cfg.jobs_error, 400))))
    if cfg.mode != configured_mode:
        lines.append("⚙️ " + tr("Modus {mode} bis zum nächsten Neustart des Bots, in der Konfiguration {configured}.",
                               mode=mode_value(cfg.mode), configured=mode_value(configured_mode)))
    return lines


def _offer_lines(st: State) -> list[str]:
    offer = st.update_offer
    if not offer:
        return []
    commits = offer.get("commits", [])
    shown = "\n".join(commits[:UPDATE_COMMITS])
    if len(commits) > UPDATE_COMMITS:
        shown += "\n" + tr("… und {n} weitere", n=len(commits) - UPDATE_COMMITS)
    return [tr("⬆️ twguard {target} verfügbar, {n} neue Commits (läuft mit {commit}):", target=escape(offer.get("label", "")),
               n=len(commits), commit=escape(offer.get("running", ""))), f"<pre>{escape(clip(shown, 800))}</pre>"]


def _buttons(cfg: Config, st: State, now: float) -> Buttons:
    """Schaltflächen aller offenen Punkte; jede gehört zu dieser einen Nachricht."""
    rows: Buttons = []
    plan = pending_plan(st)
    if plan:
        rows.append(_plan_buttons(plan))
    if shutdown_planned(st):
        rows.append([(tr("✖️ Neustart abbrechen") if busy.Shutdown(**st.shutdown).reboot
                      else tr("✖️ Herunterfahren abbrechen"), "cancel")])
    elif "reboot" in st.issues:
        rows.append([(tr("🔁 Neu starten"), "reboot")])
    if "services" in st.issues and st.restart_services:
        rows += service_buttons(st.restart_services)
    rows += [[(tr("🔁 {service} erneut neu starten", service=name), f"restart:{name}"), (tr("📋 Log-Details {service}", service=name), f"unit:{name}")]
             for name in st.restart_suspects
             if len(f"restart:{name}".encode()) <= 64 and name not in st.restart_services]  # sonst doppelt (R8)
    rows += [[(tr("📋 Ausgabe {name}", name=f["name"]), f"failed:{k}")] for k, f in st.check_failures.items()]
    if "apply-failed" in st.issues:
        rows.append([(tr("✅ Behoben"), "resolved:apply-failed")])
    if st.update_offer:
        rows.append([(tr("⬆️ Einspielen"), f"update:{st.update_offer['target']}"), (tr("✖️ Verwerfen"), "dismiss")])
    general = [(tr("🔄 Jetzt prüfen"), "check")]
    if not plan and (st.last_plan.get("rows") or st.last_plan.get("problems")):
        general.append(("📋 Details", "details"))
    if cfg.commands or cfg.checks:
        general.append((tr("🧰 Erweitert"), "commands"))
    if st.issues:
        # Nur, wenn es etwas bewirkt: Ein Punkt würde noch erinnern (nicht schon still, nicht durch einen geplanten
        # Neustart ersetzt). Name sagt, was er tut (Hannes: „1 Tag später“ war unklar)
        reminding = [i for i in st.issues.values()
                     if i.snoozed_until <= now and not (i.kind == "reboot" and shutdown_planned(st))]
        if reminding:
            general.append((tr("🔕 Bis morgen still"), "later:24"))
    # Was der Bot gerade abweisen würde, gar nicht erst anbieten; es kommt wieder, sobald es frei ist
    # Erst ausblenden, dann umbrechen: höchstens zwei allgemeine Knöpfe je Zeile, sonst schneidet Telegram auf dem
    # Telefon die Beschriftung ab (Hannes: „Quiet until …“)
    shown = [[button for button in row if busy.allowed(button[1], st)] for row in rows]
    general = [button for button in general if busy.allowed(button[1], st)]
    return [row for row in shown if row] + [general[i:i + 2] for i in range(0, len(general), 2)]


def _head(cfg: Config, st: State, now: float, briefing: bool) -> str:
    host = f"<b>{escape(cfg.hostname)}</b>"
    if st.issues:
        count = trn("{n} offener Punkt", "{n} offene Punkte", len(st.issues))
        return f"{'☀️' if briefing else '⚠️'} {host}: {count}"
    if pending_plan(st):  # ohne offene Punkte nur noch der beobachtete Plan
        return f"{'☀️' if briefing else '👀'} {host}: " + tr("Updates ausstehend (Beobachtungsmodus)")
    if st.check_failures or st.restart_suspects or cfg.jobs_error:
        return f"{'☀️' if briefing else '⚠️'} {host}: " + tr("nichts offen, aber Hinweise auf Probleme")
    # Ohne Auskunft von zypper ist „nichts offen“ keine Entwarnung
    icon = "☀️" if briefing else "❔" if st.unverified else "✅"
    return f"{icon} {host}: " + (tr("alles in Ordnung") if briefing else tr("nichts offen"))


def _footer(cfg: Config, st: State, kernel: str, booted: float) -> str:
    info = [tr("Letzte Prüfung {when}", when=stamp(st.last_check_ok)) if st.last_check_ok else tr("Noch keine Prüfung")]
    if kernel:
        info.append(tr("Kernel {kernel} seit {when}", kernel=escape(kernel), when=stamp(booted)))
    info.append(tr("Beobachtungsmodus") if cfg.observe else tr("Automatikmodus"))
    return " · ".join(info)


def render(cfg: Config, st: State, now: float, configured_mode: str = "", kernel: str = "", booted: float = 0.0,
           due: Sequence[Issue] = (), briefing: bool = False, view: str = "") -> Panel:
    """Die Zustandsnachricht; `due` sind die fälligen Erinnerungen, `view` z. B. "details:name:2"."""
    configured_mode = configured_mode or cfg.mode
    head = [_head(cfg, st, now, briefing)]
    if due:
        head.append("🔔 " + tr("Erinnerung: {titles}", titles=", ".join(title(i.kind) for i in due)))
    # Abschnitte als (vollständig, kurz); jede Zeile ist für sich abgeschlossenes HTML
    blocks: list[tuple[list[str], list[str]]] = []
    for issue in st.issues.values():
        if issue.kind == "reboot" and shutdown_planned(st):
            continue  # steht als „geplant“ unter dem, was läuft
        full = _issue_block(st, issue, now, cfg)
        blocks.append((full, [full[0], "<i>" + tr("(Text gekürzt, zu viele offene Punkte)") + "</i>"]))
    plan = pending_plan(st)
    if plan and not plan.needs_approval:
        # Ein Plan, der Freigabe braucht, steht schon als offener Punkt da (mit Eskalation)
        summary, *rest = _plan_lines(plan, st.snapshots) or [""]
        pending = ["👀 " + tr("Ausstehend: {plan}", plan=summary), *rest]
        blocks.append((pending, pending))
    offer = _offer_lines(st)
    if offer:
        blocks.append((offer, offer[:1]))
    for block in (_running_lines(st), _hint_lines(cfg, st, configured_mode)):
        if block:
            blocks.append((block, [clip_line(entry) for entry in block[:4]]))
    footer = _footer(cfg, st, kernel, booted)
    body = _fit(head, blocks, TEXT_LIMIT - len(footer) - 60)
    buttons = _buttons(cfg, st, now)
    overview = _digest(body + footer, buttons)
    if view.startswith("details"):
        text, buttons = details_page(cfg.hostname, st, view.partition(":")[2])
        return Panel(f"{text}\n\n<i>{tr('Stand {when}', when=stamp(now))}</i>", buttons, _digest(text, buttons), overview)
    confirm = confirm_page(cfg.hostname, st, view.partition(":")[2]) if view.startswith("confirm:") else None
    confirm = confirm or (unit_page(cfg.hostname, st, view.partition(":")[2]) if view.startswith("unit:") else None)
    confirm = confirm or (services_page(cfg.hostname, st) if view == "services" else None)
    confirm = confirm or jobs_page(cfg, st, view)
    if confirm:
        text, buttons = confirm
        return Panel(f"{text}\n\n<i>{tr('Stand {when}', when=stamp(now))}</i>", buttons, _digest(text, buttons), overview)
    text = f"{body}\n\n<i>{footer} · {tr('Stand {when}', when=stamp(now))}</i>"
    return Panel(text, buttons, overview, overview)


def clip_line(entry: str, limit: int = 300) -> str:
    """Eine Zeile mit Auszeichnung verkürzen: als Klartext, damit kein Tag offen bleibt."""
    if len(entry) <= limit:
        return entry
    return clip_escaped(unescape(re.sub(r"<[^>]*>", "", entry)).replace("\n", " "), limit)


def _fit(head: list[str], blocks: list[tuple[list[str], list[str]]], limit: int) -> str:
    """Kopf und Abschnitte bis `limit` Zeichen, ohne HTML zu zerschneiden.

    Reicht der Platz nicht, werden zuerst die längsten Abschnitte durch ihre Kurzform ersetzt (Titel
    bleiben sichtbar); reicht auch das nicht, entfallen die letzten Abschnitte mit einem Hinweis.
    """
    chosen = [full for full, _ in blocks]

    def text(parts: list[list[str]], more: bool = False) -> str:
        lines = list(head)
        for part in parts:
            lines += ["", *part]
        if more:
            lines += ["", "<i>" + tr("… weitere Angaben passen nicht in die Nachricht") + "</i>"]
        return "\n".join(lines)

    for index in sorted(range(len(blocks)), key=lambda i: -sum(len(x) for x in blocks[i][0])):
        if len(text(chosen)) <= limit:
            return text(chosen)
        chosen[index] = blocks[index][1]
    if len(text(chosen)) <= limit:
        return text(chosen)
    while chosen and len(text(chosen, more=True)) > limit:
        chosen.pop()
    return text(chosen, more=True)


def confirm_page(host: str, st: State, fingerprint: str) -> tuple[str, Buttons] | None:
    """Rückfrage vor dem Einspielen; None, wenn der Plan nicht mehr dieser oder nicht einspielbar ist.

    „Ja“ steht rechts neben „Abbrechen“: Ein zweiter Tipp an dieselbe Stelle wie „Freigeben“ bzw. „Diesmal
    einspielen“ (links oben) bricht ab, und wo vorher „Jetzt prüfen“ stand, steht nichts.
    """
    plan = pending_plan(st)
    if plan is None or not plan.approvable or plan.fingerprint != fingerprint:
        return None
    question = tr("Dieses Update jetzt einspielen?") if plan.needs_approval else tr("Diese Updates diesmal einspielen?")
    lines = [f"❓ <b>{escape(host)}</b>: {question}", "", *_plan_lines(plan, st.snapshots)]
    row = [(tr("✖️ Abbrechen"), "back"), (tr("✅ Ja, einspielen"), f"confirm:{fingerprint}")]
    return "\n".join(lines), [[button for button in row if busy.allowed(button[1], st)]]


def jobs_page(cfg: Config, st: State, view: str) -> tuple[str, Buttons] | None:
    """Ansichten der eigenen Prüfungen und Befehle; None, wenn `view` keine davon ist oder nicht mehr gilt.

    "commands": Liste; "ask:<art>:<kennung>": Rückfrage; "failed:<kennung>": Ausgabe einer fehlgeschlagenen Prüfung;
    "result": letztes von Hand gestartetes. Die Befehle selbst stehen mit in der Rückfrage: man sieht, was läuft.
    """
    kind, _, arg = view.partition(":")
    host = f"<b>{escape(cfg.hostname)}</b>"
    back = (tr("◀️ Zurück"), "back")
    rows: Buttons = []
    if kind == "commands" and (cfg.commands or cfg.checks):
        text = f"🧰 {host} · " + tr("Erweitert: vordefinierte Befehle und Prüfungen")
        single = [(f"▶️ {c.name}", f"run:{jobs.key(c)}") for c in cfg.commands]
        rows = [single[i:i + 2] for i in range(0, len(single), 2)]
        if cfg.checks:
            rows.append([(tr("🔎 Vordefinierte Prüfungen ausführen ({n})", n=len(cfg.checks)), "recheck:*")])
        if st.last_run:
            rows.append([(tr("📄 Letztes Ergebnis"), "result")])
        rows.append([back])
    elif kind == "ask":
        what, _, wanted = arg.partition(":")
        entry = jobs.find(cfg.checks if what == "fix" else cfg.commands, wanted)
        if entry is None or what == "fix" and not entry.fix:
            return None
        command = entry.fix if what == "fix" else entry.command
        question = tr("Abhilfe für „{name}“ ausführen?", name=escape(entry.name)) if what == "fix" else tr(
            "„{name}“ ausführen?", name=escape(entry.name))
        text = f"❓ {host}: {question}\n<pre>{clip_escaped(shlex.join(command), 1000)}</pre>"
        # Anders als bei der Freigabe kann „Ja“ unter dem Startknopf liegen; gegen den Doppeltipp hilft CONFIRM_MIN (F45)
        rows = [[(tr("✖️ Abbrechen"), "back"), (tr("✅ Ja, ausführen"), f"go:{what}:{wanted}")]]
    elif kind == "failed":
        failure = st.check_failures.get(arg)
        if failure is None:
            return None
        text = (f"🔴 {host} · {escape(failure['name'])}: {escape(clip(jobs.outcome(failure), 200))}\n"
                + tr("Geprüft {when}, fehlgeschlagen seit {since}", when=stamp(failure["at"]), since=stamp(failure["since"]))
                + f"\n<pre>{clip_tail(failure.get('output') or tr('(keine Ausgabe)'), 3000)}</pre>")
        check = jobs.find(cfg.checks, arg)
        if check and check.fix:
            rows.append([(tr("🛠 Abhilfe ausführen …"), f"ask:fix:{arg}")])
        if check:
            rows.append([(tr("🔄 Erneut prüfen"), f"recheck:{arg}")])
        rows.append([(tr("✅ Unkritisch, Hinweis ausblenden"), f"hush:{arg}")])
        rows.append([back])
    elif kind == "result" and st.last_run:
        run = st.last_run
        icon = "✅" if jobs.passed(run) else "🔴"
        what = tr("Abhilfe für „{name}“", name=escape(run["name"])) if run.get("kind") == "fix" else escape(run["name"])
        text = f"{icon} {host} · {what}"
        if run.get("kind") != "checks":
            text += f": {escape(clip(jobs.outcome(run), 200))}"
        text += "\n" + tr("{when}, {seconds} s, gestartet von {name}", when=stamp(run["at"]),
                         seconds=round(run.get("seconds", 0), 1), name=escape(run.get("by", "")))
        if run.get("after"):
            text += "\n" + tr("Prüfung danach: {result}", result=escape(clip(run["after"], 300)))
        text += f"\n<pre>{clip_tail(run.get('output') or tr('(keine Ausgabe)'), 2800)}</pre>"
        rows = [[(tr("🧰 Erweitert"), "commands"), back]] if cfg.commands or cfg.checks else [[back]]
    else:
        return None
    shown = ([button for button in row if busy.allowed(button[1], st)] for row in rows)
    return text, [row for row in shown if row]


def services_page(host: str, st: State) -> tuple[str, Buttons] | None:
    """Einzelknöpfe für die Dienste mit alten Dateien; None, wenn keine (mehr) anstehen oder gerade gesperrt."""
    if "services" not in st.issues or not st.restart_services:
        return None
    rows = single_service_buttons(st.restart_services)
    shown = [kept for kept in ([b for b in row if busy.allowed(b[1], st)] for row in rows) if kept]
    if not shown:
        return None
    text = f"🔧 <b>{escape(host)}</b>: " + tr("Dienste einzeln neu starten")
    return text, [*shown, [(tr("◀️ Zurück"), "back")]]


def unit_page(host: str, st: State, name: str) -> tuple[str, Buttons] | None:
    """`systemctl status` eines Dienstes, der nach dem Neustart Fehler schreibt; None, wenn der Hinweis weg ist.

    Die Ausgabe holt der Bot beim Druck und legt sie beim Hinweis ab (`render` fragt nichts ab).
    """
    suspect = st.restart_suspects.get(name)
    if suspect is None:
        return None
    output = suspect.get("status") or tr("systemctl gab keine Auskunft.")
    text = f"📋 <b>{escape(host)}</b> · {escape(name)}\n<pre>{clip_escaped(output, 3000)}</pre>"
    rows = [[(tr("✅ Unkritisch, Hinweis ausblenden"), f"quiet:{name}")],
            [(tr("🔁 {service} erneut neu starten", service=name), f"restart:{name}"), (tr("◀️ Zurück"), "back")]]
    shown = ([button for button in row if busy.allowed(button[1], st)] for row in rows)
    return text, [row for row in shown if row]


def details_page(host: str, st: State, arg: str = "") -> tuple[str, Buttons]:
    """Eine Seite der Paketliste in der Zustandsnachricht; `arg` ist "ansicht:seite"."""
    view, _, number = arg.partition(":")
    view = view if view in details.VIEWS else details.VIEWS[0]
    head = f"📋 <b>{escape(host)}</b>"
    # Was offen ist, bleibt auch über der Paketliste sichtbar
    if st.issues:
        head += " · " + escape(", ".join(title(kind) for kind in st.issues))
    back = [(tr("◀️ Zurück"), "back")]
    plan = st.last_plan
    if not plan:
        return f"{head}\n<pre>{escape(clip(st.last_plan_text or tr('Noch kein Probelauf.'), 3000))}</pre>", [back]
    all_pages = details.pages(plan, view)
    page = min(max(int(number) if number.isdigit() else 1, 1), len(all_pages))
    other, label = ("version", tr("🔢 Nach Version")) if view == "name" else ("name", tr("🔤 Nach Name"))
    nav = [("⬅️", f"details:{view}:{page - 1}")] if page > 1 else []
    if len(all_pages) > 1:
        nav.append((f"{page}/{len(all_pages)}", f"details:{view}:{page}"))
    if page < len(all_pages):
        nav.append(("➡️", f"details:{view}:{page + 1}"))
    # Ohne Pakete (Solver-Konflikt) gibt es nichts umzuschalten oder als Datei zu schicken
    first = [(label, f"details:{other}:1"), (tr("📄 Als Datei"), "file")] if plan.get("rows") else []
    return f"{head}\n{all_pages[page - 1]}", [*([first] if first else []), *([nav] if nav else []), back]
