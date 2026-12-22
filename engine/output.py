"""Foreground-app detection and pasting text into the focused window."""
from __future__ import annotations

import contextlib
import ctypes
import logging
import threading
import time
from ctypes import wintypes
from typing import Callable, NamedTuple

import comtypes
import comtypes.client
import keyboard
import psutil

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
CLIPBOARD_RETRIES = 10
RESTORE_DELAY_S = 0.6
PASTE_SETTLE_S = 0.08
BACKSPACE_GAP_S = 0.005
READ_BACK_EXTRA = 8

user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
user32.RegisterClipboardFormatW.restype = wintypes.UINT
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
# Clipboard formats that keep a text out of the Win+V history and the cloud clipboard (and away from clipboard tools).
NO_HISTORY_FORMATS = ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory",
                      "CanUploadToCloudClipboard")


def foreground_app() -> tuple[str, str]:
    """Return (process name, window title) of the focused window."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, 512)
    try:
        name = psutil.Process(pid.value).name()
    except (psutil.Error, ValueError):
        name = ""
    return name, title.value


def categorize(app: str, title: str, style_apps: dict[str, list[str]]) -> str:
    """Map the target window to a style category. Title keywords (e.g. 'Gmail'
    in a browser) win over process names so web apps are recognised."""
    app_l, title_l = app.lower(), title.lower()
    for category, needles in style_apps.items():
        for needle in needles:
            n = needle.lower()
            if not n.endswith(".exe") and n and n in title_l:
                return category
    for category, needles in style_apps.items():
        if app_l and app_l in (n.lower() for n in needles):
            return category
    return "other"


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]


def has_text_caret() -> bool:
    """True when the focused window shows a text caret. Classic Win32 edit controls
    expose one; Chromium/Electron apps often do not, so a False here is not proof
    that no text field is focused."""
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(GUITHREADINFO)
    if not user32.GetGUIThreadInfo(0, ctypes.byref(info)):
        return True  # cannot tell, keep the normal paste path
    return bool(info.hwndCaret)


UIA_CLSID = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
UIA_EDIT_CONTROL_TYPE = 50004


def _uia_focus_is_edit() -> bool:
    comtypes.CoInitialize()
    try:
        core = comtypes.client.GetModule("UIAutomationCore.dll")
        automation = comtypes.client.CreateObject(UIA_CLSID, interface=core.IUIAutomation)
        return automation.GetFocusedElement().CurrentControlType == UIA_EDIT_CONTROL_TYPE
    except comtypes.COMError:
        return False
    finally:
        comtypes.CoUninitialize()


def focused_text_input() -> bool:
    """True when the focused control takes typed text. Electron/Chromium apps (Claude, Slack,
    Discord) show no caret, so UI Automation decides there. They expose their fields only after
    the first query, so the engine also asks at recording start to warm them up."""
    return has_text_caret() or _uia_focus_is_edit()


def enable_dpi_awareness() -> None:
    """Per-monitor DPI awareness, so caret positions come in real screen pixels on scaled displays."""
    with contextlib.suppress(Exception):
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            return
    with contextlib.suppress(Exception):
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)  # older Windows 10: per-monitor aware


user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
UIA_TEXT_PATTERN_ID = 10014
UIA_TEXT_PATTERN2_ID = 10024
TEXT_UNIT_CHARACTER = 0
ENDPOINT_START = 0
ENDPOINT_END = 1


def caret_rect() -> list[int] | None:
    """Where the text cursor of the focused app is: [x, y, width, height] in physical screen pixels, or None.

    Classic Win32 fields report their caret directly; Chromium, Electron and WinUI apps only through UI Automation.
    The result is checked against the foreground window, so a stale caret of another window is never used."""
    try:
        window = _foreground_rect()
        if window is None:
            return None
        # UI Automation first: it reports physical pixels for every app. The Win32 caret of a DPI-unaware app
        # would be off by the display scaling, so it is only the fallback for apps without UI Automation.
        for finder in (_uia_caret, _win32_caret):
            rect = finder()
            if rect and _inside(rect, window):
                return rect
    except Exception:  # noqa: BLE001 - no position only means the text shows in the island instead
        log.debug("Schreibmarke nicht gefunden", exc_info=True)
    return None


def _foreground_rect() -> tuple[int, int, int, int] | None:
    hwnd = user32.GetForegroundWindow()
    rect = wintypes.RECT()
    if not hwnd or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def _inside(rect: list[int], window: tuple[int, int, int, int]) -> bool:
    x, y, _w, h = rect
    left, top, right, bottom = window
    return h > 0 and left <= x <= right and top <= y <= bottom


def _win32_caret() -> list[int] | None:
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(GUITHREADINFO)
    if not user32.GetGUIThreadInfo(0, ctypes.byref(info)) or not info.hwndCaret:
        return None
    caret = info.rcCaret
    height = caret.bottom - caret.top
    if height <= 0:
        return None
    point = wintypes.POINT(caret.left, caret.top)
    if not user32.ClientToScreen(info.hwndCaret, ctypes.byref(point)):
        return None
    return [point.x, point.y, max(1, caret.right - caret.left), height]


def _uia_caret() -> list[int] | None:
    comtypes.CoInitialize()
    try:
        core = comtypes.client.GetModule("UIAutomationCore.dll")
        automation = comtypes.client.CreateObject(UIA_CLSID, interface=core.IUIAutomation)
        element = automation.GetFocusedElement()
        ranges = []
        with contextlib.suppress(Exception):
            pattern = element.GetCurrentPattern(UIA_TEXT_PATTERN2_ID)
            if pattern:
                caret = pattern.QueryInterface(core.IUIAutomationTextPattern2).GetCaretRange()
                ranges.append(caret[-1] if isinstance(caret, tuple) else caret)
        with contextlib.suppress(Exception):
            pattern = element.GetCurrentPattern(UIA_TEXT_PATTERN_ID)
            if pattern:
                selection = pattern.QueryInterface(core.IUIAutomationTextPattern).GetSelection()
                if selection.Length:
                    ranges.append(selection.GetElement(0))
        for text_range in ranges:
            rect = _range_rect(text_range)
            if rect:
                return rect
        return None
    finally:
        comtypes.CoUninitialize()


def _range_rect(text_range) -> list[int] | None:
    """Box of a text range. An empty range (a plain caret) often has none: then the right edge of the character before."""
    with contextlib.suppress(Exception):
        boxes = list(text_range.GetBoundingRectangles() or [])
        if len(boxes) >= 4 and boxes[3] > 0:
            left, top, width, height = boxes[:4]
            return [round(left), round(top), max(1, round(width)), round(height)]
    with contextlib.suppress(Exception):
        probe = text_range.Clone()
        probe.MoveEndpointByUnit(ENDPOINT_START, TEXT_UNIT_CHARACTER, -1)
        boxes = list(probe.GetBoundingRectangles() or [])
        if len(boxes) >= 4 and boxes[-1] > 0:
            left, top, width, height = boxes[-4:]
            return [round(left + width), round(top), 1, round(height)]
    return None


def _open_clipboard() -> bool:
    for _ in range(CLIPBOARD_RETRIES):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def get_clipboard_text() -> str | None:
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT) or not _open_clipboard():
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _global_copy(data) -> int:
    size = ctypes.sizeof(data)
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
    ptr = kernel32.GlobalLock(handle)
    ctypes.memmove(ptr, ctypes.addressof(data), size)
    kernel32.GlobalUnlock(handle)
    return handle


def set_clipboard_text(text: str, history: bool = True) -> None:
    """history=False: Windows keeps the text out of the Win+V history (live typing pastes many fragments)."""
    if not _open_clipboard():
        raise OSError("Zwischenablage ist gesperrt")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, _global_copy(ctypes.create_unicode_buffer(text))):
            raise OSError(f"SetClipboardData fehlgeschlagen ({ctypes.get_last_error()})")
        if not history:
            for name in NO_HISTORY_FORMATS:  # a DWORD 0 means "no" for all three
                user32.SetClipboardData(user32.RegisterClipboardFormatW(name), _global_copy(wintypes.DWORD(0)))
    finally:
        user32.CloseClipboard()


def paste_text(text: str, restore_clipboard: bool) -> None:
    previous = get_clipboard_text() if restore_clipboard else None
    send_paste(text)
    if previous is not None:
        restore_clipboard_later(previous)


def send_paste(text: str, history: bool = True) -> None:
    """Paste text at the cursor of the focused app. The clipboard keeps the text; the caller restores it."""
    set_clipboard_text(text, history)
    time.sleep(0.03)
    keyboard.send("ctrl+v")
    time.sleep(PASTE_SETTLE_S)  # the app reads the clipboard asynchronously; the next change must wait for it


def _press(key: str, count: int, stop: Callable[[], bool]) -> int:
    """Press key count times; stop() is asked before every key (Esc must end it at once). Returns how many."""
    for sent in range(count):
        if stop():
            return sent
        keyboard.send(key)
        time.sleep(BACKSPACE_GAP_S)  # editors such as Notion drop keys that arrive too fast
    return count


def send_backspaces(count: int, stop: Callable[[], bool] = lambda: False) -> int:
    return _press("backspace", count, stop)


def send_select_back(count: int, stop: Callable[[], bool] = lambda: False) -> int:
    """Select the count characters before the cursor (Shift+Left), so a paste replaces them in one go."""
    return _press("shift+left", count, stop)


def send_key(key: str) -> None:
    keyboard.send(key)


def restore_clipboard_later(previous: str) -> None:
    threading.Timer(RESTORE_DELAY_S, _restore, args=(previous,)).start()


def foreground_window() -> int:
    return int(user32.GetForegroundWindow() or 0)


class CaretText(NamedTuple):
    text: str | None  # the characters before the cursor
    selected: bool  # something is selected: typing would replace it, Backspace would delete it


def _with_caret(action: Callable, what: str):
    """Run action(text_pattern, caret_range) on the focused field; None when the app does not expose its text."""
    comtypes.CoInitialize()
    try:
        core = comtypes.client.GetModule("UIAutomationCore.dll")
        automation = comtypes.client.CreateObject(UIA_CLSID, interface=core.IUIAutomation)
        pattern = automation.GetFocusedElement().GetCurrentPattern(UIA_TEXT_PATTERN_ID)
        if not pattern:
            return None
        text_pattern = pattern.QueryInterface(core.IUIAutomationTextPattern)
        selection = text_pattern.GetSelection()
        if not selection or not selection.Length:
            return None
        return action(text_pattern, selection.GetElement(0), selection.Length)
    except Exception:  # noqa: BLE001 - an unreadable field is treated as unsafe: nothing is deleted there
        log.debug("%s nicht möglich", what, exc_info=True)
        return None
    finally:
        comtypes.CoUninitialize()


def _back_from_caret(caret, count: int):
    probe = caret.Clone()
    probe.MoveEndpointByRange(ENDPOINT_START, caret, ENDPOINT_END)
    probe.MoveEndpointByUnit(ENDPOINT_START, TEXT_UNIT_CHARACTER, -count)
    return probe


def text_before_caret(count: int) -> CaretText | None:
    """The last characters before the text cursor of the focused field, or None when the app does not expose them.
    Reads a few characters more, because some apps count a line break as two."""
    def read(_pattern, caret, ranges):
        selected = caret.CompareEndpoints(ENDPOINT_START, caret, ENDPOINT_END) != 0
        return CaretText(_back_from_caret(caret, count + READ_BACK_EXTRA).GetText(-1), selected or ranges > 1)

    return _with_caret(read, "Text vor der Schreibmarke lesen")


SELECTION_TRIES = 5  # Chromium apps apply a selection asynchronously: read it again a few times while it is empty
SELECTION_WAIT_S = 0.03


def select_before_caret(count: int) -> str | None:
    """Select the count characters before the text cursor in one step (UI Automation) and return what is selected
    now ("" if the app shows no selection yet), so the caller can check it before replacing it. None when the app
    does not allow it."""
    def select(pattern, caret, _ranges):
        _back_from_caret(caret, count).Select()
        return _settled_selection(pattern)

    return _with_caret(select, "Markieren vor der Schreibmarke")


def _settled_selection(pattern) -> str:
    for _ in range(SELECTION_TRIES):
        selection = pattern.GetSelection()
        text = selection.GetElement(0).GetText(-1) if selection and selection.Length == 1 else ""
        if text:
            return text
        time.sleep(SELECTION_WAIT_S)
    return ""


def selected_text() -> str | None:
    """The text selected in the focused field, or None when the app does not expose it."""
    return _with_caret(lambda pattern, _caret, _ranges: _settled_selection(pattern), "Markierung lesen")


def _restore(previous: str) -> None:
    try:
        set_clipboard_text(previous)
    except OSError:
        log.warning("Zwischenablage konnte nicht wiederhergestellt werden")
