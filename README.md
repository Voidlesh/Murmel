<div align="center">

<img src="app/assets/icon.png" alt="Murmel Icon" width="96">

# Murmel

**Diktieren statt tippen – lokal, schnell und kostenlos.**

Eine kostenlose Alternative zu [Wispr Flow](https://wisprflow.ai/) für Windows.
Taste halten, sprechen, loslassen – der Text landet dort, wo dein Cursor gerade steht.

[![Plattform: Windows](https://img.shields.io/badge/Plattform-Windows%2010%20%2F%2011-0078D6)](#installation)
[![Lizenz: MIT](https://img.shields.io/badge/Lizenz-MIT-green)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)](https://www.python.org/)
[![Electron](https://img.shields.io/badge/UI-Electron-47848F)](https://www.electronjs.org/)

[**Download**](https://github.com/Voidlesh/Murmel/releases/latest) · [Installation](#installation) · [Bedienung](#bedienung) · [Datenschutz](#datenschutz)

</div>

Murmel ist ein Klon von Wispr Flow mit demselben Workflow, aber ohne Abo und ohne Cloud-Zwang. Die Spracherkennung läuft auf deinem eigenen Rechner, nach dem einmaligen Modell-Download brauchst du kein Internet. Wer will, kann Diktate stattdessen über [ElevenLabs](https://elevenlabs.io/) erkennen lassen.

> Murmel ist ein unabhängiges Open-Source-Projekt und steht in keiner Verbindung zu Wispr Flow.

## Highlights

- **Kostenlos:** keine Konten bei Drittanbietern, keine Abos, keine Limits.
- **Lokal:** deine Stimme verlässt deinen PC nicht, solange du nicht selbst ElevenLabs einschaltest.
- **Schnell:** [faster-whisper](https://github.com/SYSTRAN/faster-whisper) rechnet auf der NVIDIA-GPU (CUDA) und wandelt fertige Sätze schon um, während du noch sprichst. Nach dem Loslassen fehlt meist nur noch das letzte Stück.
- **Sparsam:** Nach 5 Minuten ohne Diktat gibt Murmel den Speicher des Sprachmodells frei und lädt es beim nächsten Diktat neu, während du sprichst.
- **Überall:** Murmel schreibt in das Fenster, das gerade aktiv ist – Browser, Mail, Editor, Chat, Textverarbeitung.

## Funktionen

- **Diktieren per Taste:** Diktier-Taste (Standard: *Caps Lock*) halten, sprechen, loslassen.
- **Text beim Sprechen:** Die Wörter werden schon während des Sprechens direkt ins Feld geschrieben, meist wenige auf einmal. Das jeweils letzte gehörte Wort wartet auf den nächsten Durchgang, weil es oft erst halb gesprochen ist. Während des Sprechens ändert Murmel nur das Ende, meist das letzte Wort, höchstens die letzten fünf. Ist ein Satzteil fertig, wird er noch einmal genauer erkannt; seine Abweichungen ersetzt Murmel in einem Schritt (markieren und überschreiben), statt sie Buchstabe für Buchstabe zu löschen. Beim Loslassen bessert Murmel nach, was beim Sprechen noch warten musste (mit KI-Feinschliff unter Umständen den ganzen Text). Murmel löscht nur eigenen Text, den es vorher im Feld nachgelesen hat. Ohne auslesbares Textfeld, wenn beim Start etwas markiert ist, bei einer Tastenkombination als Diktier-Taste oder auf Wunsch erscheint der Text stattdessen grau und kursiv als Vorschau an der Schreibmarke.
- **Freihand-Modus:** Taste kurz antippen für dauerhafte Aufnahme, erneut tippen beendet sie.
- **Automatische Bereinigung:** Füllwörter wie „äh“ werden entfernt.
- **Sprachbefehle:** „neue Zeile“ und „neuer Absatz“ werden als Formatierung umgesetzt.
- **Wörterbuch und Snippets:** eigene Begriffe, Korrekturen und Textbausteine per Kürzel.
- **Stil pro App:** unterschiedliche Tonalität für Chats, Arbeit und E-Mails.
- **Notizen-Aufnahmen:** lange Sitzungen mit Live-Transkript, Notizen und Aufgaben.
- **Insights:** Wörter pro Minute, Streaks, Zeitersparnis und Nutzung nach App.
- **Mehrere Accounts:** Verlauf, Wörterbuch und Statistiken getrennt pro Account.
- **Island-Overlay:** dezentes Status-Element am Bildschirmrand, per Rechtsklick steuerbar.
- **Optional ElevenLabs:** Diktate in der Cloud erkennen statt auf dem eigenen PC, umschaltbar in den Einstellungen. Spart Arbeits- und Grafikspeicher, braucht Internet und kostet Guthaben bei ElevenLabs. Fällt der Dienst aus, erkennt das lokale Modell das Diktat. Standardmäßig aus.
- **Optionaler KI-Feinschliff:** Umformulierung über einen lokalen [LM Studio](https://lmstudio.ai/)-Server. Standardmäßig aus.

## Screenshots

<table>
  <tr>
    <td><img src="docs/screenshots/account.png" alt="Account erstellen" width="100%"></td>
    <td><img src="docs/screenshots/insights-nutzung.png" alt="Insights – Deine Nutzung" width="100%"></td>
  </tr>
  <tr>
    <td colspan="2"><img src="docs/screenshots/woerterbuch.png" alt="Wörterbuch" width="100%"></td>
  </tr>
</table>

<p align="center">
  <img src="docs/screenshots/island-zustaende.png" alt="Island-Overlay in allen Zuständen" width="420">
</p>

## Installation

### Download (empfohlen)

1. Die Datei **`Murmel-Setup-x.y.z.exe`** von der [Releases-Seite](https://github.com/Voidlesh/Murmel/releases/latest) herunterladen (ca. 1,3 GB).
2. Den Installer starten. Windows meldet eventuell, dass der Computer geschützt wurde: **Weitere Informationen → Trotzdem ausführen**. Der Installer ist (noch) nicht signiert.
3. Die Installation braucht keine Administratorrechte.
4. Murmel über das Startmenü starten. Das Tray-Icon öffnet die App jederzeit wieder.

Beim ersten Start lädt Murmel das Spracherkennungsmodell herunter (ca. 1,6 GB, ohne nutzbare NVIDIA-Karte ein kleineres mit ca. 0,5 GB). Danach läuft alles lokal, außer du schaltest ElevenLabs ein.

> Für beste Geschwindigkeit braucht Murmel eine NVIDIA-Grafikkarte mit aktuellem Treiber. Ohne nutzbare NVIDIA-Karte rechnet Murmel mit einem kleineren Modell auf dem Prozessor: Das dauert länger, und der Text wird ungenauer.

<details>
<summary><b>Aus dem Quellcode installieren</b></summary>

**Voraussetzungen:** Windows 10 oder 11 (64 Bit), [Python 3.12](https://www.python.org/downloads/) und [Node.js LTS](https://nodejs.org/).

```powershell
git clone https://github.com/Voidlesh/Murmel.git
cd Murmel

py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt

cd app
npm install
cd ..
```

Optional legt `scripts\install_shortcut.ps1` eine Verknüpfung auf dem Desktop und im Startmenü an. Gestartet wird Murmel über `Murmel.vbs` (ohne Konsolenfenster).

</details>

## Bedienung

| Aktion | Wie |
|---|---|
| Diktieren | Diktier-Taste gedrückt halten, sprechen, loslassen |
| Freihand-Diktat | Taste kurz antippen, zum Beenden erneut antippen oder ■ im Island klicken |
| Abbrechen | `Esc` oder ✕ im Island |
| Island-Menü | Rechtsklick auf die Island: Diktat, Notizen, ausblenden, Position, Einstellungen |
| Tray-Menü | Rechtsklick auf das Tray-Icon: Island, Position, Autostart, Einstellungen |
| Taskleisten-Menü | Rechtsklick auf das Taskleisten-Icon: Diktat, Notizen, Island, Einstellungen |

Alle Einstellungen findest du im Dashboard unter **Einstellungen**. Sie werden pro Account gespeichert.

<details>
<summary><b>Wichtige Optionen</b></summary>

| Option | Standard | Bedeutung |
|---|---|---|
| `hotkey` | `caps lock` | Diktier-Taste |
| `language` | `de` | Sprache der Spracherkennung |
| `stt_engine` | `local` | Erkennung für Diktate: `local` (auf diesem PC) oder `elevenlabs` (Cloud, eigener Schlüssel nötig) |
| `model` | `large-v3-turbo` | Lokales Sprachmodell: Whisper (`tiny` bis `large-v3`) oder Parakeet v3 |
| `device` | `auto` | `auto`, `cuda` oder `cpu` |
| `model_idle_unload_min` | `5` | Sprachmodell nach so vielen Minuten ohne Diktat entladen, `0` = nie |
| `dictation_live_text` | `true` | Text schon beim Sprechen zeigen |
| `dictation_live_mode` | `type` | `type`: laufend direkt ins Feld schreiben (nur mit einer einzelnen Diktier-Taste und auslesbarem Textfeld, sonst Vorschau), `overlay`: grau und kursiv als Vorschau an der Schreibmarke |
| `remove_fillers` | `true` | Füllwörter entfernen |
| `duck_audio` | `true` | Systemlautstärke beim Diktieren absenken |
| `llm.enabled` | `false` | KI-Feinschliff über LM Studio |
| `llm.base_url` | `http://localhost:1234/v1` | Adresse des LM-Studio-Servers |

</details>

## Datenschutz

- **Audio und Text bleiben auf deinem PC.** Die Spracherkennung läuft im Standard lokal.
- **ElevenLabs ist freiwillig.** Schaltest du es ein, gehen der Ton deiner Diktate und die Begriffe aus deinem Wörterbuch an ElevenLabs. Notizen, Importe und „Transkript neu erzeugen“ bleiben immer lokal.
- **Kein mitgelieferter Schlüssel:** Murmel enthält keinen ElevenLabs-Schlüssel, jeder trägt in den Einstellungen seinen [eigenen](https://elevenlabs.io/app/settings/api-keys) mit dem Recht „Speech to Text“ ein. Er wird mit Windows (DPAPI) verschlüsselt im Account-Ordner gespeichert.
- **Accounts sind lokal.** Passwörter werden mit scrypt gehasht.
- **Daten liegen unter** `%APPDATA%\Murmel\accounts\<id>\`. Du kannst den Ordner jederzeit löschen oder sichern.
- **Netzwerkzugriffe** gibt es nur für den einmaligen Modell-Download von Hugging Face (bei Parakeet zusätzlich eine Programmbibliothek von GitHub) und, falls aktiviert, für ElevenLabs und deinen lokalen LM-Studio-Server.

## Fehlerbehebung

| Problem | Lösung |
|---|---|
| Status zeigt „Bereit · CPU“ statt „CUDA“ | NVIDIA-Treiber aktualisieren. Bei Quellcode-Installation die `nvidia-*`-Pakete installieren. |
| Diktier-Taste reagiert nicht | Prüfen, ob eine andere Anwendung dieselbe Taste belegt, etwa Wispr Flow. |
| Fehler bei der Spracherkennung | `%APPDATA%\Murmel\engine.log` öffnen und den Eintrag in einem [Issue](https://github.com/Voidlesh/Murmel/issues) beilegen. |

## Entwicklung

<details>
<summary><b>Tests, Aufbau und Start für Entwickler</b></summary>

Murmel besteht aus zwei Teilen, die über einen lokalen WebSocket (`127.0.0.1:47821`) sprechen:

- `engine/`: Python-Backend mit Hotkey, Aufnahme, Whisper, Text-Pipeline, SQLite und Accounts
- `app/`: Electron-Oberfläche mit Dashboard und Island-Overlay

```powershell
# Unit-Tests
.venv\Scripts\python.exe -m pytest tests

# Oberfläche direkt auf einer Seite öffnen
cd app
npx electron . --page=insights --tab=voice
```

Die End-to-End-Skripte in `tests/` (`e2e_engine.py`, `e2e_hotkey.py`) setzen eine laufende Engine voraus.

</details>

## Mitwirken

Beiträge sind willkommen: Fehlerberichte, Ideen und Pull Requests. Details stehen in [CONTRIBUTING.md](CONTRIBUTING.md).

## Lizenz

Murmel steht unter der [MIT-Lizenz](LICENSE).

## Danksagung

Murmel baut auf [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [OpenAI Whisper](https://github.com/openai/whisper), [CTranslate2](https://github.com/OpenNMT/CTranslate2), [Electron](https://www.electronjs.org/) und weiteren Open-Source-Projekten auf. Das wählbare Modell [Parakeet TDT 0.6b v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3) stammt von NVIDIA ([CC-BY 4.0](https://creativecommons.org/licenses/by/4.0/), als GGUF verkleinert) und läuft mit [parakeet.cpp](https://github.com/mudler/parakeet.cpp) (MIT). Die Liste der übrigen Pakete steht in den Abhängigkeiten von `requirements.txt` und `app/package.json`. Funktionsumfang und Bedienung orientieren sich an [Wispr Flow](https://wisprflow.ai/).

Schriften und Icons kommen von [Fontsource](https://fontsource.org/) (Figtree, EB Garamond) und [Lucide](https://lucide.dev/). Hintergrundfotos stammen von [Unsplash](https://unsplash.com/license).
