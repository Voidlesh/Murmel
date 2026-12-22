"""The smallest edit at the end of the field that turns what was typed into what it should say."""
from engine import livetype, output
from engine.livetype import LiveTyper, edit_field, plan_edit, tail_matches
from engine.output import CaretText


def test_esc_stops_backspaces_that_are_already_going_out(monkeypatch):
    typer = LiveTyper(window=1, typed="Hallo Welt.")
    keys: list[str] = []

    def press(key):
        keys.append(key)
        if len(keys) == 2:
            typer.aborted = True  # Esc arrives while Murmel is deleting

    monkeypatch.setattr(output, "foreground_window", lambda: 1)
    monkeypatch.setattr(output, "text_before_caret", lambda n: CaretText("Hallo Welt.", False))
    monkeypatch.setattr(output, "get_clipboard_text", lambda: None)
    monkeypatch.setattr(output.keyboard, "send", press)
    monkeypatch.setattr(output, "send_paste", lambda text, history=True: keys.append("paste"))
    monkeypatch.setattr(output.time, "sleep", lambda s: None)

    assert edit_field(typer, "Hallo.", keep_clipboard=False) is False

    assert keys == ["backspace", "backspace"]  # stopped at once, nothing pasted afterwards
    assert typer.typed == "Hallo Wel"


def test_a_typed_text_is_safe_to_extend_only_when_the_field_ends_with_it():
    assert livetype.tail_matches(CaretText("Lieber Max, Hallo", False), "Hallo") is True
    assert livetype.tail_matches(CaretText("Lieber Max, Hallo", True), "Hallo") is False  # a selection
    assert livetype.tail_matches(CaretText(None, False), "Hallo") is False


def test_appending_needs_no_deletion():
    assert plan_edit("Hallo.", "Hallo. Wie geht's?") == (0, " Wie geht's?")


def test_a_changed_end_is_deleted_and_retyped():
    assert plan_edit("Teil1.", "Teil1 teil2.") == (1, " teil2.")


def test_nothing_typed_types_everything():
    assert plan_edit("", "Hallo.") == (0, "Hallo.")


def test_identical_text_needs_no_edit():
    assert plan_edit("Hallo.", "Hallo.") == (0, "")


def test_a_shorter_target_only_deletes():
    assert plan_edit("Ähm hallo.", "Ähm") == (7, "")


def test_an_unreadable_field_is_never_safe():
    assert tail_matches(None, "Hallo") is False


def test_the_field_must_end_with_the_typed_text():
    assert tail_matches(CaretText("Lieber Max, Hallo Welt.", False), "Hallo Welt.") is True
    assert tail_matches(CaretText("Hallo Welt. Noch was", False), "Hallo Welt.") is False


def test_line_breaks_and_non_breaking_spaces_count_as_one_key():
    assert tail_matches(CaretText("Hallo\r\nWelt\xa0und mehr", False), "Hallo\nWelt und mehr") is True


def test_a_swallowed_space_does_not_match_because_backspaces_would_overshoot():
    assert tail_matches(CaretText("Hallo Welt.", False), "Hallo Welt. ") is False
    assert tail_matches(CaretText("Hallo\nWelt", False), "Hallo\n\nWelt") is False


def test_the_last_provisional_word_is_held_back():
    assert livetype.grow_tail("", "Ich gehe heute na") == "Ich gehe heute"


def test_provisional_words_only_grow_so_the_field_does_not_flicker():
    assert livetype.grow_tail("Ich gehe heute", "Ich geh heute") == "Ich gehe heute"  # no more words: unchanged
    assert livetype.grow_tail("Ich gehe heute", "Ich gehe heute nach Hau") == "Ich gehe heute nach"


def test_a_longer_pass_may_correct_an_earlier_provisional_word():
    assert livetype.grow_tail("Ich geh", "Ich gehe heute nach") == "Ich gehe heute"


def test_the_closing_period_waits_for_the_release():
    assert livetype.while_speaking("Hallo Welt.") == "Hallo Welt"
    assert livetype.while_speaking("Erstens. Zweitens") == "Erstens. Zweitens"
    assert livetype.while_speaking("Und dann...") == "Und dann..."
    assert livetype.while_speaking("Wirklich?") == "Wirklich?"


def test_a_correction_far_back_waits_and_new_words_are_appended():
    typed = "Ok zu diesem Feature kurz ich teste das"
    target = "Okay zu diesem Feature kurz ich teste das jetzt gerade"
    assert livetype.live_target(typed, target) == "Ok zu diesem Feature kurz ich teste das jetzt gerade"


def test_a_change_of_the_last_word_is_made_at_once():
    assert livetype.live_target("ich teste das jetz", "ich teste das jetzt gerade") == "ich teste das jetzt gerade"


def test_a_finished_piece_may_correct_its_own_words():
    typed = "Ok zu diesem Feature kurz ich teste das"
    target = "Okay, zu diesem Feature kurz. Ich teste das"
    assert livetype.live_target(typed, target, livetype.PIECE_REWRITE_MAX) == target


def test_words_beyond_a_cut_stay_in_the_field():
    typed = "also wenn ich einfach diese Taste halte dann"
    target = "Also wenn ich einfach diese Taste"  # the piece ends at the cut, the rest comes with the next pass
    assert livetype.live_target(typed, target, livetype.PIECE_REWRITE_MAX) == "Also wenn ich einfach diese Taste halte dann"


def test_without_a_sure_place_nothing_is_appended_rather_than_a_guess():
    typed = "also diese entfernt"
    target = "Also die Entferntaste halte dann löscht es"
    assert livetype.live_target(typed, target) == typed  # the finished piece or the next pass fixes it


def test_a_last_word_cut_off_too_early_is_completed():
    typed = "also diese entfernt"
    target = "Also diese entferntaste halte dann löscht es"
    assert livetype.live_target(typed, target) == "also diese entferntaste halte dann löscht es"


def test_repeated_phrases_append_at_the_nearest_place():
    typed = "und die Taste und die"
    target = "Und die Taste und die Maus und die Tür"
    assert livetype.live_target(typed, target).endswith("und die Maus und die Tür")


def _replace_setup(monkeypatch, selected_text, keys):
    monkeypatch.setattr(output, "foreground_window", lambda: 1)
    monkeypatch.setattr(output, "text_before_caret", lambda n: CaretText("x" * 40, False))
    monkeypatch.setattr(output, "get_clipboard_text", lambda: None)
    monkeypatch.setattr(output, "select_before_caret", lambda n: keys.append(("select", n)) or selected_text)
    monkeypatch.setattr(output, "send_key", lambda k: keys.append(("key", k)))
    monkeypatch.setattr(output, "send_paste", lambda text, history=True: keys.append(("paste", text)))


def test_a_long_stretch_is_replaced_in_one_step_not_deleted_letter_by_letter(monkeypatch):
    keys = []
    _replace_setup(monkeypatch, "x" * 40, keys)
    typer = LiveTyper(window=1, typed="x" * 40)

    assert edit_field(typer, "y" * 40, keep_clipboard=False)
    assert keys == [("select", 40), ("paste", "y" * 40)]
    assert typer.typed == "y" * 40


def test_a_selection_that_reaches_into_the_users_text_is_never_overwritten(monkeypatch):
    keys = []
    _replace_setup(monkeypatch, "Mein eigener Satz. " + "x" * 21, keys)  # the app counted characters differently
    typer = LiveTyper(window=1, typed="x" * 40)

    assert not edit_field(typer, "y" * 40, keep_clipboard=False)
    assert ("key", "right") in keys and not any(k[0] == "paste" for k in keys)
    assert typer.typed == "x" * 40 and typer.broken == livetype.BROKEN_CURSOR


def test_without_ui_automation_selection_shift_left_is_checked_the_same_way(monkeypatch):
    keys = []
    _replace_setup(monkeypatch, None, keys)
    monkeypatch.setattr(output, "send_select_back", lambda n, stop: keys.append(("shift+left", n)) or n)
    monkeypatch.setattr(output, "selected_text", lambda: "x" * 40)
    typer = LiveTyper(window=1, typed="x" * 40)

    assert edit_field(typer, "y" * 40, keep_clipboard=False)
    assert ("shift+left", 40) in keys and ("paste", "y" * 40) in keys


def test_esc_while_selecting_leaves_the_text_and_drops_the_selection(monkeypatch):
    keys = []
    typer = LiveTyper(window=1, typed="x" * 40)
    _replace_setup(monkeypatch, None, keys)

    def select(n, stop):
        typer.aborted = True
        return 3

    monkeypatch.setattr(output, "send_select_back", select)

    assert not edit_field(typer, "y" * 40, keep_clipboard=False)
    assert ("key", "right") in keys and not any(k[0] == "paste" for k in keys)
    assert typer.typed == "x" * 40 and not typer.broken


def test_an_app_that_shows_no_selection_yet_gets_shift_left_instead(monkeypatch):
    keys = []
    _replace_setup(monkeypatch, "", keys)  # Chromium: the UI Automation selection is not visible yet
    monkeypatch.setattr(output, "send_select_back", lambda n, stop: keys.append(("shift+left", n)) or n)
    monkeypatch.setattr(output, "selected_text", lambda: "x" * 40)
    typer = LiveTyper(window=1, typed="x" * 40)

    assert edit_field(typer, "y" * 40, keep_clipboard=False)
    assert ("shift+left", 40) in keys and ("paste", "y" * 40) in keys


def test_misheard_last_words_do_not_stop_the_live_text():
    # "Hallo?" differs far back, so only the end may change: without replacing "über die" nothing more would appear
    typed = "Hallo? Das ist ein Test und danach über die"
    target = "Hallo, das ist ein Test und danach schreibe ich eine E-Mail"
    assert livetype.live_target(typed, target) == "Hallo? Das ist ein Test und danach schreibe ich eine E-Mail"


def test_misheard_words_stay_when_the_place_to_go_on_is_unclear():
    typed = "Hallo? Das ist ein Test und danach über die"
    far = "Hallo, wir reden heute noch einmal ganz in Ruhe darüber und danach schreibe ich eine E-Mail"
    shorter = "Hallo, das ist ein Test und danach schreibe"
    assert livetype.live_target(typed, far) == typed
    assert livetype.live_target(typed, shorter) == typed


def test_a_finished_piece_of_30_seconds_may_correct_its_own_words():
    typed = "Hallo? " + "das ist ein Test " * 26 + "ende"
    target = "Hallo, " + "das ist ein Test " * 26 + "ende"
    assert livetype.live_target(typed, target) == typed
    assert livetype.live_target(typed, target, livetype.PIECE_REWRITE_MAX) == target


def test_misheard_words_of_normal_length_do_not_stop_the_live_text_either():
    typed = "Hallo? Ich brauche dafür bestimmte Unterlagen"
    target = "Hallo, ich brauche dafür bestimmt Unterlagen von der Bank und"
    assert livetype.live_target(typed, target) == "Hallo? Ich brauche dafür bestimmt Unterlagen von der Bank und"


def test_line_breaks_stay_when_the_text_goes_on():
    typed = "Hallo? Das ist der erste Punkt.\nUnd die"
    target = "Hallo, das ist der erste Punkt.\nUnter dem Dach\n\nist es warm"
    assert livetype.live_target(typed, target) == "Hallo? Das ist der erste Punkt.\nUnter dem Dach\n\nist es warm"


def test_words_beyond_a_cut_stay_when_the_piece_corrects_its_last_word():
    typed = "Heute war ich bei Oma und dann haben wir gelacht"
    target = "Heute war ich bei Omar"
    assert livetype.live_target(typed, target, livetype.PIECE_REWRITE_MAX) == "Heute war ich bei Omar und dann haben wir gelacht"


def test_an_emoji_of_several_characters_is_never_deleted_by_counting(monkeypatch):
    keys = []
    _replace_setup(monkeypatch, "\u2764\ufe0f", keys)
    monkeypatch.setattr(output, "text_before_caret", lambda n: CaretText("Mama: \u2764\ufe0f", False))
    typer = LiveTyper(window=1, typed="\u2764\ufe0f")

    assert edit_field(typer, "Herz", keep_clipboard=False)
    assert keys == [("select", 2), ("paste", "Herz")]


def test_switching_windows_while_selecting_sends_no_further_key(monkeypatch):
    keys, window = [], [1]
    _replace_setup(monkeypatch, None, keys)
    monkeypatch.setattr(output, "foreground_window", lambda: window[0])

    def select_back(count, stop):
        window[0] = 2
        assert stop()
        return 1

    monkeypatch.setattr(output, "send_select_back", select_back)
    monkeypatch.setattr(output, "selected_text", lambda: "x" * 40)
    typer = LiveTyper(window=1, typed="x" * 40)

    assert not edit_field(typer, "y" * 40, keep_clipboard=False)
    assert typer.broken == livetype.BROKEN_WINDOW and not [k for k in keys if k[0] in ("key", "paste")]


def test_a_phrase_said_before_does_not_bring_the_whole_passage_again():
    typed = "Hallo? Ich glaube das ist ein guter Plan und wir sollten morgen anfangen das ist"
    target = "Hallo, ich glaube das ist ein guter Plan und wir sollten morgen anfangen dass es klappt"
    assert livetype.live_target(typed, target).count("guter Plan") == 1
    assert livetype.live_target(typed, target).endswith("morgen anfangen dass es klappt")
