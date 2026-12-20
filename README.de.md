# tw-update-guard (twguard)

🇬🇧 [English version](README.md) · **Installation:** Kurzanleitung in [INSTALL.de.md](INSTALL.de.md)

Ein Dienst für headless openSUSE-Tumbleweed-Server. Er spielt Routine-Updates (`zypper dup`) selbst ein und meldet alles Heikle über Telegram. Er hakt so lange nach, bis der Punkt erledigt ist. Ein „gelesen“ reicht dafür nicht.

## Ablauf

1. **Täglich** (`twguard-check.timer`, 03:30 ± 30 min): `zypper refresh`, dann `zypper dup --dry-run --details` mit XML-Ausgabe.
2. **Einstufung** nach festen Regeln (`[rules]` in der Konfiguration):

   | Fall | Einstufung |
   |---|---|
   | Normale Updates, Kernel im Zweig des laufenden (7.3.0 → 7.3.2), entfernte alte Bibliotheken | Routine: wird eingespielt |
   | Kernel eines neueren Zweigs als der laufende (7.3 → 7.4, `kernel`); er wird Standard im Bootmenü | Freigabe nötig |
   | Pakete aus `block` (Bootloader, SSH, Netzwerk) | Freigabe nötig |
   | Versionssprung bei Paketen aus `watch` (z. B. systemd 258 → 259) | Freigabe nötig |
   | Paket aus `watch` ohne bekannte Ausgangsversion | Freigabe nötig |
   | Neues oder entferntes Paket aus `watch` (z. B. `postgresql18-server`) | Freigabe nötig |
   | Unerwartete Entfernungen, mehr als `max_removals` Entfernungen | Freigabe nötig |
   | Downgrade, Anbieter- oder Architekturwechsel | Freigabe nötig |
   | Solver-Konflikt | nur per SSH lösbar |

3. **Routine** wird im Modus `auto` mit `zypper dup --no-refresh` eingespielt (gleicher Repo-Stand wie im Probelauf; snapper legt wie immer Snapshots an). Danach kommt eine *stille* Telegram-Nachricht. Ist ein Neustart nötig, wird daraus ein eigener offener Punkt.
4. **Offene Punkte** (Freigabe, Neustart, Fehler) bleiben bestehen, bis der Zustand behoben ist. Der Bot erinnert nach einer Eskalationsleiter:

   | Offen seit | Erinnerung |
   |---|---|
   | sofort | einmal, dann täglich |
   | 2 Tagen | alle 8 Stunden |
   | 5 Tagen | alle 3 Stunden |
   | 10 Tagen | stündlich |

   Nachts (22–8 Uhr) ist Ruhe; eine Erinnerung, die beim täglichen Briefing fällig ist, steht im Briefing. Mit `/later` lässt sich zweimal aufschieben, jeweils höchstens 72 Stunden. Vorübergehende Fehler (Repo nicht erreichbar) werden erst nach einem Tag gemeldet. Läuft drei Tage lang keine Prüfung erfolgreich, kommt ebenfalls eine Meldung.

**Beobachtungsmodus** (`mode = "observe"` in `[general]`, Standard nach der Installation): Der Timer prüft und meldet wie sonst, spielt aber nichts ein. Routine-Updates stehen in der Zustandsnachricht als ausstehend, mit der Schaltfläche „Diesmal einspielen“; ein neuer Stand kommt zudem einmal als kurzes stilles Ereignis. Freigaben wirken auch in diesem Modus. Erst mit `mode = "auto"` spielt twguard Routine-Updates selbst ein. Jede nicht leere zypper-Ausgabe wird unter `/var/lib/twguard/plans/` gesichert (die letzten 20).

Eine Freigabe gilt nur für genau den gemeldeten Stand (Fingerabdruck der Paketliste mit Ausgangs- und Zielversion, Architektur und Repository). Kommt vorher ein neuer Snapshot, verfällt sie und es wird neu gemeldet. zypper rechnet beim Einspielen neu; weicht der dabei ausgeführte Plan vom geprüften ab (etwa durch ein paralleles `zypper ref`), meldet der Bericht die Unterschiede mit Ton.

**Tägliches Briefing** (`[briefing]`, Standard 08:00): Jeder Server sendet einmal am Tag seine Zustandsnachricht neu, auch wenn alles in Ordnung ist („☀️ server: alles in Ordnung“, mit letzter Prüfung, Kernel und im Beobachtungsmodus den ausstehenden Paketen). Solange nichts offen ist, kommt es ohne Ton. Bleibt das Briefing eines Servers aus, ist er aus, ohne Netz oder der Bot läuft nicht.

Wer per SSH selbst `zypper dup` ausführt, braucht nichts weiter zu tun: Der Bot bemerkt die Änderung an der RPM-Datenbank und prüft sofort neu.

## Einrichtung

Schritt für Schritt in [INSTALL.de.md](INSTALL.de.md): Telegram-Bot anlegen, klonen, `./install.sh`, Token und IDs eintragen, Dienste starten. Kurz zu den Bausteinen:

- **Ein Bot pro Server**, alle Bots in einer gemeinsamen Gruppe. Beim @BotFather `/setprivacy` → **Disable**, damit ein einfaches `/status` alle Bots erreicht.
- Optional das Admin-Recht **Nachrichten löschen**: Dann räumen die Bots Befehle und alte Meldungen weg. Telegram macht dabei aus einer Gruppe oft eine **Supergruppe mit neuer ID** (`-100…`); die Bots übernehmen sie und melden sie einmal, danach als `chat_id` eintragen.
- `install.sh` baut `twguard` als einzelnes Python-Archiv (nur Standardbibliothek, Python ≥ 3.11) nach `/usr/local/sbin`, kopiert die systemd-Units und legt eine kurze `/etc/twguard/config.toml` an, falls noch keine da ist (nur die Pflichtwerte und den Pfad der Arbeitskopie unter `[update]`). Einzutragen ist nur, was abweicht: Alles andere kommt aus den Vorgaben im Programm, neue Vorgaben kommen also mit jedem Update. Alle Einstellungen erklärt `/etc/twguard/config.default.toml`, die jedes Update ersetzt. `twguard config-diff` zeigt von einer vorhandenen Konfiguration die Werte, die von den Vorgaben abweichen (auch den Token), damit sie sich kürzen lässt.
- Die Arbeitskopie (z. B. `/root/tw-update-guard`) ist zugleich die Quelle für `/update`. Ein öffentlicher Klon per HTTPS genügt; für ein eigenes privates Repo eignet sich ein Deploy-Schlüssel ohne Schreibzugriff.
- Ohne Git auf dem Server: `build/twguard.pyz` und die Dateien aus `systemd/` hinüberkopieren (dann ohne `/update`).

## Befehle in Telegram

In der Gruppe gelten Befehle für einen bestimmten Server nur, wenn sie **als Antwort auf eine Nachricht dieses Bots** kommen oder mit `@botname` versehen sind. Im privaten Chat mit dem Bot ist das nicht nötig.

| Befehl | Wirkung |
|---|---|
| `/status` | Zustandsnachricht nach unten holen; ohne `@botname` antworten alle Server |
| `/details` | Paketliste des letzten Probelaufs, in der Zustandsnachricht |
| `/run` | vordefinierte Befehle und Prüfungen aus `config.toml`, als Knöpfe (alle Server, die welche haben) |
| `/approve` | gemeldetes Update freigeben und einspielen |
| `/check` | sofort prüfen (ohne @botname: alle Server); die Zustandsnachricht zeigt den Fortschritt, das Ergebnis folgt als kurzes Ereignis |
| `/later 12h`, `/later 2d` | Erinnerungen aufschieben (begrenzt) |
| `/reboot` | Neustart in 1 Minute; nach dem Start meldet sich der Server zurück |
| `/cancel` | geplanten Neustart abbrechen |
| `/update` | neuen Stand von twguard holen und zur Bestätigung anzeigen; ohne `@botname` antworten alle Server |
| `/version` | Version, Git-Stand und Modus |
| `/language en`, `/language de` | Sprache zur Laufzeit ändern; ohne `@botname` alle Server. Gilt bis zum nächsten Neustart des Bots, die Konfiguration bleibt unverändert |
| `/mode auto`, `/mode observe` | Modus zur Laufzeit ändern, nur mit `@botname` oder als Antwort (nie alle Server auf einmal). Gilt bis zum nächsten Neustart des Bots (auch durch `/update` oder einen Reboot), die Konfiguration bleibt unverändert |
| `/help` | alle Befehle; ohne `@botname` antwortet nur der Bot mit `help_full`. Verschwindet nach 5 Minuten |
| `/keyboard` | feste Tastatur einblenden: „📊 Status“, „🔄 Alle prüfen“, „⬆️ Update“, „🏷️ Version“, „❓ Hilfe“ (gelten für alle Server; ein Server versteht eine Taste erst ab der Version, die sie eingeführt hat). Die Tasten hängen an der Nachricht „⌨️ Tastatur …“; die bleibt deshalb stehen. `/keyboard off` löscht sie und blendet die Tasten damit aus |

Alle Befehle stehen außerdem im Menü neben der Eingabezeile.

**Dienste mit alten Dateien:** Nach einem Update und alle 30 Minuten fragt twguard `zypper ps`, welche Dienste noch gelöschte Dateien festhalten. Daraus wird ein offener Punkt mit „Alle neu starten“ und „Einzeln neu starten …“; dahinter steht je Dienst eine Schaltfläche und „Zurück“ (bei nur einem Dienst steht sein Knopf direkt da). Ein Druck startet nur Dienste neu, die angeboten wurden und die `zypper ps` noch nennt; die Zustandsnachricht zeigt den laufenden Neustart, das Ergebnis folgt als kurzes Ereignis (mit Ton, wenn ein Dienst danach nicht läuft). Dienste, deren Neustart Sitzungen beenden oder das Netz trennen würde (D-Bus, `systemd-*`, `user@*`, Netzwerkdienste u. Ä.), werden nicht angeboten; die Muster stehen in `[services] exclude`, `["*"]` schaltet das Angebot ab. Diese Dienste erneuert der nächste Neustart des Servers.

Bei „Alle neu starten“ kommen Datenbanken und Caches zuerst (`[services] first`, Vorgabe `mariadb*`, `mysql*`, `postgresql*`, `redis*`, `memcached*`); die übrigen starten, sobald deren Neustart ein Ergebnis hat, auch wenn einer scheitert (die Meldung nennt das laut). So finden Dienste, die eine Datenbank nutzen, ohne das systemd mit `After=` zu sagen, sie beim Start vor. Eine Minute nach dem Neustart zählt twguard je Dienst die Fehlerzeilen im Journal (Priorität err) und vergleicht sie mit ebenso langer Zeit davor. Schreibt ein Dienst auffällig viele neue Fehler (mindestens 3 und mehr als dreimal so viele wie vorher), zeigt die Zustandsnachricht einen Hinweis und kommt dafür einmal mit Ton neu: Er läuft dann zwar laut systemd, arbeitet aber vermutlich nicht. „📋 Log-Details“ zeigt `systemctl status` mit den letzten Zeilen, von dort „✅ Unkritisch, Hinweis ausblenden“; „🔁 erneut neu starten“ startet ihn noch einmal. Denselben Hinweis mit beiden Knöpfen bekommt ein Dienst, der nach dem Neustart gar nicht läuft; er verschwindet, sobald der Dienst wieder läuft. Neu gestartet wird nichts automatisch.

**Vordefinierte Prüfungen und Befehle:** Ein Dienst kann laufen und trotzdem nicht arbeiten, etwa weil ein Update seine Konfiguration gestört hat. `[[checks]]` in `config.toml` legt Befehle fest, die twguard nach dem Einspielen, nach Dienst-Neustarts, nach Paketänderungen von außen und nach dem Boot ausführt; Exit-Code 0 heißt in Ordnung. Schlägt eine Prüfung fehl, zeigt die Zustandsnachricht einen Hinweis und kommt einmal mit Ton neu; „📋 Ausgabe …“ zeigt, was der Befehl ausgegeben hat, mit „🔄 Erneut prüfen“ und, falls der Eintrag ein `fix` hat, „🛠 Abhilfe ausführen …“. `[[commands]]` legt Befehle fest, für die du dich sonst per SSH anmelden würdest; `/run` oder „🧰 Erweitert“ zeigt sie, dazu „🔎 Vordefinierte Prüfungen ausführen“, das Ergebnis erscheint in der Zustandsnachricht (still, ohne neue Nachricht). Abhilfen und Befehle fragen nach und zeigen vorher die Befehlszeile; nur Einträge mit `confirm = false` starten sofort. Was läuft, steht allein in `config.toml`: als Liste ohne Shell, nie ein Befehl oder Argument aus dem Chat. Es läuft immer nur eines, nicht während eines Einspielens oder Neustarts; umgekehrt wartet das Einspielen auf einen laufenden Eintrag (bis 20 Minuten), und Server-Neustart, Dienst-Neustart und `/update` werden so lange abgewiesen. Änderungen an den Einträgen gelten nach `systemctl restart twguard-bot`. „Unkritisch, Hinweis ausblenden“ gilt bis zum nächsten Lauf; schlägt die Prüfung dann wieder fehl, kommt auch der Ton wieder. Die Ausgabe lesen alle im Chat, also nichts festlegen, was Geheimnisse ausgibt. Der Ton wartet das Ende der Ruhezeit ab, und das tägliche Briefing kommt mit Ton, solange eine Prüfung fehlschlägt. Dienste nur über `systemctl` starten (wie oben): Ein Prozess, den ein Eintrag im Hintergrund zurücklässt, gehört zum Bot und endet mit ihm; ein Neustart des Bots von Hand bricht auch einen laufenden Eintrag ab. Die Programme auf einer lokalen Platte ablegen: Eines auf einem toten Netzlaufwerk kann über sein Zeitlimit hinaus hängen. Ein Fehler in diesen Einträgen schaltet nur die vordefinierten Prüfungen und Befehle ab; die Zustandsnachricht nennt den Grund.

**Sprache:** `language = "en"` (Standard) oder `"de"` in `[general]` bestimmt die Sprache der Telegram-Ausgabe je Server, einschließlich Schaltflächen, Befehlsmenü und HTML-Datei; danach `systemctl restart twguard-bot`. `/language` ändert sie zur Laufzeit und weist darauf hin; ein Neustart des Bots (auch durch `/update` oder einen Reboot) gilt wieder die Konfiguration, dauerhaft wird eine Änderung also erst durch den Eintrag dort. Die feste Tastatur versteht jeder Server in allen Sprachen, auch wenn sie von einem Bot mit anderer Sprache stammt. Bereits gesendete Meldungen und die Begründungen offener Punkte bleiben in der alten Sprache, bis sie neu erzeugt werden. Auch die Ausgaben von `twguard` auf der Kommandozeile und `--help` folgen dieser Einstellung, sobald die Konfiguration lesbar ist. Das Protokoll (Journal) ebenso.

Schaltflächen hat nur die Zustandsnachricht (Freigeben, Details, Bis morgen still, Neu starten, Neustart abbrechen, Dienst neu starten, Jetzt prüfen). „Bis morgen still“ setzt die Erinnerungen mit Ton für alle offenen Punkte einen Tag aus (wie `/later`); der Knopf erscheint nur, solange ein Punkt noch erinnern würde. Eine Schaltfläche geht nur an den Bot, der die Nachricht geschickt hat, und wirkt nur auf seiner aktuellen Zustandsnachricht: Ein Druck auf eine ältere Nachricht führt nichts aus, sagt das und holt den aktuellen Stand nach unten. „Freigeben“ gilt nur für den gezeigten Stand und fragt erst nach („Ja, einspielen“ rechts neben „Abbrechen“, eine Minute gültig), ebenso „Diesmal einspielen“: Ein einzelner Tipp, etwa auf eine Taste, die bei verzögertem Telegram gerade unter dem Finger erscheint, spielt nie etwas ein. Jede Freigabe steht mit Benutzer im Journal und als Ereignis in der Gruppe. Hinter jedem Paket in den Gründen steht, was sich an der Versionsnummer ändert: „nur Neubau“ (gleiche Version, neu gebaut), „kleine Änderung“, „Nebenversion“ oder „Hauptversion“. Das ist eine Lesehilfe, keine Einstufung: Auch ein Neubau kann einen Sicherheitspatch enthalten. Legt snapper vor dem Einspielen einen Snapshot an (Tumbleweed mit btrfs und `snapper-zypp-plugin`), sagt die Freigabe das; nach dem Einspielen nennen Bericht und „Neustart ausstehend“ die Nummer und den Weg zurück (`snapper rollback <Nummer>`, danach neu starten). Das betrifft nur das System, nicht `/var`, `/home` oder `/srv`. Zurückgerollt wird nur per SSH.

## Update von twguard selbst (OTA)

`/update` holt per `git fetch` den Stand von `origin/main` in die Arbeitskopie (`[update] repo`) und zeigt die neuen Commits mit der Schaltfläche „Einspielen“. Danach läuft `twguard self-update` als eigene Unit `twguard-update`:

1. Fast-Forward auf genau den angezeigten Commit (lokale Änderungen oder abweichende Historie: Abbruch).
2. Unit-Tests der neuen Fassung; schlagen sie fehl, bleibt alles beim Alten.
3. Die laufende Version wird als `/usr/local/sbin/twguard.prev` gesichert, `install.sh` baut und installiert die neue und startet den Bot neu.
4. Meldet sich der neue Bot innerhalb von 90 Sekunden, schreibt er „läuft jetzt mit …“. Sonst kommen die alte Version, die alten systemd-Units und der alte Git-Stand zurück, mit einer Meldung (auch, wenn dabei etwas schiefging).

Protokoll: `journalctl -u twguard-update`. Änderungen je Version und Hinweise zum Aktualisieren: [CHANGELOG.md](CHANGELOG.md) (englisch).

**Eine Zustandsnachricht je Server.** Alles, was gerade gilt, steht in einer einzigen Nachricht: offene Punkte mit ihren Schaltflächen, was läuft (Prüfung mit Phase, Dienst-Neustart, Update von twguard, geplanter Neustart, wer die Paketverwaltung belegt), Hinweise, letzte Prüfung und Kernel. Der Bot bearbeitet sie bei jeder Änderung; eine laufende Prüfung zeigt dort ihren Fortschritt.
- Was geschehen ist (eingespielt, neu gestartet, wieder da, Fehler), kommt als kurzes **Ereignis** ohne Schaltflächen, die Zustandsnachricht darunter neu. Ereignisse während einer laufenden Aktion von twguard werden gesammelt und kommen danach als eine Nachricht (spätestens nach 5 Minuten); Fehler kommen sofort und mit Ton.
- `/status`, eine fällige Erinnerung und das tägliche Briefing senden die Zustandsnachricht unten neu, die vorige verschwindet. Eine Erinnerung kommt mit Ton und beginnt mit „🔔“.
- „Details“ zeigt die Paketliste in der Zustandsnachricht (nach Name, umschaltbar auf „nach Version“, bei langen Listen mit Seiten; „📄 Als Datei“ schickt alle Pakete als HTML-Datei; „◀️ Zurück“ führt zurück). Ändert sich inzwischen der Zustand, geht es von selbst zur Übersicht zurück.
- Befehle werden nach der Antwort gelöscht (Admin-Recht nötig). Hilfe, Version und Bestätigungen löschen sich nach 2 bis 5 Minuten selbst.
- Telegram erlaubt Löschen nur in den ersten 48 Stunden. Ältere Nachrichten kürzt der Bot stattdessen auf eine Zeile.

Rückmeldung: Bei Befehlen zeigt Telegram sofort „schreibt …“, bei Schaltflächen einen kurzen Hinweis.

Befehle werden nur von den Benutzer-IDs in `allowed_user_ids` angenommen, nur aus dem konfigurierten Chat oder dem privaten Chat, und nur, wenn sie höchstens 10 Minuten alt sind. Es gibt keine Shell-Befehle über Telegram.

## Auf der Kommandozeile

```bash
twguard status                      # offene Punkte
twguard check --dry-run             # Einstufung ohne Wirkung
twguard classify datei.xml          # gespeicherte zypper-XML-Ausgabe einstufen
twguard config-diff                 # Werte der Konfiguration, die von den Vorgaben abweichen
twguard self-update                 # auf den neuesten Stand aktualisieren, wie /update
journalctl -u twguard-check -u twguard-bot
journalctl -u twguard-bot | grep -E 'langsam|Verbindung'   # Telegram-Aufrufe über 3 s, mit Dauer je Phase (language = "en": 'slow|connection')
journalctl -u twguard-bot | grep 'Fehler in einer Stunde'   # mehr Abruf- und Sendefehler als max_errors_per_hour (language = "en": 'errors in one hour')
```

## Grenzen

- Ein OTA-Update führt Code aus dem Git-Repo als root aus. Wer auf `main` des Repos pushen darf, aus dem die Server holen, steuert damit die Server. Grüne Tests schützen nicht vor absichtlich schädlichem Code. Wer dem Original-Repo nicht vertrauen will, lässt die Server aus einem eigenen Fork holen und übernimmt Änderungen nach Durchsicht.
- Ist der Server ganz aus oder ohne Netz, schweigt auch der Bot. Dafür braucht es eine Überwachung von außen (z. B. Uptime Kuma).
- Solver-Konflikte lassen sich nicht über Telegram lösen.
- Schaltflächen gelten für den Plan, den sie zeigen. Ein getipptes `/approve` gibt den zuletzt gezeigten Plan frei, auch als Antwort auf eine ältere Meldung.
- Paketvorgänge außerhalb von twguard (z. B. `zypper` per SSH, `purge-kernels` nach dem Boot) lassen sich nicht ausschließen, nur erkennen: Solange sie die Sperre der Paketverwaltung halten, warten Prüfen und Einspielen, und ein Server- oder Dienstneustart über den Bot wird abgelehnt. Ein fremder Vorgang, der erst *nach* dem Druck auf „Neu starten“ in der Minute bis zum Neustart beginnt, wird nicht aufgehalten. Eigenes Einspielen, Dienstneustarts, Selbst-Updates und Neustarts schließen sich gegenseitig aus; ob ein Neustart geplant ist, kommt von systemd-logind (auch ein auf der Konsole geplanter oder abgebrochener). Änderungen zwischen Prüfung und Einspielen werden hinterher gemeldet, nicht verhindert.
- Werte in der `config.toml` gehen immer vor, auch vor besseren Vorgaben einer späteren Version (siehe die Upgrade-Hinweise in [CHANGELOG.md](CHANGELOG.md) und `twguard config-diff`).
- Dienste mit alten Bibliotheken startet twguard nie von selbst neu, auch nicht im Modus `auto`: nur auf Knopfdruck, und Dienste aus `[services] exclude` (D-Bus, `systemd-*`, Getty, Display-Manager, Netzwerk u. a.) werden gar nicht angeboten.

## Sicherheit

twguard läuft als root, und sein Bot handelt auf Nachrichten aus Telegram: Er gibt Updates frei und spielt sie ein, startet den Server und Dienste neu und aktualisiert sich selbst. Daraus folgt:

- Wer in `allowed_user_ids` steht, darf all das; Rollen gibt es nicht. Nur eintragen, wer den Server ohnehin verwaltet.
- Wer eines dieser Telegram-Konten übernimmt, steuert den Server in diesem Rahmen. Bestätigung in zwei Schritten in Telegram einschalten und die angemeldeten Geräte schützen.
- Eine kleine eigene Gruppe (oder den privaten Chat) nutzen und den Bot-Token geheim halten: `config.toml` ist nur für root lesbar. Mit einem fremden Token kann man mitlesen, was an den Bot geht, in seinem Namen senden und ihn stören, ihm aber keine Befehle geben.
- Nichts aus Telegram wird als Shell-Befehl ausgeführt; Befehle und Schaltflächen lösen nur die genannten festen Aktionen aus und die Einträge, die du in `config.toml` festgelegt hast (`[[checks]]`, `[[commands]]`). Diese laufen als root, und jeder aus `allowed_user_ids` darf sie starten; sie bleiben aus, wenn andere als root die Datei oder ihr Verzeichnis ändern können. Auch die dort genannten Programme und Skripte sollte nur root ändern können; das prüft twguard nicht.
- Zum OTA-Update siehe den ersten Punkt unter [Grenzen](#grenzen).

Schwachstellen bitte nicht öffentlich melden, sondern wie in [SECURITY.md](SECURITY.md) beschrieben.

## Entstehung

twguard ist im Dialog mit KI-Assistenten entstanden: [Claude Code](https://claude.com/claude-code) (Anthropic) hat den größten Teil des Codes geschrieben, OpenAI Codex hat ihn mehrfach auf Fehler und Sicherheitsprobleme geprüft. Entwurf, Anforderungen, Tests auf echten Servern und alle Entscheidungen: DemoFreak.

## Lizenz

Copyright © 2026 DemoFreak

Dieses Programm ist freie Software: Sie können es unter den Bedingungen der GNU General Public License, Version 3 oder (nach Ihrer Wahl) jeder späteren Version, weitergeben und/oder verändern. Es wird in der Hoffnung verbreitet, dass es nützlich ist, aber **ohne jede Gewährleistung**. Den vollständigen Text enthält [LICENSE](LICENSE). SPDX: `GPL-3.0-or-later`.
