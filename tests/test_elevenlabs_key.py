"""The API key: every account needs its own, it is stored encrypted and never leaves the engine again."""
import asyncio
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from engine import config, elevenlabs, secretstore, server
from fake_elevenlabs import KEY, FakeElevenLabs
from test_dictation_live import FakeRecorder
from test_dictation_cloud import LocalModel

ROOT = Path(__file__).resolve().parent.parent
REAL_KEY = re.compile(rb"sk_[0-9a-fA-F]{24,}")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setenv("ELEVENLABS_API_KEY", KEY)  # must be ignored everywhere
    monkeypatch.setenv("XI_API_KEY", KEY)
    monkeypatch.setattr(server.HotkeyController, "configure", lambda *_args: None)
    eng = server.Engine()
    eng._activate(eng.accounts.register("Ann", "ann@example.de", "geheim123"))
    eng.recorder = FakeRecorder()
    eng.transcriber = LocalModel()
    eng.state = "idle"
    eng.sent = []

    async def capture(msg):
        eng.sent.append(msg)

    eng.broadcast = capture
    return eng


class Socket:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(data)


def ask(engine, monkeypatch, *calls, fake=None):
    """Calls through the JSON interface the app uses. Returns the replies as text."""
    async def main():
        socket = Socket()
        async with fake or FakeElevenLabs() as url:
            monkeypatch.setattr(elevenlabs, "REALTIME_URL", url)
            for method, params in calls:
                await engine._dispatch(socket, json.dumps({"id": 1, "method": method, "params": params}))
            await asyncio.sleep(0.05)
        return socket.sent

    return asyncio.run(main())


def test_a_new_account_has_no_key_and_cannot_switch(engine, monkeypatch):
    status, refused = ask(
        engine, monkeypatch, ("elevenlabs_status", {}), ("set_settings", {"patch": {"stt_engine": "elevenlabs"}}),
    )

    assert json.loads(status)["result"] == {"stored": False}
    assert "eigenen API-Schlüssel" in json.loads(refused)["error"]
    assert engine.settings["stt_engine"] == "local" and not engine._cloud_on
    assert config.DEFAULTS["stt_engine"] == "local"


def test_a_settings_file_that_demands_elevenlabs_without_a_key_runs_locally(engine):
    config.save_settings({**engine.settings, "stt_engine": "elevenlabs"}, engine.settings_path)
    engine._activate(engine.account)
    assert engine.settings["stt_engine"] == "local"


def test_unknown_engines_are_refused(engine, monkeypatch):
    [reply] = ask(engine, monkeypatch, ("set_settings", {"patch": {"stt_engine": "openai"}}))
    assert "Unbekannte Spracherkennung" in json.loads(reply)["error"]


def test_the_key_shows_up_nowhere(engine, monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    replies = ask(
        engine, monkeypatch, ("elevenlabs_key_check", {"key": f"  {KEY}\n"}), ("elevenlabs_key_save", {"key": f"  {KEY}\n"}),
        ("elevenlabs_status", {}),
        ("set_settings", {"patch": {"stt_engine": "elevenlabs"}}), ("get_settings", {}), ("auth_status", {}),
        ("status", {}), ("elevenlabs_key_save", {"key": KEY, "extra": KEY}),
    )

    assert json.loads(replies[0])["result"] == {"warning": ""}
    assert json.loads(replies[1])["result"] == json.loads(replies[2])["result"] == {"stored": True}
    assert engine.settings["stt_engine"] == "elevenlabs"
    assert KEY not in "".join(replies) + json.dumps(engine.sent)
    # the fake server lives in this process, so only the loggers of the engine and of its connection count
    assert not any(KEY in r.getMessage() for r in caplog.records if r.name.startswith("engine"))
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert any(p.name == secretstore.KEY_FILE for p in files)
    assert not any(KEY.encode() in p.read_bytes() for p in files)
    assert secretstore.load_key(engine.account_dir) == KEY


def test_a_refused_key_is_not_stored(engine, monkeypatch):
    replies = ask(
        engine, monkeypatch, ("elevenlabs_key_check", {"key": "falscher-schluessel-123"}),
        ("elevenlabs_key_check", {"key": "mit leer zeichen und mehr"}), ("elevenlabs_status", {}),
    )
    assert "nicht gespeichert" in json.loads(replies[0])["error"] and "falscher" not in replies[0]
    assert "error" in json.loads(replies[1])
    assert json.loads(replies[2])["result"] == {"stored": False}


def test_a_key_without_credits_is_stored_with_a_warning(engine, monkeypatch):
    fake = FakeElevenLabs()
    fake.error_at_start = "quota_exceeded"
    replies = ask(
        engine, monkeypatch, ("elevenlabs_key_check", {"key": KEY}), ("elevenlabs_key_save", {"key": KEY}), fake=fake,
    )
    assert "Guthaben" in json.loads(replies[0])["result"]["warning"]
    assert secretstore.load_key(engine.account_dir) == KEY


def test_checking_stores_nothing_and_only_a_checked_key_can_be_stored(engine, monkeypatch):
    replies = ask(
        engine, monkeypatch, ("elevenlabs_key_save", {"key": KEY}), ("elevenlabs_key_check", {"key": KEY}),
        ("elevenlabs_status", {}), ("elevenlabs_key_save", {"key": KEY + "0"}),
    )
    assert "error" in json.loads(replies[0]) and "error" in json.loads(replies[3])
    assert json.loads(replies[2])["result"] == {"stored": False}
    assert not (engine.account_dir / secretstore.KEY_FILE).exists()


DIALOG = """
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const body = src.slice(src.indexOf('function editKey'), src.indexOf('async function removeKey'));
const calls = [];
let submit, release, onClose;
const ctx = {
  modal: (_html, options = {}) => { onClose = options.onClose || (() => {});
    return { el: { querySelector: (s) => (s === '#key-form' ? { addEventListener: (_e, f) => { submit = f; } } : { value: 'x' }) }, close: () => onClose() }; },
  call: (method) => { calls.push(method); return new Promise((r) => { release = () => r({ warning: '' }); if (calls.length > 1) release(); }); },
  saveSettings: async (patch) => { calls.push(patch.stt_engine); }, toast: () => {},
};
const editKey = new Function('ctx', 'KEY_URL', 'render', `let keyStored = false; ${body}; return editKey`)(ctx, '', () => {});
editKey(true);
const done = submit({ preventDefault() {} });
if (process.argv[2] === 'cancel') onClose();
release();
done.then(() => console.log(calls.join(' ')));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node.js")
@pytest.mark.parametrize("answer, calls", [
    ("wait", "elevenlabs_key_check elevenlabs_key_save elevenlabs"), ("cancel", "elevenlabs_key_check"),
])
def test_cancelling_the_dialog_during_the_check_stores_and_switches_nothing(answer, calls):
    page = ROOT / "app/renderer/js/pages/settings.js"
    out = subprocess.run(["node", "-e", DIALOG, str(page), answer], capture_output=True, text=True, timeout=30)
    assert out.stdout.strip() == calls, out.stderr


def test_removing_the_key_switches_back_to_the_local_model(engine, monkeypatch):
    monkeypatch.setattr(server, "SttService", lambda *_args: LocalModel())
    secretstore.save_key(engine.account_dir, KEY)
    replies = ask(
        engine, monkeypatch, ("set_settings", {"patch": {"stt_engine": "elevenlabs"}}), ("elevenlabs_key_remove", {}),
    )
    assert json.loads(replies[1])["result"]["stt_engine"] == "local"
    assert not (engine.account_dir / secretstore.KEY_FILE).exists()
    assert json.loads(engine.settings_path.read_text(encoding="utf-8"))["stt_engine"] == "local"


def test_another_account_neither_sees_nor_uses_the_key(engine, monkeypatch):
    monkeypatch.setattr(server, "SttService", lambda *_args: LocalModel())
    secretstore.save_key(engine.account_dir, KEY)
    replies = ask(
        engine, monkeypatch, ("set_settings", {"patch": {"stt_engine": "elevenlabs"}}),
        ("auth_register", {"name": "Bob", "email": "bob@example.de", "password": "geheim123"}),
        ("elevenlabs_status", {}), ("set_settings", {"patch": {"stt_engine": "elevenlabs"}}),
        ("auth_login", {"login": "Ann", "password": "geheim123"}), ("elevenlabs_status", {}),
    )
    assert json.loads(replies[2])["result"] == {"stored": False}
    assert "error" in json.loads(replies[3])
    assert json.loads(replies[5])["result"] == {"stored": True}
    assert engine.settings["stt_engine"] == "elevenlabs"  # Ann's own choice is still there


def test_without_an_account_there_is_no_key(engine, monkeypatch):
    replies = ask(
        engine, monkeypatch, ("auth_logout", {}), ("elevenlabs_status", {}), ("elevenlabs_key_save", {"key": KEY}),
        ("set_settings", {"patch": {"stt_engine": "elevenlabs"}}),
    )
    assert all("error" in json.loads(r) for r in replies[1:])


def test_a_damaged_key_file_counts_as_no_key(engine):
    (engine.account_dir / secretstore.KEY_FILE).write_bytes(b"kaputt")
    assert secretstore.load_key(engine.account_dir) is None


def test_no_versioned_file_contains_a_key():
    assert REAL_KEY.search(KEY.encode())  # the pattern does recognize a key
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT, capture_output=True, check=True,
    ).stdout.decode().split("\0")
    files = [ROOT / name for name in listed if name and (ROOT / name).is_file()]
    assert len(files) > 50
    found = [str(p.relative_to(ROOT)) for p in files if REAL_KEY.search(p.read_bytes())]
    assert not found, f"ElevenLabs-Schlüssel gefunden, sofort entfernen und bei ElevenLabs sperren: {found}"
