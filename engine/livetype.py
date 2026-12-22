"""Live text typed straight into the focused field while dictating.

Only the end of the field is ever touched: the part of the typed text that no longer matches is deleted with
Backspace and the new end is pasted. Before every change the text before the cursor is read back (UI Automation).
Murmel only types into fields it can read, and stops as soon as the field does not end with its own text, so a moved
cursor, a selection or another field never costs the user their own text."""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass

from . import output

log = logging.getLogger(__name__)

BROKEN_WINDOW = "window"
BROKEN_CURSOR = "cursor"
BROKEN_ERROR = "error"
BROKEN_REASONS = {
    BROKEN_WINDOW: "du das Fenster gewechselt hast",
    BROKEN_CURSOR: "die Schreibmarke nicht mehr hinter dem Text stand",
    BROKEN_ERROR: "das Einfügen nicht geklappt hat",
}


def plan_edit(typed: str, target: str) -> tuple[int, str]:
    """(characters to delete at the end, text to add after that) that turn typed into target."""
    same = 0
    for a, b in zip(typed, target):
        if a != b:
            break
        same += 1
    return len(typed) - same, target[same:]


def grow_tail(shown: str, hypothesis: str) -> str:
    """The words of the newest provisional transcript that go into the field while speaking.

    The last word is held back: it is often cut off mid-word and changes with the next pass. The text only grows:
    a pass with no more words than are already shown leaves the field alone, so it does not flicker back and forth.
    """
    candidate = hypothesis.split()[:-1]
    if len(candidate) <= len(shown.split()):
        return shown
    return " ".join(candidate)


LIVE_REWRITE_MAX = 15  # characters: while speaking, only about the last word may be deleted and typed again
PIECE_REWRITE_MAX = 600  # characters: a finished piece (at most 30 s of speech) may correct its own words at once
ANCHOR_WORDS = 2  # the last typed words that must be found again in the new text to append after them
MISHEARD_MAX = 5  # so many typed words at the end may be misheard and are replaced to go on
MISHEARD_REWRITE_MAX = 60  # characters: and so much text at most
ANCHOR_SHIFT = 3  # words: the place to go on from must lie about where it is expected, or whole passages would repeat


def _norm(word: str) -> str:
    return "".join(c for c in word.lower() if c.isalnum())


def live_target(typed: str, target: str, rewrite_max: int = LIVE_REWRITE_MAX) -> str:
    """What the field should show while speaking. A small change at the end is made at once. A correction further
    back (a recognition pass changed an early word, a piece was cut) would delete a long stretch the user is reading:
    it waits for the release, and only the new words are appended after the text that is already there. Misheard words
    at the very end are replaced on the way: otherwise the text would stand still until the piece is finished."""
    target = _keep_words_beyond(typed, target, finished_piece=rewrite_max > LIVE_REWRITE_MAX)
    delete, _add = plan_edit(typed, target)
    if not typed or delete <= rewrite_max:
        return target
    typed_words, target_words = typed.split(), target.split()
    place = _place_after(typed_words, target_words, ANCHOR_SHIFT)
    if place is not None:
        return typed + _after_words(target, place)
    for misheard in range(1, min(MISHEARD_MAX, len(typed_words) - ANCHOR_WORDS) + 1):
        kept = typed.rsplit(None, misheard)[0]
        if len(typed) - len(kept) > MISHEARD_REWRITE_MAX:
            break
        place = _place_after(typed_words[:-misheard], target_words, ANCHOR_SHIFT)
        if place is not None and len(target_words) - place >= misheard:
            return kept + _after_words(target, place)
    return typed


def _keep_words_beyond(typed: str, target: str, finished_piece: bool) -> str:
    """A piece was just cut: its finished text ends earlier than the provisional words already in the field. Those
    words stay (the next pass brings them back anyway) instead of vanishing and reappearing a moment later. The last
    words of a finished piece may be new spellings: then the place is found by the words before them."""
    typed_words, target_words = typed.split(), target.split()
    if not target_words or len(typed_words) <= len(target_words):
        return target
    corrected_max = min(ANCHOR_WORDS, max(0, len(target_words) - ANCHOR_WORDS)) if finished_piece else 0
    for corrected in range(corrected_max + 1):
        known = target_words[:len(target_words) - corrected]
        place = _place_after(known, typed_words, ANCHOR_SHIFT if corrected else None)
        if place is not None:
            return target + _after_words(typed, min(place + corrected, len(typed_words)))
    return target


def _place_after(words: list[str], text: list[str], max_shift: int | None = None) -> int | None:
    """How many words of text belong to words: up to where the last of them appear again (nearest to the same
    position). None without that place, or when it is more than max_shift words away: a guess could repeat or skip."""
    size = min(ANCHOR_WORDS, len(words))
    anchor = [_norm(w) for w in words[-size:]]
    normed = [_norm(w) for w in text]
    hits = [i for i in range(size, len(text) + 1) if normed[i - size:i] == anchor]
    place = min(hits, key=lambda i: abs(i - len(words)), default=None)
    if place is not None and max_shift is not None and abs(place - len(words)) > max_shift:
        return None
    return place


def _after_words(text: str, count: int) -> str:
    """The rest of text after its first count words, with the line breaks and spaces in front of it."""
    ends = [m.end() for m in re.finditer(r"\S+", text)]
    return text[ends[count - 1]:] if count else text


def while_speaking(text: str) -> str:
    """The live text without a closing period: the next words would only delete it again. Release adds it back."""
    text = text.rstrip()
    return text[:-1].rstrip() if text.endswith(".") and not text.endswith("..") else text


def _normalize(text: str) -> str:
    """Only differences that do not change the number of Backspaces: \\r\\n is one key, a no-break space one too."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")


def tail_matches(caret: output.CaretText | None, expected: str) -> bool:
    """Is it safe to delete or add at the cursor: nothing selected, and the field ends with exactly what Murmel
    typed? An unreadable field is never safe."""
    if caret is None or caret.selected or caret.text is None:
        return False
    return _normalize(caret.text).endswith(_normalize(expected))


def field_ready() -> bool:
    """A text field Murmel can read back, with nothing selected; only those are typed into live. Selected text is
    replaced on release, not by the first words: until then Esc still keeps it."""
    if not output.focused_text_input():
        return False
    caret = output.text_before_caret(0)
    return caret is not None and caret.text is not None and not caret.selected


@dataclass
class LiveTyper:
    """What one dictation has typed into one window so far. broken: why typing stopped (the result is then offered
    to copy instead of being typed). aborted: Esc was pressed, no further key may go out."""

    window: int
    typed: str = ""
    broken: str = ""
    aborted: bool = False
    clipboard: str | None = None
    clipboard_saved: bool = False
    released: bool = False


def edit_field(typer: LiveTyper, target: str, keep_clipboard: bool) -> bool:
    """Make the end of the field say target. False (and typer.broken set) when it is no longer safe to type."""
    if typer.broken or typer.aborted:
        return False
    if output.foreground_window() != typer.window:
        typer.broken = BROKEN_WINDOW
        return False
    delete, add = plan_edit(typer.typed, target)
    if not delete and not add:
        return True
    if typer.typed and not tail_matches(output.text_before_caret(len(typer.typed)), typer.typed):
        typer.broken = BROKEN_CURSOR
        return False
    try:
        _send(typer, delete, add, keep_clipboard)
    except Exception:  # noqa: BLE001 - reported to the user, the text goes to the copy panel
        log.exception("Live-Text konnte nicht eingefügt werden")
        typer.broken = BROKEN_ERROR
        return False
    return not typer.aborted and not typer.broken


def _one_key_each(text: str) -> bool:
    """Does Backspace delete exactly one of these characters each time? Apps delete an emoji made of several
    characters at once; counting them would delete the user's own text in front of it."""
    return not any(ord(c) > 0xFFFF or unicodedata.category(c) in ("Mn", "Me", "Cf") for c in text)


def _send(typer: LiveTyper, delete: int, add: str, keep_clipboard: bool) -> None:
    if not typer.clipboard_saved:
        typer.clipboard = output.get_clipboard_text() if keep_clipboard else None
        typer.clipboard_saved = True
    if delete > LIVE_REWRITE_MAX or not _one_key_each(typer.typed[len(typer.typed) - delete:]):
        _replace(typer, delete, add)
        return
    deleted = output.send_backspaces(delete, lambda: _must_stop(typer))
    typer.typed = typer.typed[: len(typer.typed) - deleted]
    if deleted < delete and not typer.aborted:
        typer.broken = BROKEN_WINDOW
    if deleted < delete or not add or typer.aborted:
        return
    output.send_paste(add, history=False)  # the fragments stay out of the Win+V history
    typer.typed += add


def _must_stop(typer: LiveTyper) -> bool:
    """Asked before every single key: after Esc or in another window none may go out."""
    return typer.aborted or output.foreground_window() != typer.window


def _replace(typer: LiveTyper, delete: int, add: str) -> None:
    """A longer stretch is selected and replaced in one step, instead of being deleted letter by letter in view.
    The selection is read back before the paste: apps count some characters differently (emoji, line breaks), and a
    selection that reaches into the user's own text must never be overwritten."""
    expected = typer.typed[len(typer.typed) - delete:]
    selected = output.select_before_caret(delete)
    if not selected:  # UI Automation cannot select here (or shows nothing yet): Shift+Left, checked the same way
        keys = output.send_select_back(delete, lambda: _must_stop(typer))
        selected = output.selected_text() if keys == delete and not typer.aborted else ""
    if output.foreground_window() != typer.window:  # no key may go into the other window
        typer.broken = BROKEN_WINDOW
        return
    if typer.aborted or _normalize(selected or "") != _normalize(expected):
        output.send_key("right")  # drop the selection, the text stays as it was
        if not typer.aborted:
            typer.broken = BROKEN_CURSOR
        return
    if add:
        output.send_paste(add, history=False)
    else:
        output.send_key("backspace")
    typer.typed = typer.typed[: len(typer.typed) - delete] + add


def release(typer: LiveTyper) -> None:
    """Give the user their clipboard back, once, after the last paste."""
    if typer.released:
        return
    typer.released = True
    if typer.clipboard is not None:
        output.restore_clipboard_later(typer.clipboard)


def broken_notice(typer: LiveTyper) -> str:
    reason = BROKEN_REASONS.get(typer.broken, BROKEN_REASONS[BROKEN_ERROR])
    return (f"Murmel hat aufgehört zu schreiben, weil {reason}. Der schon geschriebene Teil bleibt stehen, "
            "der fertige Text liegt zum Kopieren bereit.")
