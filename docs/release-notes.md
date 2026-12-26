## Murmel 1.4.0

- **ElevenLabs als Alternative:** Unter Einstellungen → „Diktate erkennen“ schaltest du zwischen „Auf diesem PC“ und „ElevenLabs (Cloud)“ um, ohne Neustart. Mit ElevenLabs liegt beim Diktieren normalerweise kein Sprachmodell im Speicher, nur für Notizen, Importe und als Ersatz lädt Murmel es kurz. Dafür gehen der Ton deiner Diktate und die Begriffe aus deinem Wörterbuch an ElevenLabs, es braucht Internet und kostet dort Guthaben: laut Preisliste 0,22 $ je Stunde Ton, mit Begriffen im Wörterbuch 0,05 $ mehr (Stand Dezember 2026). Standard bleibt die Erkennung auf deinem PC.
- **Eigener Schlüssel:** Murmel bringt keinen ElevenLabs-Schlüssel mit. Du trägst deinen eigenen ein (Recht „Speech to Text“). Er wird verschlüsselt gespeichert, gilt nur für deinen Account und lässt sich jederzeit entfernen.
- **Ersatz bei Ausfall:** Ist ElevenLabs nicht erreichbar, der Schlüssel ungültig oder das Guthaben leer, erkennt das lokale Modell die Aufnahme, und Murmel sagt dir, warum. Bricht auch das mit einem Fehler ab, bleibt die Aufnahme als Audiodatei erhalten.
- **Notizen bleiben lokal:** Sitzungen, Importe und „Transkript neu erzeugen“ laufen immer auf deinem PC.
- **Vergleichen im Verlauf:** Bei jedem neuen Diktat steht, was den Text erkannt hat und wie lange du nach dem Loslassen gewartet hast.
- **Esc auch nach dem Loslassen:** Mit ElevenLabs bricht Esc ein Diktat auch dann noch ab, wenn du die Taste schon losgelassen hast und auf den Text wartest.

## Murmel 1.3.0

- **Text direkt ins Feld:** Während du sprichst, schreibt Murmel laufend mit, meist wenige Wörter auf einmal, direkt an die Schreibmarke, in jedes Textfeld, das Windows auslesen kann, etwa in Chats, Notion, Notizen oder im Browser. Der Text erscheint in normaler Schrift, denn fremde Apps nehmen nur reinen Text an. Das jeweils letzte gehörte Wort wartet auf den nächsten Durchgang, weil es oft erst halb gesprochen ist. Während du sprichst, ändert Murmel nur das Ende, meist das letzte Wort, höchstens die letzten fünf. Ist ein Satzteil fertig, wird er noch einmal genauer erkannt, und seine Abweichungen werden in einem Schritt ersetzt (markieren, nachlesen, überschreiben; passt die Markierung nicht genau, hört Murmel auf und löscht nichts), statt sichtbar Buchstabe für Buchstabe gelöscht zu werden. Die „...“, die Whisper an Schnittstellen und bei Zögern setzt, entfernt Murmel, ebenso ein einzelnes „Um...“ oder „Äh...“. Beim Loslassen bessert Murmel nach, was beim Sprechen noch warten musste, etwa den Schlusspunkt, Großschreibung oder Füllwörter. Mit eingeschaltetem KI-Feinschliff kann Murmel dabei den ganzen diktierten Text ersetzen.
- **Sicher beim Nachbessern:** Vor jeder Änderung liest Murmel nach, ob vor der Schreibmarke noch genau der eigene Text steht und nichts markiert ist. Wechselst du das Fenster, klickst woanders hin oder markierst etwas, hört Murmel auf zu schreiben und löscht nichts. Der fertige Text liegt dann zum Kopieren bereit. Ist beim Start schon etwas markiert, zeigt Murmel die graue Vorschau und ersetzt die Markierung erst beim Loslassen. Mit Esc bleibt das schon Geschriebene stehen. Mit Strg+Z nimmst du es zurück, je nach App in mehreren Schritten.
- **Graue Vorschau weiterhin:** Du findest sie unter Einstellungen → „So erscheint der Text“ → „Grau an der Schreibmarke“. Murmel zeigt sie auch automatisch, wenn es kein auslesbares Textfeld findet oder die Diktier-Taste eine Tastenkombination ist (z. B. Strg+Win). Im zweiten Fall wäre ein Strg+V bei gehaltener Win-Taste ein anderes Tastenkürzel.
- **Neues Sprachmodell „Parakeet v3 – am schnellsten“:** NVIDIA Parakeet erkennt kurze Diktate 5- bis 9-mal so schnell wie das bisherige Modell und braucht 2- bis 3-mal weniger Arbeitsspeicher. Wählbar unter Einstellungen → Sprachmodell, beim ersten Mal lädt Murmel rund 1 GB herunter. Wörterbuch-Begriffe helfen diesem Modell beim Erkennen nicht, Ersetzungen wirken weiter. Standard bleibt `large-v3-turbo`.
- **Schneller geladen, weniger Speicher:** Das Whisper-Modell lädt gut doppelt so schnell und braucht beim Laden nur noch halb so viel Arbeitsspeicher. Dafür legt Murmel eine verkleinerte Kopie an (rund 780 MB auf der Platte). Im Leerlauf belastet die Oberfläche den Prozessor nicht mehr.

## Murmel 1.2.0

- **Text beim Sprechen an der Schreibmarke:** Beim Diktieren erscheint schon während des Sprechens grau und kursiv, was du sagst, genau dort, wo der Text eingefügt wird. Beim Loslassen ersetzt ihn der fertige Text. Findet Murmel die Schreibmarke nicht (manche Apps verraten sie nicht), erscheint der Text über der Island. Abschaltbar unter Einstellungen → „Text beim Sprechen zeigen“.
- **Schneller fertig nach dem Loslassen:** Murmel wandelt fertige Sätze schon um, während du noch sprichst, und schneidet dafür an Sprechpausen. Nach dem Loslassen bleibt nur das letzte Stück übrig, statt die ganze Aufnahme. Je länger das Diktat, desto größer der Gewinn.
- **Weniger Speicher im Leerlauf:** Das Sprachmodell läuft in einem eigenen Prozess und wird nach 5 Minuten ohne Diktat beendet. Das gibt Arbeits- und Grafikspeicher frei. Beim nächsten Diktat lädt es neu, während du schon sprichst. Bei kurzen Diktaten direkt nach der Pause dauert das erste Ergebnis dadurch ein paar Sekunden länger. Die Zeit ist einstellbar (2, 5, 15 oder 30 Minuten, oder nie).

## Murmel 1.1.2

- **Live-Transkript in Notiz-Sitzungen:** Der Text erscheint, während er gesprochen wird, nicht erst nach der Sprechpause. Im Startdialog lässt sich das pro Sitzung abschalten. Fertige Abschnitte haben Vorrang: Hängt das Transkript hinterher, pausiert der Live-Text.
- Die Startseite zählt unter „Wörter gesamt“ jetzt auch die Wörter aus Notiz-Sitzungen und zeigt darunter „davon … in Notizen“. Tagesziel, Streak und Stimmprofil zählen weiter nur Diktate.

## Murmel 1.1.1

### Korrekturen gegenüber 1.1.0
- Stürzt die Engine ab, startet Murmel sie automatisch neu, und der PC darf wieder in den Standby.
- Die Prüfung auf ein neues Wiedergabegerät läuft im Hintergrund und bremst die Aufnahme nicht mehr.
- Die Warnung nach einem kurzen Aufnahmefehler verschwindet wieder, sobald alles läuft.
- Die Warnung zum CPU-Modell im Startdialog erscheint zuverlässig und nur, wenn die Grafikkarte wirklich nicht nutzbar ist.

## Neu seit 1.1.0: Notizen für Vorlesungen und Calls

Die Notizen-Aufnahme ist jetzt für lange Online-Vorlesungen gebaut: zuverlässig, mit sauberem Transkript und Export.

### Neu
- **Startdialog:** Titel, Quelle, Sprache und Fachbegriffe pro Sitzung. Die Fachbegriffe verbessern die Schreibweise im Transkript.
- **Nur Desktop-Audio:** Für Online-Vorlesungen und Streams. Das Mikrofon bleibt aus.
- **Live-Ansicht:** Aufnahmedauer, Pegel für Desktop und Mikrofon und wie weit das Transkript hinter Live liegt.
- **Export:** Als Markdown mit Zeitmarken und Sprechern, als reiner Text oder per „Alles kopieren“.
- **Transkript neu erzeugen** aus der gespeicherten Audiodatei, zum Beispiel mit ergänzten Fachbegriffen.
- **Aufnahme importieren:** Audio- oder Videodateien (etwa aus OBS) werden zu einer Sitzung mit Transkript.
- **Umbenennen** einer Sitzung per Klick auf den Titel.

### Zuverlässiger
- Desktop-Audio, Mikrofon und eine Mischspur werden als eigene WAV-Dateien gespeichert. Nach einem Absturz bleiben sie abspielbar.
- Wechselt das Wiedergabegerät oder fällt ein Stream aus, verbindet Murmel automatisch neu und vermerkt das im Transkript.
- Eine Warnung erscheint, wenn das Desktop-Audio länger als 20 Sekunden stumm ist.
- Während einer Sitzung geht der PC nicht in den Standby.
- Whisper-Halluzinationen wie „Untertitel im Auftrag des ZDF“ und Wiederholungsschleifen werden herausgefiltert.
- Ohne Sprechpause wird an der leisesten Stelle geschnitten statt hart nach 30 Sekunden.
- Abgebrochene Sitzungen heißen „Unterbrochen“ und behalten ihr Transkript.
- Eine Warnung erscheint, wenn die Grafikkarte nicht nutzbar ist und Murmel auf das CPU-Modell ausweicht.

Die KI-Zusammenfassung ist vorerst ausgeblendet.

### Installation
`Murmel-Setup-1.4.0.exe` herunterladen und starten. Bestehende Accounts, Verläufe und Einstellungen bleiben erhalten. Der Installer ist nicht signiert: Windows-Warnung mit *Weitere Informationen → Trotzdem ausführen* bestätigen.
