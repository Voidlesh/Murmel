"""Live text typed straight into the focused field: finished pieces go in while speaking, the release only fixes the end."""
import asyncio
import dataclasses

import numpy as np
import pytest

from engine import config, output, server
from engine.audio import SAMPLE_RATE
from engine.sttproc import SttResult
from test_dictation_live import FakeRecorder, FakeTranscriber, live_messages, silence, tone, wait_for


class FakeField:
    """The text field of the target app as Murmel's keystrokes see it."""

    def __init__(self, before: str = "") -> None:
        self.text = before
        self.window = 42
        self.readable = True
        self.selected = False
        self.paste_fails = False
        self.backspaces = 0
        self.selected_chars = 0  # characters selected before the cursor (Shift+Left)
        self.replacements = 0
        self.pastes: list[str] = []

    def paste(self, text: str, history: bool = True) -> None:
        assert not history  # live fragments must stay out of the Win+V history
        if self.paste_fails:
            raise OSError("Zwischenablage ist gesperrt")
        self.pastes.append(text)
        self.text = self._drop_selection() + text

    def backspace(self, count: int, stop=lambda: False) -> int:
        for sent in range(count):
            if stop():
                return sent
            self.backspaces += 1
            self.text = self.text[:-1]
        return count

    def _drop_selection(self) -> str:
        kept = self.text[: len(self.text) - self.selected_chars]
        if self.selected_chars:
            self.replacements += 1
        self.selected_chars = 0
        return kept

    def select_back(self, count: int, stop=lambda: False) -> int:
        for sent in range(count):
            if stop():
                return sent
            self.selected_chars += 1
        return count

    def select_exact(self, count: int) -> str:
        self.selected_chars = count
        return self.text[len(self.text) - count:]

    def selection(self) -> str:
        return self.text[len(self.text) - self.selected_chars:] if self.selected_chars else ""

    def key(self, name: str) -> None:
        if name == "backspace":
            self.text = self._drop_selection() if self.selected_chars else self.text[:-1]
        elif name == "right":
            self.selected_chars = 0

    def before_caret(self, count: int):
        if not self.readable:
            return None
        return output.CaretText(self.text[max(0, len(self.text) - count - 8):], self.selected)


@pytest.fixture
def field():
    return FakeField("Lieber Max, ")


@pytest.fixture
def engine(tmp_path, monkeypatch, field):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "DICTATION_TICK_S", 0.01)
    monkeypatch.setattr(server, "PREVIEW_INTERVAL_S", 0.01)
    monkeypatch.setattr(output, "caret_rect", lambda: [100, 200, 2, 18])
    monkeypatch.setattr(output, "foreground_app", lambda: ("notepad.exe", "Unbenannt"))
    monkeypatch.setattr(output, "focused_text_input", lambda: True)
    monkeypatch.setattr(output, "foreground_window", lambda: field.window)
    monkeypatch.setattr(output, "send_paste", field.paste)
    monkeypatch.setattr(output, "send_backspaces", field.backspace)
    monkeypatch.setattr(output, "send_select_back", field.select_back)
    monkeypatch.setattr(output, "send_key", field.key)
    monkeypatch.setattr(output, "select_before_caret", field.select_exact)
    monkeypatch.setattr(output, "selected_text", field.selection)
    monkeypatch.setattr(output, "text_before_caret", field.before_caret)
    clipboard = {"saved": [], "restored": []}
    monkeypatch.setattr(output, "get_clipboard_text", lambda: clipboard["saved"].append(1) or "alt")
    monkeypatch.setattr(output, "restore_clipboard_later", lambda previous: clipboard["restored"].append(previous))
    pasted: list[str] = []
    monkeypatch.setattr(output, "paste_text", lambda text, restore: pasted.append(text))
    eng = server.Engine()
    account = eng.accounts.register("Ann", "ann@example.de", "geheim123")
    eng._activate(account)
    eng.settings = {**eng.settings, "duck_audio": False, "keep_audio": False, "remove_fillers": False, "beam_size": 5,
                    "voice_commands": False}
    eng.recorder = FakeRecorder()
    eng.transcriber = FakeTranscriber()
    eng.state = "idle"
    eng.pasted = pasted
    eng.clipboard = clipboard
    eng.sent = []

    async def capture(msg):
        eng.sent.append(msg)

    eng.broadcast = capture
    return eng


def speak_two_pieces(engine, field, between=None):
    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: field.pastes)
        if between:
            between()
        engine.recorder.push(tone(2))
        await engine.stop_recording()

    asyncio.run(scenario())


def test_finished_pieces_are_typed_into_the_field_while_speaking(engine, field):
    seen_while_speaking = []
    speak_two_pieces(engine, field, between=lambda: seen_while_speaking.append(field.text))

    assert seen_while_speaking == ["Lieber Max, Teil1"]  # already in the field, the period waits for the release
    assert field.text == "Lieber Max, Teil1 teil2."
    assert field.backspaces == 0  # nothing had to be taken back
    assert engine.pasted == []  # no second paste of the whole text
    transcript = next(m for m in engine.sent if m["type"] == "transcript")["item"]
    assert transcript["pasted"] and transcript["text"] == "Teil1 teil2."
    assert engine.state == "idle"


def test_typing_mode_shows_no_grey_overlay(engine, field):
    speak_two_pieces(engine, field)

    assert all(not m["text"] and not m["tail"] for m in live_messages(engine))


def test_the_clipboard_is_saved_once_and_restored_at_the_end(engine, field):
    speak_two_pieces(engine, field)

    assert len(engine.clipboard["saved"]) == 1
    assert engine.clipboard["restored"] == ["alt"]


def test_switching_windows_stops_typing_and_offers_the_text_to_copy(engine, field):
    def switch():
        field.window = 7

    speak_two_pieces(engine, field, between=switch)

    assert field.text == "Lieber Max, Teil1"  # nothing typed into the other window, nothing deleted
    assert any(m["type"] == "copy_panel" and m["text"] == "Teil1 teil2." for m in engine.sent)
    assert any(m["type"] == "notice" and m.get("warning") for m in engine.sent)
    assert engine.clipboard["restored"] == ["alt"]


def test_a_moved_cursor_is_never_deleted_into(engine, field):
    def click_elsewhere():
        field.text += " und noch was"  # the user typed or clicked; the end is not Murmel's text anymore

    speak_two_pieces(engine, field, between=click_elsewhere)

    assert field.backspaces == 0
    assert field.text == "Lieber Max, Teil1 und noch was"
    assert any(m["type"] == "copy_panel" and m["text"] == "Teil1 teil2." for m in engine.sent)


def test_a_field_that_cannot_be_read_back_gets_the_preview_instead(engine, field):
    field.readable = False

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.pastes == [] and field.backspaces == 0  # a correction there could not be checked
    assert engine.pasted == ["Teil1."]


def test_text_selected_at_the_start_is_kept_until_the_release(engine, field):
    field.selected = True  # the first words would replace it, and Esc could not bring it back

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        assert field.pastes == [] and field.text == "Lieber Max, "
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.pastes == [] and engine.pasted == ["Teil1."]


def test_a_field_that_stops_answering_is_not_deleted_into(engine, field):
    def go_unreadable():
        field.readable = False  # e.g. another field in the same window without UI Automation

    speak_two_pieces(engine, field, between=go_unreadable)

    assert field.backspaces == 0
    assert any(m["type"] == "copy_panel" and m["text"] == "Teil1 teil2." for m in engine.sent)


def test_a_selection_is_never_deleted_or_replaced(engine, field):
    def select_text():
        field.selected = True  # Ctrl+A in hands-free mode: Backspace would delete all of it

    speak_two_pieces(engine, field, between=select_text)

    assert field.backspaces == 0
    assert field.text == "Lieber Max, Teil1"
    assert any(m["type"] == "copy_panel" for m in engine.sent)


def test_a_failing_paste_keeps_the_text_for_copying(engine, field):
    def lock_clipboard():
        field.paste_fails = True

    speak_two_pieces(engine, field, between=lock_clipboard)

    assert field.text == "Lieber Max, Teil1"  # the period went, the new end could not be pasted
    transcript = next(m for m in engine.sent if m["type"] == "transcript")["item"]
    assert not transcript["pasted"]
    assert any(m["type"] == "copy_panel" and m["text"] == "Teil1 teil2." for m in engine.sent)
    assert any(m["type"] == "notice" and "Einfügen" in m["text"] for m in engine.sent)
    assert engine.clipboard["restored"] == ["alt"]


def test_an_error_on_release_still_gives_the_clipboard_back(engine, field):
    real = engine._process_text

    def fail_on_release(raw, polish):
        if polish:
            raise RuntimeError("kaputt")
        return real(raw, polish)

    engine._process_text = fail_on_release
    speak_two_pieces(engine, field)

    assert engine.state == "error"
    assert engine.clipboard["restored"] == ["alt"]


def test_with_ai_polish_the_whole_text_may_be_replaced(engine, field, monkeypatch):
    from engine import llm

    monkeypatch.setattr(llm, "polish", lambda text, *args: "Hallo zusammen, alles klar")
    real = engine.transcriber.transcribe
    engine.transcriber.transcribe = lambda *a, **k: dataclasses.replace(real(*a, **k), text="eins zwei drei")
    engine.settings = {**engine.settings, "llm": {**engine.settings["llm"], "enabled": True}}
    speak_two_pieces(engine, field)

    assert field.text == "Lieber Max, Hallo zusammen, alles klar."
    assert field.backspaces == len("Eins zwei drei")  # only Murmel's own text was taken back


def test_without_a_text_field_the_overlay_is_used(engine, field, monkeypatch):
    monkeypatch.setattr(output, "focused_text_input", lambda: False)
    engine.settings = {**engine.settings, "copy_fallback": False}

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.pastes == []
    assert len(engine.pasted) == 1


def test_a_key_combination_gets_the_preview_instead_of_typing(engine, field):
    engine.settings = {**engine.settings, "hotkey": "ctrl+windows"}

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        engine.recorder.push(tone(2))
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.pastes == []  # Ctrl+V while Ctrl+Win is held would be another shortcut
    assert engine.pasted == ["Teil1 teil2."]  # the normal paste after the release


def test_switching_windows_before_anything_was_typed_pastes_normally(engine, field):
    async def scenario():
        await engine.start_recording()
        field.window = 7
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: engine.transcriber.calls)
        engine.recorder.push(tone(2))
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.pastes == []
    assert engine.pasted == ["Teil1 teil2."]
    assert not any(m["type"] == "notice" and m.get("warning") for m in engine.sent)


def test_cancel_leaves_the_typed_text_alone_and_says_so(engine, field):
    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: field.pastes)
        await engine.cancel_recording()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert field.text == "Lieber Max, Teil1"
    assert field.backspaces == 0  # Esc may have moved the focus; deleting could hit something else
    assert any(m["type"] == "notice" and "Strg+Z" in m["text"] for m in engine.sent)
    assert engine.clipboard["restored"] == ["alt"]
    assert engine.state_detail == "Abgebrochen"


def test_overlay_mode_keeps_the_old_behaviour(engine, field):
    engine.settings = {**engine.settings, "dictation_live_mode": "overlay"}

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.pastes == []
    assert len(engine.pasted) == 1


class GrowingTranscriber(FakeTranscriber):
    """Provisional passes (beam 1) hear one word per 0.6 s of speech, plus the start of the next one; the finished
    piece is the whole sentence."""

    WORDS = ["Heute", "gehen", "wir", "zusammen", "ins", "Kino"]

    def transcribe(self, audio, language, beam_size, vocabulary, strict=False, context="", draft=False):
        self.calls.append({"seconds": audio.size / SAMPLE_RATE, "beam": beam_size, "context": context})
        if beam_size != 1:
            return SttResult(" ".join(self.WORDS) + ".", "de", 1)
        heard = round(audio.size / SAMPLE_RATE / 0.6) + 1
        return SttResult(" ".join(self.WORDS[:heard]) + ".", "de", 1)


def test_words_go_into_the_field_one_by_one_while_speaking(engine, field):
    engine.transcriber = GrowingTranscriber()
    seen: list[str] = []

    async def scenario():
        await engine.start_recording()
        for _ in range(4):  # no pause: no piece is cut, only the provisional passes type
            engine.recorder.push(tone(0.6))
            await wait_for(lambda: field.text not in seen[-1:] and field.pastes)
            seen.append(field.text)
        await engine.stop_recording()

    asyncio.run(scenario())

    assert seen[0] == "Lieber Max, Heute"
    assert seen[1] == "Lieber Max, Heute gehen"  # word by word, no period while speaking
    assert field.text == "Lieber Max, Heute gehen wir zusammen ins Kino."
    assert field.backspaces == 0  # the words only grew, nothing was taken back


def test_provisional_words_of_a_piece_that_turns_out_empty_are_taken_back(engine, field):
    engine.transcriber = GrowingTranscriber()
    engine.transcriber.WORDS = ["Hm", "ja", "so"]

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(tone(0.6))
        await wait_for(lambda: field.pastes)
        engine.transcriber.transcribe = lambda *a, **k: SttResult("", "de", 1)  # the finished piece is only noise
        engine.recorder.push(np.concatenate([tone(3), silence(1.0)]))
        await wait_for(lambda: field.text == "Lieber Max, ")
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.text == "Lieber Max, "


def test_invented_subtitle_lines_never_go_into_the_field(engine, field):
    engine.transcriber.transcribe = lambda *a, **k: SttResult("Untertitel im Auftrag des ZDF, 2021", "de", 1)

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(tone(1.5))
        await asyncio.sleep(0.3)  # several provisional passes run meanwhile
        await engine.stop_recording()

    asyncio.run(scenario())

    assert field.pastes == []
