#------------------------------------------------------------------------
# 10x Editor - 1-to-1 Neovim Modal Editing Engine
#
# Compatible with Python 3.10+ and N10X.Editor API.
# Preserves full backward compatibility with VimUser.py.
#------------------------------------------------------------------------
from __future__ import annotations
import ctypes
import os
import re
import sys
import time
import N10X

try:
    import win32clipboard
    _HAS_WIN32CLIP = True
except ImportError:
    win32clipboard = None
    _HAS_WIN32CLIP = False


# ========================================================================
# PUBLIC COMPATIBILITY TYPES (Used by VimUser.py)
# ========================================================================
class Mode:
    INSERT           = 0
    COMMAND          = 1  # Normal mode (kept named COMMAND for VimUser compatibility)
    NORMAL           = 1
    COMMANDLINE      = 2
    VISUAL           = 3
    VISUAL_LINE      = 4
    VISUAL_BLOCK     = 5
    SUSPENDED        = 6
    OPERATOR_PENDING = 7
    REPLACE          = 8  # 'R' overtype mode


class UserHandledResult:
    """Return value for VimUser callbacks."""
    UNHANDLED   = 0
    HANDLED     = 1
    PASS_TO_10X = 2


class Key:
    """Key + modifiers representation compatible with VimUser.py."""
    def __init__(self, key, shift=False, control=False, alt=False):
        self.key = key
        self.shift = bool(shift)
        self.alt_gr = bool((key == "Alt" and control and alt) or (control and alt))
        self.control = bool(control) and not self.alt_gr
        self.alt = bool(alt) and not self.alt_gr

    def __eq__(self, rhs):
        if not (hasattr(rhs, "key") and hasattr(rhs, "shift") and hasattr(rhs, "control") and hasattr(rhs, "alt")):
            return False
        return (
            self.key == rhs.key
            and self.shift == rhs.shift
            and self.control == rhs.control
            and self.alt == rhs.alt
        )

    def __ne__(self, rhs):
        return not self.__eq__(rhs)

    def __repr__(self):
        return f"Key({self.key!r}, shift={self.shift}, control={self.control}, alt={self.alt})"

    def __str__(self):
        return f"Key: Key={self.key} Shift={self.shift} Control={self.control} Alt={self.alt} AltGr={self.alt_gr}"


class RegType:
    CHARWISE  = "v"
    LINEWISE  = "V"
    BLOCKWISE = "\x16"


# Import user overrides after Key and UserHandledResult are defined
import importlib as _vim_importlib
try:
    if "VimUser" in sys.modules:
        VimUser = _vim_importlib.reload(sys.modules["VimUser"])
    else:
        import VimUser
except Exception:
    VimUser = None


def _get_vim_user():
    if VimUser is None:
        return None
    return getattr(N10X, "_vim_user_runtime", None) or sys.modules.get("VimUser", VimUser)


# ========================================================================
# SETTINGS & NEOVIM OPTIONS
# ========================================================================
class VimOptions:
    def __init__(self):
        self.vim_enabled = False
        self.clipboard = "unnamedplus"  # "unnamedplus", "unnamed", or ""
        self.ignorecase = False         # Neovim default: noignorecase
        self.smartcase = True           # Effective when ignorecase is True
        self.hlsearch = True
        self.incsearch = True
        self.wrapscan = True
        self.startofline = False        # Neovim default: nostartofline
        self.textwidth = 80
        self.shiftwidth = 4
        self.tabstop = 4
        self.expandtab = True
        self.use_10x_command_panel = False
        self.use_10x_find_panel = False
        self.filtered_history = True
        self.display_scope_name = True
        self.exit_insert_seq = None

    @property
    def sync_system_clipboard(self) -> bool:
        return "unnamedplus" in self.clipboard or "unnamed" in self.clipboard


g_Opts = VimOptions()


def GetSetting(setting: str, default_value: str) -> str:
    val = N10X.Editor.GetSetting(setting)
    return default_value if val == "" or val is None else str(val)


def GetSettingBool(setting: str, default_value: str) -> bool:
    return GetSetting(setting, default_value).strip().lower() == "true"


# ========================================================================
# OS CLIPBOARD BRIDGE (Win32 + Mock Fallback)
# ========================================================================
_g_TestClipboardOverride = None  # Set to dict {"text": ""} in unit tests if desired


def _win32_get_clipboard() -> str | None:
    if _g_TestClipboardOverride is not None:
        return _g_TestClipboardOverride.get("text", "")
    # Prefer mock editor clipboard when running under MockEditor in tests
    if hasattr(N10X.Editor, "clipboard") and not _HAS_WIN32CLIP:
        return N10X.Editor.clipboard
    if _HAS_WIN32CLIP:
        for _ in range(30):
            try:
                win32clipboard.OpenClipboard()
                try:
                    if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                        data = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                        return str(data).replace("\r\n", "\n")
                    return ""
                finally:
                    try:
                        win32clipboard.CloseClipboard()
                    except Exception:
                        pass
            except Exception:
                time.sleep(0.005)
    # Pure ctypes Win32 fallback
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalLock.restype = ctypes.c_wchar_p
            kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            user32.GetClipboardData.restype = ctypes.c_void_p
            if user32.OpenClipboard(0):
                try:
                    if user32.IsClipboardFormatAvailable(13):  # CF_UNICODETEXT
                        handle = user32.GetClipboardData(13)
                        if handle:
                            ptr = kernel32.GlobalLock(handle)
                            if ptr is not None:
                                try:
                                    return str(ptr).replace("\r\n", "\n")
                                finally:
                                    kernel32.GlobalUnlock(handle)
                    return ""
                finally:
                    user32.CloseClipboard()
        except Exception:
            pass
    return None


def _win32_set_clipboard(text: str) -> bool:
    win_text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    if _g_TestClipboardOverride is not None:
        _g_TestClipboardOverride["text"] = text.replace("\r\n", "\n")
        return True
    if hasattr(N10X.Editor, "clipboard") and not _HAS_WIN32CLIP:
        N10X.Editor.clipboard = text.replace("\r\n", "\n")
        return True
    if _HAS_WIN32CLIP:
        for _ in range(30):
            try:
                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardText(win_text, win32clipboard.CF_UNICODETEXT)
                    return True
                finally:
                    try:
                        win32clipboard.CloseClipboard()
                    except Exception:
                        pass
            except Exception:
                time.sleep(0.005)
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            GMEM_MOVEABLE = 0x0002
            kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
            kernel32.GlobalAlloc.restype = ctypes.c_void_p
            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
            user32.SetClipboardData.restype = ctypes.c_void_p
            encoded = win_text.encode("utf-16-le") + b"\x00\x00"
            if user32.OpenClipboard(0):
                try:
                    user32.EmptyClipboard()
                    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
                    if hmem:
                        ptr = kernel32.GlobalLock(hmem)
                        if ptr:
                            ctypes.memmove(ptr, encoded, len(encoded))
                            kernel32.GlobalUnlock(hmem)
                            user32.SetClipboardData(13, hmem)
                            return True
                finally:
                    user32.CloseClipboard()
        except Exception:
            pass
    return False


# ========================================================================
# NEOVIM REGISTER BANK
# ========================================================================
class RegisterEntry:
    def __init__(self, text: str = "", regtype: str = RegType.CHARWISE, block_width: int = 0):
        self.text = text.replace("\r\n", "\n")
        self.regtype = regtype
        self.block_width = block_width

    def clone(self) -> "RegisterEntry":
        return RegisterEntry(self.text, self.regtype, self.block_width)


class RegisterBank:
    def __init__(self):
        self.unnamed = RegisterEntry()
        self.yank_zero = RegisterEntry()
        self.numbered = [RegisterEntry() for _ in range(9)]  # "1 .. "9
        self.small_delete = RegisterEntry()                   # "-
        self.named: dict[str, RegisterEntry] = {}             # "a .. "z
        self.last_inserted = ""                               # ".
        self.last_command = ""                                # ":
        self.last_search = ""                                 # "/
        self.expr_result = ""                                 # "=
        self._last_synced_clip_text: str | None = None
        self._last_synced_clip_entry: RegisterEntry | None = None

    def _sync_to_clipboard(self, entry: RegisterEntry):
        clip_str = entry.text
        if entry.regtype == RegType.LINEWISE and not clip_str.endswith("\n"):
            clip_str += "\n"
        if _win32_set_clipboard(clip_str):
            self._last_synced_clip_text = clip_str
            self._last_synced_clip_entry = entry.clone()

    def _read_from_clipboard(self) -> RegisterEntry:
        raw = _win32_get_clipboard()
        if raw is None:
            return self.unnamed.clone()
        if self._last_synced_clip_text is not None and raw == self._last_synced_clip_text and self._last_synced_clip_entry is not None:
            return self._last_synced_clip_entry.clone()
        if raw.endswith("\n"):
            return RegisterEntry(raw[:-1], RegType.LINEWISE)
        return RegisterEntry(raw, RegType.CHARWISE)

    def write(self, reg: str | None, text: str, regtype: str = RegType.CHARWISE, is_yank: bool = False, is_delete: bool = False, block_width: int = 0):
        norm = text.replace("\r\n", "\n")
        if regtype == RegType.LINEWISE and norm.endswith("\n"):
            norm = norm[:-1]
        entry = RegisterEntry(norm, regtype, block_width)

        if reg == "_":
            return

        if reg in ("+", "*"):
            self._sync_to_clipboard(entry)
            self.unnamed = entry.clone()
            return

        if reg and len(reg) == 1 and reg.isalpha():
            lower = reg.lower()
            if reg.isupper() and lower in self.named:
                prev = self.named[lower]
                if prev.regtype == RegType.LINEWISE or regtype == RegType.LINEWISE:
                    joined = (prev.text + "\n" + entry.text) if prev.text else entry.text
                    combined = RegisterEntry(joined, RegType.LINEWISE)
                elif prev.regtype == RegType.BLOCKWISE and regtype == RegType.BLOCKWISE:
                    joined = (prev.text + "\n" + entry.text) if prev.text else entry.text
                    combined = RegisterEntry(joined, RegType.BLOCKWISE, max(prev.block_width, block_width))
                else:
                    combined = RegisterEntry(prev.text + entry.text, RegType.CHARWISE)
                self.named[lower] = combined
                self.unnamed = combined.clone()
            else:
                self.named[lower] = entry.clone()
                self.unnamed = entry.clone()
            return

        if reg == "0":
            self.yank_zero = entry.clone()
            self.unnamed = entry.clone()
            return

        if reg and reg in "123456789":
            self.numbered[int(reg) - 1] = entry.clone()
            self.unnamed = entry.clone()
            return

        if reg == "-":
            self.small_delete = entry.clone()
            self.unnamed = entry.clone()
            return

        # Unspecified register (None or '"')
        self.unnamed = entry.clone()
        if is_yank:
            self.yank_zero = entry.clone()
        elif is_delete:
            if regtype == RegType.LINEWISE or "\n" in norm:
                self.numbered = [entry.clone()] + self.numbered[:8]
            else:
                self.small_delete = entry.clone()

        if g_Opts.sync_system_clipboard:
            self._sync_to_clipboard(entry)

    def read(self, reg: str | None = None, alternate_file: str = "") -> RegisterEntry:
        r = reg or '"'
        if r == "_":
            return RegisterEntry("", RegType.CHARWISE)
        if r in ("+", "*"):
            return self._read_from_clipboard()
        if r == '"':
            if g_Opts.sync_system_clipboard:
                return self._read_from_clipboard()
            return self.unnamed.clone()
        if r == "0":
            return self.yank_zero.clone()
        if r in "123456789":
            return self.numbered[int(r) - 1].clone()
        if r == "-":
            return self.small_delete.clone()
        if len(r) == 1 and r.isalpha():
            return self.named.get(r.lower(), RegisterEntry()).clone()
        if r == ".":
            return RegisterEntry(self.last_inserted, RegType.CHARWISE)
        if r == ":":
            return RegisterEntry(self.last_command, RegType.CHARWISE)
        if r == "/":
            return RegisterEntry(self.last_search, RegType.CHARWISE)
        if r == "%":
            return RegisterEntry(N10X.Editor.GetCurrentFilename() or "", RegType.CHARWISE)
        if r == "#":
            return RegisterEntry(alternate_file or "", RegType.CHARWISE)
        if r == "=":
            return RegisterEntry(self.expr_result, RegType.CHARWISE)
        return RegisterEntry()


g_Registers = RegisterBank()


# ========================================================================
# BUFFER & CURSOR UTILITIES
# ========================================================================
g_Curswant: int = 0
CURSWANT_EOL: int = 10**9

g_PrevEditorPos: tuple[int, int] = (0, 0)
g_UndoDepth: int = 0


def clamp(lo: int, hi: int, val: int) -> int:
    return max(lo, min(hi, val))


def pos_lt(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return (a[1], a[0]) < (b[1], b[0])


def pos_le(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return (a[1], a[0]) <= (b[1], b[0])


def sort_pos(a: tuple[int, int], b: tuple[int, int]) -> tuple[tuple[int, int], tuple[int, int]]:
    return (a, b) if pos_le(a, b) else (b, a)


def get_line_count() -> int:
    return max(1, N10X.Editor.GetLineCount())


def get_max_y() -> int:
    return max(0, get_line_count() - 1)


def get_line_raw(y: int | None = None) -> str:
    if y is None:
        _, y = N10X.Editor.GetCursorPos()
    if y < 0 or y >= get_line_count():
        return ""
    return N10X.Editor.GetLine(y) or ""


def get_line(y: int | None = None) -> str:
    return get_line_raw(y).rstrip("\r\n")


def get_eol(y: int = 0) -> str:
    raw = get_line_raw(y)
    clean = raw.rstrip("\r\n")
    eol = raw[len(clean):]
    if eol:
        return eol
    if get_line_count() > 1:
        raw0 = get_line_raw(0)
        c0 = raw0.rstrip("\r\n")
        if len(raw0) > len(c0):
            return raw0[len(c0):]
    return "\r\n"


def get_line_len(y: int | None = None) -> int:
    return len(get_line(y))


def first_non_blank(y: int) -> int:
    ln = get_line(y)
    for idx, ch in enumerate(ln):
        if ch not in (" ", "\t"):
            return idx
    return max(0, len(ln) - 1) if len(ln) > 0 else 0


def first_non_blank_insert(y: int) -> int:
    ln = get_line(y)
    for idx, ch in enumerate(ln):
        if ch not in (" ", "\t"):
            return idx
    return len(ln)


def push_undo():
    global g_UndoDepth
    N10X.Editor.PushUndoGroup()
    g_UndoDepth += 1


def pop_undo():
    global g_UndoDepth
    if g_UndoDepth > 0:
        N10X.Editor.PopUndoGroup()
        g_UndoDepth -= 1


def close_all_undo_groups():
    global g_UndoDepth
    while g_UndoDepth > 0:
        N10X.Editor.PopUndoGroup()
        g_UndoDepth -= 1


def get_cursor() -> tuple[int, int]:
    return N10X.Editor.GetCursorPos()


def set_cursor(
    x: int | None = None,
    y: int | None = None,
    allow_past_eol: bool = False,
    update_curswant: bool = True,
    curswant_eol: bool = False,
    scroll_into_view: bool = True,
):
    global g_Curswant, g_PrevEditorPos
    cx, cy = N10X.Editor.GetCursorPos()

    if y is None:
        y = cy
    y = clamp(0, get_max_y(), y)
    ln_len = get_line_len(y)

    if x is None:
        target_x = g_Curswant
    else:
        target_x = x
        if update_curswant:
            g_Curswant = CURSWANT_EOL if curswant_eol else max(0, x)

    if allow_past_eol:
        max_x = ln_len
    else:
        max_x = max(0, ln_len - 1)

    clamped_x = clamp(0, max_x, target_x)
    N10X.Editor.SetCursorPos((clamped_x, y))
    if scroll_into_view:
        N10X.Editor.ScrollCursorIntoView()
    g_PrevEditorPos = N10X.Editor.GetCursorPos()

    if N10X.Editor.GetSetting("HideMouseCursorWhileTyping") == "true":
        N10X.Editor.HideMouseCursor()


def extract_charwise_text(start: tuple[int, int], end_excl: tuple[int, int]) -> str:
    """Extract text from start (inclusive) to end_excl (exclusive) normalized with LF."""
    s, e = sort_pos(start, end_excl)
    if s == e:
        return ""
    sy, ey = s[1], e[1]
    if sy == ey:
        return get_line(sy)[s[0]:e[0]]
    parts = [get_line(sy)[s[0]:]]
    for y in range(sy + 1, ey):
        parts.append(get_line(y))
    if ey < get_line_count():
        parts.append(get_line(ey)[:e[0]])
    return "\n".join(parts)


def extract_linewise_text(y1: int, y2: int) -> str:
    lo, hi = clamp(0, get_max_y(), min(y1, y2)), clamp(0, get_max_y(), max(y1, y2))
    return "\n".join(get_line(y) for y in range(lo, hi + 1))


def extract_block_text(p1: tuple[int, int], p2: tuple[int, int], dollar_mode: bool = False) -> tuple[str, int]:
    y1, y2 = min(p1[1], p2[1]), max(p1[1], p2[1])
    x1, x2 = min(p1[0], p2[0]), max(p1[0], p2[0])
    rows = []
    max_w = 0
    for y in range(y1, y2 + 1):
        ln = get_line(y)
        seg = ln[x1:] if dollar_mode else ln[x1 : x2 + 1]
        max_w = max(max_w, len(seg))
        rows.append(seg)
    return "\n".join(rows), max(max_w, x2 - x1 + 1)


def delete_charwise_range(start: tuple[int, int], end_excl: tuple[int, int]) -> tuple[int, int]:
    """Delete [start, end_excl) without touching OS clipboard. Returns new cursor pos."""
    s, e = sort_pos(start, end_excl)
    if s == e:
        return s
    N10X.Editor.SetSelection(s, e)
    N10X.Editor.ExecuteCommand("Delete")
    N10X.Editor.ClearSelection()
    return s


def delete_linewise_range(y1: int, y2: int) -> tuple[int, int]:
    """Delete lines [y1..y2] cleanly without leaving extra blank lines at EOF."""
    lo = clamp(0, get_max_y(), min(y1, y2))
    hi = clamp(0, get_max_y(), max(y1, y2))
    max_line = get_max_y()

    if lo == 0 and hi >= max_line:
        N10X.Editor.SetSelection((0, 0), (get_line_len(max_line), max_line))
        N10X.Editor.ExecuteCommand("Delete")
        N10X.Editor.SetLine(0, "")
        N10X.Editor.ClearSelection()
        return (0, 0)
    elif hi < max_line:
        N10X.Editor.SetSelection((0, lo), (0, hi + 1))
        N10X.Editor.ExecuteCommand("Delete")
        N10X.Editor.ClearSelection()
        ny = min(lo, get_max_y())
        return (first_non_blank(ny), ny)
    else:
        # Deleting up to EOF when lo > 0: include preceding line's newline
        prev_len = get_line_len(lo - 1)
        N10X.Editor.SetSelection((prev_len, lo - 1), (get_line_len(hi), hi))
        N10X.Editor.ExecuteCommand("Delete")
        N10X.Editor.ClearSelection()
        ny = min(lo - 1, get_max_y())
        return (first_non_blank(ny), ny)


# ========================================================================
# MARKS, JUMPLIST, CHANGELIST & ALTERNATE FILE
# ========================================================================
class MarkJumpManager:
    MAX_JUMPS = 100
    MAX_CHANGES = 100

    def __init__(self):
        self.local_marks: dict[str, dict[str, tuple[int, int]]] = {}
        self.global_marks: dict[str, tuple[str, int, int]] = {}
        self.jumplist: list[tuple[str, int, int]] = []
        self.jump_idx: int = 0
        self.last_jump_pos: tuple[int, int] | None = None
        self.changelists: dict[str, list[tuple[int, int]]] = {}
        self.change_idx: dict[str, int] = {}
        self.last_insert_pos: dict[str, tuple[int, int]] = {}
        self.last_change_start: dict[str, tuple[int, int]] = {}
        self.last_change_end: dict[str, tuple[int, int]] = {}
        self.visual_start: dict[str, tuple[int, int]] = {}
        self.visual_end: dict[str, tuple[int, int]] = {}
        self.last_visual_mode: int = Mode.VISUAL
        self.current_file_tracked: str = ""
        self.alternate_file: str = ""

    def _cur_file(self) -> str:
        return N10X.Editor.GetCurrentFilename() or "__unnamed__"

    def on_file_switched(self):
        cur = N10X.Editor.GetCurrentFilename() or ""
        if cur and cur != self.current_file_tracked:
            if self.current_file_tracked:
                self.alternate_file = self.current_file_tracked
            self.current_file_tracked = cur

    def set_mark(self, ch: str, pos: tuple[int, int] | None = None):
        if pos is None:
            pos = get_cursor()
        f = self._cur_file()
        if "a" <= ch <= "z":
            self.local_marks.setdefault(f, {})[ch] = pos
        elif "A" <= ch <= "Z":
            self.global_marks[ch] = (f, pos[0], pos[1])

    def get_mark(self, ch: str) -> tuple[str, int, int] | None:
        f = self._cur_file()
        if "a" <= ch <= "z":
            p = self.local_marks.get(f, {}).get(ch)
            return (f, p[0], p[1]) if p else None
        if "A" <= ch <= "Z":
            return self.global_marks.get(ch)
        if ch in ("'", "`"):
            if self.last_jump_pos:
                return (f, self.last_jump_pos[0], self.last_jump_pos[1])
            return None
        if ch == ".":
            cl = self.changelists.get(f, [])
            if cl:
                p = cl[-1]
                return (f, p[0], p[1])
            return None
        if ch == "^":
            p = self.last_insert_pos.get(f)
            return (f, p[0], p[1]) if p else None
        if ch == "[":
            p = self.last_change_start.get(f)
            return (f, p[0], p[1]) if p else None
        if ch == "]":
            p = self.last_change_end.get(f)
            return (f, p[0], p[1]) if p else None
        if ch == "<":
            p = self.visual_start.get(f)
            return (f, p[0], p[1]) if p else None
        if ch == ">":
            p = self.visual_end.get(f)
            return (f, p[0], p[1]) if p else None
        return None

    def record_jump(self, pos: tuple[int, int] | None = None):
        if pos is None:
            pos = get_cursor()
        f = self._cur_file()
        self.last_jump_pos = pos
        entry = (f, pos[0], pos[1])
        # Truncate forward jumps when branching
        if self.jump_idx < len(self.jumplist):
            self.jumplist = self.jumplist[: self.jump_idx]
        # Avoid adjacent duplicate on same line in same file
        if self.jumplist and self.jumplist[-1][0] == f and self.jumplist[-1][2] == pos[1]:
            self.jumplist[-1] = entry
        else:
            self.jumplist.append(entry)
            if len(self.jumplist) > self.MAX_JUMPS:
                self.jumplist.pop(0)
        self.jump_idx = len(self.jumplist)

    def jump_back(self, count: int = 1) -> bool:
        if not self.jumplist:
            return False
        f = self._cur_file()
        cx, cy = get_cursor()
        if self.jump_idx == len(self.jumplist):
            # Save current spot at top so Ctrl-I can come back
            if not (self.jumplist[-1][0] == f and self.jumplist[-1][2] == cy and self.jumplist[-1][1] == cx):
                self.jumplist.append((f, cx, cy))
                self.jump_idx = len(self.jumplist) - 1
        target_idx = clamp(0, len(self.jumplist) - 1, self.jump_idx - count)
        if target_idx == self.jump_idx and (self.jumplist[target_idx][1], self.jumplist[target_idx][2]) == (cx, cy):
            if target_idx > 0:
                target_idx -= 1
            else:
                return False
        self.jump_idx = target_idx
        tf, tx, ty = self.jumplist[self.jump_idx]
        if tf and tf != "__unnamed__" and tf != f:
            N10X.Editor.OpenFile(tf)
            self.on_file_switched()
        set_cursor(tx, ty)
        return True

    def jump_forward(self, count: int = 1) -> bool:
        if not self.jumplist or self.jump_idx >= len(self.jumplist) - 1:
            return False
        self.jump_idx = clamp(0, len(self.jumplist) - 1, self.jump_idx + count)
        tf, tx, ty = self.jumplist[self.jump_idx]
        f = self._cur_file()
        if tf and tf != "__unnamed__" and tf != f:
            N10X.Editor.OpenFile(tf)
            self.on_file_switched()
        set_cursor(tx, ty)
        return True

    def record_change(self, start: tuple[int, int], end: tuple[int, int] | None = None):
        f = self._cur_file()
        self.last_change_start[f] = start
        self.last_change_end[f] = end if end is not None else start
        cl = self.changelists.setdefault(f, [])
        if cl and cl[-1][1] == start[1]:
            cl[-1] = start
        else:
            cl.append(start)
            if len(cl) > self.MAX_CHANGES:
                cl.pop(0)
        self.change_idx[f] = len(cl)

    def change_nav(self, delta: int) -> bool:
        f = self._cur_file()
        cl = self.changelists.get(f, [])
        if not cl:
            return False
        cur = self.change_idx.get(f, len(cl))
        nxt = clamp(0, len(cl) - 1, cur + delta)
        self.change_idx[f] = nxt
        px, py = cl[nxt]
        set_cursor(px, py)
        return True


g_Marks = MarkJumpManager()


# ========================================================================
# CHARACTER CLASSES & MOTION ENGINE
# ========================================================================
CLS_SPACE = 0
CLS_WORD  = 1
CLS_PUNCT = 2


def char_class(ch: str) -> int:
    if ch in (" ", "\t", "\r", "\n"):
        return CLS_SPACE
    if ch == "_" or ch.isalnum():
        return CLS_WORD
    return CLS_PUNCT


class MotionResult:
    def __init__(
        self,
        pos: tuple[int, int],
        inclusive: bool = False,
        linewise: bool = False,
        curswant_eol: bool = False,
        preserve_curswant: bool = False,
        is_jump: bool = False,
        valid: bool = True,
        op_override_end: tuple[int, int] | None = None,
    ):
        self.pos = pos
        self.inclusive = inclusive
        self.linewise = linewise
        self.curswant_eol = curswant_eol
        self.preserve_curswant = preserve_curswant
        self.is_jump = is_jump
        self.valid = valid
        # Optional operator-specific end override (e.g. 'dw' stopping at EOL instead of joining next line)
        self.op_override_end = op_override_end


def motion_w(start: tuple[int, int], count: int, big_word: bool = False, for_operator: str | None = None) -> MotionResult:
    x, y = start
    max_line = get_max_y()

    # In Vim/Neovim, 'cw'/'cW' on a non-blank acts like 'ce'/'cE'
    if for_operator == "c":
        ln = get_line(y)
        if x < len(ln) and char_class(ln[x]) != CLS_SPACE:
            return motion_e(start, count, big_word=big_word)

    started_y = y
    started_empty = get_line_len(y) == 0
    wrapped_line = False

    for step in range(count):
        ln = get_line(y)
        n = len(ln)
        if n == 0:
            if y >= max_line:
                break
            y += 1
            x = 0
            wrapped_line = True
            ln2 = get_line(y)
            if len(ln2) == 0:
                continue
            while x < len(ln2) and char_class(ln2[x]) == CLS_SPACE:
                x += 1
            if x < len(ln2):
                continue
        else:
            x = min(x, n - 1)
            c0 = char_class(ln[x])
            if c0 != CLS_SPACE:
                if big_word:
                    while x < n and char_class(ln[x]) != CLS_SPACE:
                        x += 1
                else:
                    while x < n and char_class(ln[x]) == c0:
                        x += 1
            while x < n and char_class(ln[x]) == CLS_SPACE:
                x += 1
            if x < n:
                continue

        # Reached EOL; advance to next line
        while y < max_line:
            y += 1
            x = 0
            wrapped_line = True
            ln_next = get_line(y)
            if len(ln_next) == 0:
                # Empty line is a stop for w/W (unless operator d/y on final step? No, empty line stops w)
                break
            while x < len(ln_next) and char_class(ln_next[x]) == CLS_SPACE:
                x += 1
            if x < len(ln_next):
                break
        else:
            # At EOF
            ln_last = get_line(max_line)
            x = max(0, len(ln_last) - 1)
            if for_operator is not None:
                return MotionResult((len(ln_last), max_line), inclusive=False)
            return MotionResult((x, max_line), inclusive=False)

    # Operator 'dw'/'yw' rule: if we started on a non-empty line and wrapped onto a later line,
    # stop at the end of the line prior to the wrap so 'dw' at end-of-line doesn't join lines!
    op_end = None
    if for_operator in ("d", "y") and wrapped_line and not started_empty and y > started_y:
        if x == first_non_blank_insert(y):
            # If we only crossed onto the next line's first word, cap at end of previous line
            prev_y = y - 1
            if prev_y == started_y or get_line_len(prev_y) > 0:
                op_end = (get_line_len(prev_y), prev_y)

    return MotionResult((x, y), inclusive=False, op_override_end=op_end)


def motion_b(start: tuple[int, int], count: int, big_word: bool = False) -> MotionResult:
    x, y = start
    for _ in range(count):
        if x == 0:
            if y == 0:
                break
            y -= 1
            ln = get_line(y)
            if len(ln) == 0:
                x = 0
                continue
            x = len(ln) - 1
        else:
            x -= 1

        # Skip whitespace backwards, stopping on empty lines
        while True:
            ln = get_line(y)
            if len(ln) == 0:
                x = 0
                break
            x = min(x, len(ln) - 1)
            if char_class(ln[x]) != CLS_SPACE:
                break
            if x > 0:
                x -= 1
            elif y > 0:
                y -= 1
                ln_prev = get_line(y)
                if len(ln_prev) == 0:
                    x = 0
                    break
                x = len(ln_prev) - 1
            else:
                x = 0
                break

        ln = get_line(y)
        if len(ln) > 0 and char_class(ln[x]) != CLS_SPACE:
            if big_word:
                while x > 0 and char_class(ln[x - 1]) != CLS_SPACE:
                    x -= 1
            else:
                target_cls = char_class(ln[x])
                while x > 0 and char_class(ln[x - 1]) == target_cls:
                    x -= 1

    return MotionResult((x, y), inclusive=False)


def motion_e(start: tuple[int, int], count: int, big_word: bool = False) -> MotionResult:
    x, y = start
    max_line = get_max_y()
    for _ in range(count):
        ln = get_line(y)
        if x + 1 < len(ln):
            x += 1
        else:
            if y >= max_line:
                x = max(0, len(ln) - 1)
                break
            y += 1
            x = 0

        # Skip all whitespace and empty lines forward
        while True:
            ln = get_line(y)
            while x < len(ln) and char_class(ln[x]) == CLS_SPACE:
                x += 1
            if x < len(ln):
                break
            if y >= max_line:
                x = max(0, len(ln) - 1)
                break
            y += 1
            x = 0

        ln = get_line(y)
        if x < len(ln) and char_class(ln[x]) != CLS_SPACE:
            if big_word:
                while x + 1 < len(ln) and char_class(ln[x + 1]) != CLS_SPACE:
                    x += 1
            else:
                c_cls = char_class(ln[x])
                while x + 1 < len(ln) and char_class(ln[x + 1]) == c_cls:
                    x += 1

    return MotionResult((x, y), inclusive=True)


def motion_ge(start: tuple[int, int], count: int, big_word: bool = False) -> MotionResult:
    x, y = start
    for _ in range(count):
        ln = get_line(y)
        if len(ln) > 0 and x < len(ln) and char_class(ln[x]) != CLS_SPACE:
            # Step back to start of current word first, then one more char
            if big_word:
                while x > 0 and char_class(ln[x - 1]) != CLS_SPACE:
                    x -= 1
            else:
                c_cls = char_class(ln[x])
                while x > 0 and char_class(ln[x - 1]) == c_cls:
                    x -= 1
        if x > 0:
            x -= 1
        elif y > 0:
            y -= 1
            x = max(0, get_line_len(y) - 1)
        else:
            x = 0
            break

        # Skip whitespace and empty lines backward
        while True:
            ln = get_line(y)
            if len(ln) > 0:
                x = min(x, len(ln) - 1)
                while x >= 0 and char_class(ln[x]) == CLS_SPACE:
                    x -= 1
                if x >= 0:
                    break
            if y == 0:
                x = 0
                break
            y -= 1
            x = max(0, get_line_len(y) - 1)

    return MotionResult((max(0, x), y), inclusive=True)


# Line-local char find state (f, F, t, T, ;, ,)
g_LastCharFind: tuple[str, str] | None = None  # (kind in 'fFtT', target_char)


def motion_char_find(start: tuple[int, int], kind: str, ch: str, count: int, record: bool = True) -> MotionResult:
    global g_LastCharFind
    if record:
        g_LastCharFind = (kind, ch)
    x, y = start
    ln = get_line(y)
    if not ln:
        return MotionResult(start, valid=False)

    cur = x
    if kind in ("f", "t"):
        search_from = cur + 1
        # In Neovim, repeating 't{c}' with ';' when already right before '{c}' skips over '{c}'
        if not record and kind == "t" and cur + 1 < len(ln) and ln[cur + 1] == ch:
            search_from = cur + 2
        found = -1
        for _ in range(count):
            idx = ln.find(ch, search_from)
            if idx == -1:
                return MotionResult(start, valid=False)
            found = idx
            search_from = idx + 1
        dest = found if kind == "f" else max(0, found - 1)
        return MotionResult((dest, y), inclusive=True)
    else:
        search_until = cur
        if not record and kind == "T" and cur - 1 >= 0 and ln[cur - 1] == ch:
            search_until = cur - 1
        found = -1
        for _ in range(count):
            idx = ln.rfind(ch, 0, max(0, search_until))
            if idx == -1:
                return MotionResult(start, valid=False)
            found = idx
            search_until = idx
        dest = found if kind == "F" else min(len(ln) - 1, found + 1)
        return MotionResult((dest, y), inclusive=False)


def motion_paragraph(start: tuple[int, int], direction: int, count: int) -> MotionResult:
    _, y = start
    max_line = get_max_y()
    for _ in range(count):
        if direction < 0:
            while y > 0 and get_line(y).strip() == "":
                y -= 1
            while y > 0 and get_line(y).strip() != "":
                y -= 1
        else:
            while y < max_line and get_line(y).strip() == "":
                y += 1
            while y < max_line and get_line(y).strip() != "":
                y += 1
    dest_x = max(0, get_line_len(y) - 1) if (direction > 0 and y == max_line and get_line(y).strip() != "") else 0
    return MotionResult((dest_x, y), inclusive=False, is_jump=True)


def motion_sentence(start: tuple[int, int], direction: int, count: int) -> MotionResult:
    # Sentence boundaries: after '.', '!', '?' followed by whitespace/EOL, or blank lines
    full_lines = [get_line(i) for i in range(get_line_count())]
    # Build flat list of sentence start coordinates
    starts: list[tuple[int, int]] = [(0, 0)]
    in_blank = True
    for ly, ln in enumerate(full_lines):
        if ln.strip() == "":
            if not in_blank:
                starts.append((0, ly))
            in_blank = True
            continue
        if in_blank:
            fnb = first_non_blank(ly)
            if (fnb, ly) != starts[-1]:
                starts.append((fnb, ly))
            in_blank = False
        i = 0
        while i < len(ln):
            if ln[i] in ".!?":
                j = i + 1
                while j < len(ln) and ln[j] in ")]'\"":
                    j += 1
                if j == len(ln):
                    # Next non-blank line is a sentence start
                    if ly + 1 < len(full_lines) and full_lines[ly + 1].strip() != "":
                        starts.append((first_non_blank(ly + 1), ly + 1))
                elif ln[j] in (" ", "\t"):
                    while j < len(ln) and ln[j] in (" ", "\t"):
                        j += 1
                    if j < len(ln):
                        starts.append((j, ly))
                i = j
            else:
                i += 1
    starts = sorted(set(starts), key=lambda p: (p[1], p[0]))
    if len(full_lines[-1]) > 0:
        starts.append((max(0, len(full_lines[-1]) - 1), len(full_lines) - 1))

    cur = start
    for _ in range(count):
        if direction > 0:
            nxt = next((p for p in starts if pos_lt(cur, p)), starts[-1])
            cur = nxt
        else:
            prevs = [p for p in starts if pos_lt(p, cur)]
            cur = prevs[-1] if prevs else (0, 0)
    return MotionResult(cur, inclusive=False, is_jump=True)


def find_matching_bracket_pos(start: tuple[int, int]) -> tuple[int, int] | None:
    x, y = start
    ln = get_line(y)
    pairs = {"(": ")", "[": "]", "{": "}", ")": "(", "]": "[", "}": "{"}
    tx = x
    while tx < len(ln) and ln[tx] not in pairs:
        tx += 1
    if tx >= len(ln):
        return None
    ch = ln[tx]
    mate = pairs[ch]
    max_line = get_max_y()
    if ch in "([{":
        depth = 0
        cy, cx = y, tx
        while cy <= max_line:
            cln = get_line(cy)
            while cx < len(cln):
                c = cln[cx]
                if c == ch:
                    depth += 1
                elif c == mate:
                    depth -= 1
                    if depth == 0:
                        return (cx, cy)
                cx += 1
            cy += 1
            cx = 0
    else:
        depth = 0
        cy, cx = y, tx
        while cy >= 0:
            cln = get_line(cy)
            while cx >= 0:
                if cx < len(cln):
                    c = cln[cx]
                    if c == ch:
                        depth += 1
                    elif c == mate:
                        depth -= 1
                        if depth == 0:
                            return (cx, cy)
                cx -= 1
            cy -= 1
            if cy >= 0:
                cx = get_line_len(cy) - 1
    return None


def find_unmatched_enclosing(start: tuple[int, int], open_ch: str, close_ch: str, forward: bool, count: int) -> tuple[int, int] | None:
    x, y = start
    max_line = get_max_y()
    cur_x, cur_y = x, y
    found = None
    for _ in range(count):
        depth = 1
        if not forward:
            if cur_x > 0:
                cur_x -= 1
            elif cur_y > 0:
                cur_y -= 1
                cur_x = max(0, get_line_len(cur_y) - 1)
            else:
                break
            step_hit = None
            while cur_y >= 0:
                ln = get_line(cur_y)
                while cur_x >= 0:
                    if cur_x < len(ln):
                        c = ln[cur_x]
                        if c == close_ch:
                            depth += 1
                        elif c == open_ch:
                            depth -= 1
                            if depth == 0:
                                step_hit = (cur_x, cur_y)
                                break
                    cur_x -= 1
                if step_hit:
                    break
                cur_y -= 1
                if cur_y >= 0:
                    cur_x = max(0, get_line_len(cur_y) - 1)
            if not step_hit:
                break
            found = step_hit
        else:
            ln0 = get_line(cur_y)
            if cur_x + 1 < len(ln0):
                cur_x += 1
            elif cur_y < max_line:
                cur_y += 1
                cur_x = 0
            else:
                break
            step_hit = None
            while cur_y <= max_line:
                ln = get_line(cur_y)
                while cur_x < len(ln):
                    c = ln[cur_x]
                    if c == open_ch:
                        depth += 1
                    elif c == close_ch:
                        depth -= 1
                        if depth == 0:
                            step_hit = (cur_x, cur_y)
                            break
                    cur_x += 1
                if step_hit:
                    break
                cur_y += 1
                cur_x = 0
            if not step_hit:
                break
            found = step_hit
    return found


# ========================================================================
# SEARCH ENGINE (/, ?, n, N, *, #, g*, g#, gn, gN)
# ========================================================================
class SearchEngine:
    def __init__(self):
        self.pattern: str = ""
        self.forward: bool = True  # True for '/', False for '?'
        self.highlight_active: bool = False
        self.last_sub_pat: str = ""
        self.last_sub_repl: str = ""
        self.last_sub_flags: str = ""

    def compile_vim_regex(self, pat: str, force_ic: bool | None = None) -> re.Pattern | None:
        if not pat:
            return None
        has_force_ic = False
        has_force_noic = False
        p = pat
        if r"\c" in p:
            has_force_ic = True
            p = p.replace(r"\c", "")
        if r"\C" in p:
            has_force_noic = True
            p = p.replace(r"\C", "")
        if p.startswith(r"\v"):
            p = p[2:]
        p = p.replace(r"\<", r"\b").replace(r"\>", r"\b")

        if force_ic is not None:
            ic = force_ic
        elif has_force_noic:
            ic = False
        elif has_force_ic:
            ic = True
        elif g_Opts.ignorecase:
            if g_Opts.smartcase and any(c.isupper() for c in p):
                ic = False
            else:
                ic = True
        else:
            ic = False

        flags = re.IGNORECASE if ic else 0
        try:
            return re.compile(p, flags)
        except re.error:
            try:
                return re.compile(re.escape(p), flags)
            except re.error:
                return None

    def find_all_matches(self, pat: str | None = None) -> list[tuple[int, int, int]]:
        """Return list of (start_x, y, end_x_excl) across current buffer."""
        query = self.pattern if pat is None else pat
        rx = self.compile_vim_regex(query)
        if rx is None:
            return []
        matches: list[tuple[int, int, int]] = []
        for y in range(get_line_count()):
            ln = get_line(y)
            for m in rx.finditer(ln):
                end_x = max(m.start() + 1, m.end()) if m.start() < len(ln) else m.end()
                matches.append((m.start(), y, end_x))
        return matches

    def sync_10x_highlight(self, pat: str, forward: bool, start_pos: tuple[int, int] = (-1, -1)):
        if not g_Opts.hlsearch:
            return
        ic = g_Opts.ignorecase and not (g_Opts.smartcase and any(c.isupper() for c in pat))
        if r"\c" in pat:
            ic = True
        if r"\C" in pat:
            ic = False
        clean = pat.replace(r"\c", "").replace(r"\C", "").replace(r"\<", r"\b").replace(r"\>", r"\b")
        try:
            N10X.Editor.SetFindText(clean, not ic, False, True, not forward, start_pos)
        except Exception:
            pass

    def clear_highlight(self):
        self.highlight_active = False
        try:
            N10X.Editor.SetFindText("", False, False, False, False, (-1, -1))
        except Exception:
            pass
        N10X.Editor.ClearSelection()

    def search_next(
        self,
        origin: tuple[int, int],
        forward: bool,
        count: int = 1,
        allow_at_origin: bool = False,
    ) -> tuple[int, int, int] | None:
        """Find match (sx, y, ex_excl) in direction `forward` repeated `count` times."""
        matches = self.find_all_matches()
        if not matches:
            return None
        cur_x, cur_y = origin
        hit = None
        for i in range(count):
            allow_eq = allow_at_origin and i == 0
            if forward:
                cand = None
                for m in matches:
                    if (m[1], m[0]) > (cur_y, cur_x) or (allow_eq and (m[1], m[0]) == (cur_y, cur_x)):
                        cand = m
                        break
                if cand is None:
                    if not g_Opts.wrapscan:
                        return None
                    cand = matches[0]
            else:
                cand = None
                for m in reversed(matches):
                    if (m[1], m[0]) < (cur_y, cur_x) or (allow_eq and (m[1], m[0]) == (cur_y, cur_x)):
                        cand = m
                        break
                if cand is None:
                    if not g_Opts.wrapscan:
                        return None
                    cand = matches[-1]
            hit = cand
            cur_x, cur_y = cand[0], cand[1]
        return hit

    def set_word_search(self, exact_word: bool, forward: bool) -> str | None:
        cx, cy = get_cursor()
        ln = get_line(cy)
        if not ln:
            return None
        # Find word at or after cursor on current line (exact Neovim */# rule)
        chosen = None
        for m in re.finditer(r"[A-Za-z0-9_]+", ln):
            if m.start() <= cx < m.end() or m.start() > cx:
                chosen = m.group(0)
                break
        if chosen is None:
            # Fallback to non-whitespace token under cursor
            if cx < len(ln) and ln[cx] not in (" ", "\t"):
                s = cx
                e = cx
                while s > 0 and ln[s - 1] not in (" ", "\t"):
                    s -= 1
                while e + 1 < len(ln) and ln[e + 1] not in (" ", "\t"):
                    e += 1
                chosen = ln[s : e + 1]
                exact_word = False
        if not chosen:
            return None
        pat = (r"\<" + re.escape(chosen) + r"\>") if exact_word else re.escape(chosen)
        self.pattern = pat
        self.forward = forward
        self.highlight_active = True
        g_Registers.last_search = pat
        return pat


g_Search = SearchEngine()


# ========================================================================
# TEXT OBJECTS ENGINE (iw/aw, iW/aW, ip/ap, is/as, quotes, brackets, tags)
# ========================================================================
class Span:
    """Normalized selection/operator span."""
    def __init__(
        self,
        start: tuple[int, int],
        end_excl: tuple[int, int],
        regtype: str = RegType.CHARWISE,
        empty_insert_pos: tuple[int, int] | None = None,
        open_line_inside: bool = False,
    ):
        self.start = start
        self.end_excl = end_excl
        self.regtype = regtype
        self.empty_insert_pos = empty_insert_pos
        self.open_line_inside = open_line_inside


def textobj_word(pos: tuple[int, int], around: bool, big: bool, count: int = 1) -> Span | None:
    x, y = pos
    ln = get_line(y)
    if len(ln) == 0:
        return Span((0, y), (0, y), RegType.CHARWISE, empty_insert_pos=(0, y))
    x = min(x, len(ln) - 1)

    def cls_at(c: str) -> int:
        if c in (" ", "\t"):
            return CLS_SPACE
        return CLS_WORD if big else char_class(c)

    c0 = cls_at(ln[x])
    sx = x
    while sx > 0 and cls_at(ln[sx - 1]) == c0:
        sx -= 1
    ex = x + 1
    while ex < len(ln) and cls_at(ln[ex]) == c0:
        ex += 1

    # Handle additional count units
    for _ in range(count - 1):
        while ex < len(ln) and cls_at(ln[ex]) == CLS_SPACE:
            ex += 1
        if ex < len(ln):
            nc = cls_at(ln[ex])
            while ex < len(ln) and cls_at(ln[ex]) == nc:
                ex += 1

    if around:
        if c0 == CLS_SPACE:
            # On whitespace, 'aw' includes following word (or preceding if at EOL)
            if ex < len(ln):
                nc = cls_at(ln[ex])
                while ex < len(ln) and cls_at(ln[ex]) == nc:
                    ex += 1
            elif sx > 0:
                pc = cls_at(ln[sx - 1])
                while sx > 0 and cls_at(ln[sx - 1]) == pc:
                    sx -= 1
        else:
            # On word/punct: include trailing spaces; if none, include leading spaces (not indent if at BOL? Vim includes leading spaces if no trailing!)
            trail = ex
            while trail < len(ln) and cls_at(ln[trail]) == CLS_SPACE:
                trail += 1
            if trail > ex:
                ex = trail
            else:
                lead = sx
                while lead > 0 and cls_at(ln[lead - 1]) == CLS_SPACE:
                    lead -= 1
                sx = lead

    return Span((sx, y), (ex, y), RegType.CHARWISE)


def textobj_paragraph(pos: tuple[int, int], around: bool, count: int = 1) -> Span | None:
    _, y = pos
    max_line = get_max_y()
    cur_blank = get_line(y).strip() == ""

    sy = y
    while sy > 0 and (get_line(sy - 1).strip() == "") == cur_blank:
        sy -= 1
    ey = y
    while ey < max_line and (get_line(ey + 1).strip() == "") == cur_blank:
        ey += 1

    for _ in range(count - 1):
        if ey < max_line:
            ey += 1
            nb = get_line(ey).strip() == ""
            while ey < max_line and (get_line(ey + 1).strip() == "") == nb:
                ey += 1

    if around:
        if not cur_blank:
            # Include trailing blank lines; if none, leading blank lines
            if ey < max_line and get_line(ey + 1).strip() == "":
                while ey < max_line and get_line(ey + 1).strip() == "":
                    ey += 1
            elif sy > 0 and get_line(sy - 1).strip() == "":
                while sy > 0 and get_line(sy - 1).strip() == "":
                    sy -= 1
        else:
            # Started on blank lines: include following non-blank paragraph (or preceding)
            if ey < max_line:
                while ey < max_line and get_line(ey + 1).strip() != "":
                    ey += 1
            elif sy > 0:
                while sy > 0 and get_line(sy - 1).strip() != "":
                    sy -= 1

    return Span((0, sy), (get_line_len(ey), ey), RegType.LINEWISE)


def textobj_sentence(pos: tuple[int, int], around: bool) -> Span | None:
    _, y = pos
    ln = get_line(y)
    if ln.strip() == "":
        return textobj_paragraph(pos, around=False)
    # Find sentence start <= pos and sentence end >= pos
    s_res = motion_sentence((pos[0] + 1, pos[1]), -1, 1)
    sx, sy = s_res.pos
    # Scan forward from (sx, sy) to sentence terminator '.', '!', '?' or blank line
    max_line = get_max_y()
    cy, cx = sy, sx
    ex, ey = get_line_len(cy), cy
    found_end = False
    while cy <= max_line:
        cln = get_line(cy)
        if cln.strip() == "":
            ey = max(sy, cy - 1)
            ex = get_line_len(ey)
            found_end = True
            break
        while cx < len(cln):
            if cln[cx] in ".!?":
                j = cx + 1
                while j < len(cln) and cln[j] in ")]'\"":
                    j += 1
                if j == len(cln) or cln[j] in (" ", "\t"):
                    ex, ey = j, cy
                    if around:
                        while ex < len(cln) and cln[ex] in (" ", "\t"):
                            ex += 1
                    found_end = True
                    break
            cx += 1
        if found_end:
            break
        cy += 1
        cx = 0
    if not found_end:
        ey = max_line
        ex = get_line_len(ey)
    if around and ex == get_line_len(ey) and sx > 0:
        cln0 = get_line(sy)
        while sx > 0 and cln0[sx - 1] in (" ", "\t"):
            sx -= 1
    return Span((sx, sy), (ex, ey), RegType.CHARWISE)


def textobj_quote(pos: tuple[int, int], quote_ch: str, around: bool) -> Span | None:
    x, y = pos
    ln = get_line(y)
    if not ln:
        return None
    # Collect unescaped quote positions on current line
    q_indices: list[int] = []
    i = 0
    while i < len(ln):
        if ln[i] == "\\" and i + 1 < len(ln):
            i += 2
            continue
        if ln[i] == quote_ch:
            q_indices.append(i)
        i += 1
    if len(q_indices) < 2:
        return None

    # Pair up quotes or find enclosing/upcoming pair just like Vim/Neovim
    chosen_pair: tuple[int, int] | None = None
    for idx in range(0, len(q_indices) - 1, 2):
        q1, q2 = q_indices[idx], q_indices[idx + 1]
        if q1 <= x <= q2:
            chosen_pair = (q1, q2)
            break
        if q1 > x:
            chosen_pair = (q1, q2)
            break
    if chosen_pair is None:
        # Check if cursor sits between an odd/even quote if odd usage
        for idx in range(len(q_indices) - 1):
            q1, q2 = q_indices[idx], q_indices[idx + 1]
            if q1 <= x <= q2:
                chosen_pair = (q1, q2)
                break
    if chosen_pair is None:
        return None

    q1, q2 = chosen_pair
    if not around:
        if q2 == q1 + 1:
            return Span((q1 + 1, y), (q1 + 1, y), RegType.CHARWISE, empty_insert_pos=(q1 + 1, y))
        return Span((q1 + 1, y), (q2, y), RegType.CHARWISE)
    else:
        sx, ex = q1, q2 + 1
        trail = ex
        while trail < len(ln) and ln[trail] in (" ", "\t"):
            trail += 1
        if trail > ex:
            ex = trail
        else:
            lead = sx
            while lead > 0 and ln[lead - 1] in (" ", "\t"):
                lead -= 1
            sx = lead
        return Span((sx, y), (ex, y), RegType.CHARWISE)


_BLOCK_PAIRS = {
    "(": ("(", ")"), ")": ("(", ")"), "b": ("(", ")"),
    "{": ("{", "}"), "}": ("{", "}"), "B": ("{", "}"),
    "[": ("[", "]"), "]": ("[", "]"),
    "<": ("<", ">"), ">": ("<", ">"),
}


def _find_block_pair(pos: tuple[int, int], open_ch: str, close_ch: str, count: int = 1) -> tuple[tuple[int, int], tuple[int, int]] | None:
    x, y = pos
    ln = get_line(y)
    max_line = get_max_y()

    # If cursor is directly on open_ch, enclosing search starts here;
    # if ahead on same line before any close_ch and not enclosed, Neovim also jumps forward on same line!
    def find_close_from(ox: int, oy: int) -> tuple[int, int] | None:
        depth = 1
        cy, cx = oy, ox + 1
        while cy <= max_line:
            cln = get_line(cy)
            while cx < len(cln):
                c = cln[cx]
                if c == open_ch:
                    depth += 1
                elif c == close_ch:
                    depth -= 1
                    if depth == 0:
                        return (cx, cy)
                cx += 1
            cy += 1
            cx = 0
        return None

    # 1. Try enclosing pair(s) around `pos`
    cur_x, cur_y = x, y
    if cur_x < len(ln) and ln[cur_x] == open_ch and count == 1:
        end_p = find_close_from(cur_x, cur_y)
        if end_p:
            return (cur_x, cur_y), end_p

    # Search backward for `count`-th unmatched open_ch that closes at or after `pos`
    balance = count
    by, bx = y, min(x, max(0, len(ln) - 1))
    # If cursor is directly on close_ch, don't count that close_ch against balance!
    if bx < len(ln) and ln[bx] == close_ch:
        if bx > 0:
            bx -= 1
        elif by > 0:
            by -= 1
            bx = max(0, get_line_len(by) - 1)
        else:
            by = -1

    enc_open: tuple[int, int] | None = None
    while by >= 0:
        bln = get_line(by)
        while bx >= 0:
            if bx < len(bln):
                c = bln[bx]
                if c == close_ch:
                    balance += 1
                elif c == open_ch:
                    balance -= 1
                    if balance == 0:
                        enc_open = (bx, by)
                        break
            bx -= 1
        if enc_open:
            break
        by -= 1
        if by >= 0:
            bx = max(0, get_line_len(by) - 1)

    if enc_open is not None:
        enc_close = find_close_from(enc_open[0], enc_open[1])
        if enc_close and pos_le(pos, enc_close):
            return enc_open, enc_close

    # 2. Fallback: look ahead on the SAME line (Neovim `ci(` / `di{` forward seek!)
    fx = x
    while fx < len(ln):
        if ln[fx] == open_ch:
            end_p = find_close_from(fx, y)
            if end_p:
                return (fx, y), end_p
            break
        fx += 1

    return None


def textobj_block(pos: tuple[int, int], kind: str, around: bool, count: int = 1) -> Span | None:
    if kind not in _BLOCK_PAIRS:
        return None
    open_ch, close_ch = _BLOCK_PAIRS[kind]
    pair = _find_block_pair(pos, open_ch, close_ch, count)
    if pair is None:
        return None
    (ox, oy), (cx, cy) = pair

    if around:
        return Span((ox, oy), (cx + 1, cy), RegType.CHARWISE)

    # Inner block
    if oy == cy and cx == ox + 1:
        return Span((ox + 1, oy), (ox + 1, oy), RegType.CHARWISE, empty_insert_pos=(ox + 1, oy))

    # Multi-line block where '{' is followed only by whitespace on oy, and '}' is preceded only by whitespace on cy:
    # Neovim treats inner block as linewise over lines [oy + 1 .. cy - 1] (or opens a line if cy == oy + 1)!
    if oy < cy:
        after_open = get_line(oy)[ox + 1 :]
        before_close = get_line(cy)[:cx]
        if after_open.strip() == "" and before_close.strip() == "":
            if cy == oy + 1:
                return Span((ox + 1, oy), (cx, cy), RegType.CHARWISE, open_line_inside=True)
            return Span((0, oy + 1), (get_line_len(cy - 1), cy - 1), RegType.LINEWISE)

    sx, sy = ox + 1, oy
    if sx > get_line_len(sy) and sy < cy:
        sy += 1
        sx = 0
    return Span((sx, sy), (cx, cy), RegType.CHARWISE)


_TAG_TOKEN_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9:_-]*)\b([^>]*?)(/?)>")


def textobj_tag(pos: tuple[int, int], around: bool) -> Span | None:
    """Support 'it' and 'at' HTML/XML tag text objects across multiple lines."""
    full_lines = [get_line(i) for i in range(get_line_count())]
    line_offsets = [0]
    for ln in full_lines:
        line_offsets.append(line_offsets[-1] + len(ln) + 1)
    doc = "\n".join(full_lines)
    cur_off = line_offsets[pos[1]] + min(pos[0], len(full_lines[pos[1]]))

    def off_to_pos(off: int) -> tuple[int, int]:
        # Binary/linear scan over line_offsets
        for ly in range(len(full_lines)):
            if line_offsets[ly] <= off <= line_offsets[ly + 1] - 1:
                return (off - line_offsets[ly], ly)
        return (len(full_lines[-1]), len(full_lines) - 1)

    # Parse tag stack to find innermost matched <tag>...</tag> enclosing or ahead on current line
    stack: list[tuple[str, int, int]] = []
    pairs: list[tuple[int, int, int, int]] = []  # (open_start, open_end, close_start, close_end)
    for m in _TAG_TOKEN_RE.finditer(doc):
        is_close = m.group(1) == "/"
        name = m.group(2).lower()
        is_self = m.group(4) == "/" or name in ("br", "hr", "img", "input", "meta", "link")
        if is_self and not is_close:
            if around and m.start() <= cur_off <= m.end():
                return Span(off_to_pos(m.start()), off_to_pos(m.end()), RegType.CHARWISE)
            continue
        if not is_close:
            stack.append((name, m.start(), m.end()))
        else:
            for s_idx in range(len(stack) - 1, -1, -1):
                if stack[s_idx][0] == name:
                    _, o_s, o_e = stack[s_idx]
                    del stack[s_idx:]
                    pairs.append((o_s, o_e, m.start(), m.end()))
                    break

    # Innermost enclosing pair
    enclosing = [p for p in pairs if p[0] <= cur_off < p[3]]
    chosen = None
    if enclosing:
        # Smallest span enclosing cur_off
        enclosing.sort(key=lambda p: (p[3] - p[0]))
        chosen = enclosing[0]
    else:
        # Look ahead on current line
        line_end_off = line_offsets[pos[1] + 1]
        ahead = [p for p in pairs if cur_off <= p[0] < line_end_off]
        if ahead:
            ahead.sort(key=lambda p: p[0])
            chosen = ahead[0]

    if not chosen:
        return None
    o_s, o_e, c_s, c_e = chosen
    if around:
        return Span(off_to_pos(o_s), off_to_pos(c_e), RegType.CHARWISE)
    if o_e == c_s:
        ip = off_to_pos(o_e)
        return Span(ip, ip, RegType.CHARWISE, empty_insert_pos=ip)
    # Multi-line tag interior check
    sp = off_to_pos(o_e)
    ep = off_to_pos(c_s)
    if sp[1] < ep[1] and get_line(sp[1])[sp[0]:].strip() == "" and get_line(ep[1])[:ep[0]].strip() == "":
        if ep[1] == sp[1] + 1:
            return Span(sp, ep, RegType.CHARWISE, open_line_inside=True)
        return Span((0, sp[1] + 1), (get_line_len(ep[1] - 1), ep[1] - 1), RegType.LINEWISE)
    return Span(sp, ep, RegType.CHARWISE)


def resolve_text_object(pos: tuple[int, int], around: bool, obj_ch: str, count: int = 1) -> Span | None:
    if obj_ch == "w":
        return textobj_word(pos, around=around, big=False, count=count)
    if obj_ch == "W":
        return textobj_word(pos, around=around, big=True, count=count)
    if obj_ch == "p":
        return textobj_paragraph(pos, around=around, count=count)
    if obj_ch == "s":
        return textobj_sentence(pos, around=around)
    if obj_ch in ('"', "'", "`"):
        return textobj_quote(pos, obj_ch, around=around)
    if obj_ch in _BLOCK_PAIRS:
        return textobj_block(pos, obj_ch, around=around, count=count)
    if obj_ch == "t":
        return textobj_tag(pos, around=around)
    return None


# ========================================================================
# OPERATOR APPLICATION ENGINE
# ========================================================================
def transform_text_case(s: str, op: str) -> str:
    if op == "gu":
        return s.lower()
    if op == "gU":
        return s.upper()
    return s.swapcase()


def wrap_lines_to_width(lines: list[str], width: int) -> list[str]:
    if not lines or width <= 0:
        return lines
    indent_match = re.match(r"^[ \t]*", lines[0])
    indent = indent_match.group(0) if indent_match else ""
    words = " ".join(ln.strip() for ln in lines if ln.strip()).split()
    if not words:
        return [indent]
    out: list[str] = []
    cur = indent + words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            out.append(cur)
            cur = indent + w
    out.append(cur)
    return out


def apply_operator_span(
    op: str,
    span: Span,
    reg: str | None = None,
    count: int = 1,
    enter_insert_cb=None,
) -> bool:
    """
    Execute operator `op` ('d', 'c', 'y', 'gu', 'gU', 'g~', '>', '<', '=', 'gc', 'gq', 'gw')
    on `span`. Returns True if `enter_insert_cb` was invoked (caller stays in Insert mode).
    """
    s, e = sort_pos(span.start, span.end_excl)

    # Special empty delimiter/tag case for 'c' (e.g. ci( on '()', ci" on '""')
    if op == "c":
        if span.open_line_inside:
            push_undo()
            set_cursor(s[0], s[1], allow_past_eol=True)
            N10X.Editor.ExecuteCommand("InsertLineAfter")
            g_Marks.record_change(get_cursor())
            if enter_insert_cb:
                enter_insert_cb(already_pushed_undo=True)
            return True
        if span.empty_insert_pos is not None and s == e:
            push_undo()
            set_cursor(span.empty_insert_pos[0], span.empty_insert_pos[1], allow_past_eol=True)
            g_Marks.record_change(span.empty_insert_pos)
            if enter_insert_cb:
                enter_insert_cb(already_pushed_undo=True)
            return True

    # YANK
    if op == "y":
        if span.regtype == RegType.LINEWISE:
            text = extract_linewise_text(s[1], e[1])
            g_Registers.write(reg, text, RegType.LINEWISE, is_yank=True)
            g_Marks.last_change_start[g_Marks._cur_file()] = (0, s[1])
            g_Marks.last_change_end[g_Marks._cur_file()] = (get_line_len(e[1]), e[1])
            cx, cy = get_cursor()
            if cy > s[1]:
                set_cursor(cx if not g_Opts.startofline else first_non_blank(s[1]), s[1], update_curswant=False)
        else:
            text = extract_charwise_text(s, e)
            g_Registers.write(reg, text, RegType.CHARWISE, is_yank=True)
            end_mark = (max(0, e[0] - 1), e[1])
            g_Marks.last_change_start[g_Marks._cur_file()] = s
            g_Marks.last_change_end[g_Marks._cur_file()] = end_mark
            set_cursor(s[0], s[1])
        N10X.Editor.ClearSelection()
        return False

    # DELETE
    if op == "d":
        push_undo()
        N10X.Editor.BeginTextUpdate()
        try:
            if span.regtype == RegType.LINEWISE:
                text = extract_linewise_text(s[1], e[1])
                g_Registers.write(reg, text, RegType.LINEWISE, is_delete=True)
                nx, ny = delete_linewise_range(s[1], e[1])
                g_Marks.record_change((nx, ny))
                if g_Opts.startofline:
                    set_cursor(nx, ny)
                else:
                    set_cursor(None, ny, update_curswant=False)
            else:
                text = extract_charwise_text(s, e)
                g_Registers.write(reg, text, RegType.CHARWISE, is_delete=True)
                np = delete_charwise_range(s, e)
                g_Marks.record_change(np)
                set_cursor(np[0], np[1])
        finally:
            N10X.Editor.EndTextUpdate()
            pop_undo()
        return False

    # CHANGE
    if op == "c":
        push_undo()  # Closed when leaving Insert mode so 'c' + typing is 1 atomic undo!
        if span.regtype == RegType.LINEWISE:
            text = extract_linewise_text(s[1], e[1])
            g_Registers.write(reg, text, RegType.LINEWISE, is_delete=True)
            indent_m = re.match(r"^[ \t]*", get_line(s[1]))
            indent = indent_m.group(0) if indent_m else ""
            if s[1] == e[1]:
                N10X.Editor.SetLine(s[1], indent)
                ny = s[1]
            else:
                N10X.Editor.SetTextRange(s[1], e[1], indent)
                ny = min(s[1], get_max_y())
            N10X.Editor.ClearSelection()
            set_cursor(len(indent), ny, allow_past_eol=True)
            g_Marks.record_change((len(indent), ny))
        else:
            text = extract_charwise_text(s, e)
            g_Registers.write(reg, text, RegType.CHARWISE, is_delete=True)
            np = delete_charwise_range(s, e)
            set_cursor(np[0], np[1], allow_past_eol=True)
            g_Marks.record_change(np)

        if enter_insert_cb:
            enter_insert_cb(already_pushed_undo=True)
        return True

    # CASE OPERATORS: gu, gU, g~
    if op in ("gu", "gU", "g~"):
        push_undo()
        N10X.Editor.BeginTextUpdate()
        try:
            if span.regtype == RegType.LINEWISE:
                for y in range(s[1], e[1] + 1):
                    N10X.Editor.SetLine(y, transform_text_case(get_line(y), op))
                g_Marks.record_change((0, s[1]), (get_line_len(e[1]), e[1]))
                set_cursor(first_non_blank(s[1]) if g_Opts.startofline else s[0], s[1])
            else:
                if s[1] == e[1]:
                    ln = get_line(s[1])
                    N10X.Editor.SetLine(s[1], ln[:s[0]] + transform_text_case(ln[s[0]:e[0]], op) + ln[e[0]:])
                else:
                    for y in range(s[1], e[1] + 1):
                        ln = get_line(y)
                        if y == s[1]:
                            N10X.Editor.SetLine(y, ln[:s[0]] + transform_text_case(ln[s[0]:], op))
                        elif y == e[1]:
                            N10X.Editor.SetLine(y, transform_text_case(ln[:e[0]], op) + ln[e[0]:])
                        else:
                            N10X.Editor.SetLine(y, transform_text_case(ln, op))
                g_Marks.record_change(s, (max(0, e[0] - 1), e[1]))
                set_cursor(s[0], s[1])
        finally:
            N10X.Editor.EndTextUpdate()
            pop_undo()
        return False

    # INDENT / DEDENT / FORMAT / COMMENT / WRAP (Line-oriented)
    y1 = s[1]
    y2 = e[1] - 1 if (span.regtype == RegType.CHARWISE and e[1] > s[1] and e[0] == 0) else e[1]
    y2 = clamp(y1, get_max_y(), y2)

    if op in (">", "<"):
        push_undo()
        N10X.Editor.BeginTextUpdate()
        try:
            cmd_name = "IndentLine" if op == ">" else "UnindentLine"
            for _ in range(max(1, count)):
                if y2 < get_max_y():
                    N10X.Editor.SetSelection((0, y1), (0, y2 + 1))
                else:
                    N10X.Editor.SetSelection((0, y1), (get_line_len(y2), y2))
                N10X.Editor.ExecuteCommand(cmd_name)
            N10X.Editor.ClearSelection()
            g_Marks.record_change((0, y1), (get_line_len(y2), y2))
            set_cursor(first_non_blank(y1), y1)
        finally:
            N10X.Editor.EndTextUpdate()
            pop_undo()
        return False

    if op == "=":
        push_undo()
        try:
            N10X.Editor.SetSelection((0, y1), (get_line_len(y2), y2))
            N10X.Editor.ExecuteCommand("FormatSelection")
            N10X.Editor.ClearSelection()
            g_Marks.record_change((0, y1), (get_line_len(y2), y2))
            set_cursor(first_non_blank(y1), y1)
        finally:
            pop_undo()
        return False

    if op == "gc":
        push_undo()
        try:
            if y2 < get_max_y():
                N10X.Editor.SetSelection((0, y1), (0, y2 + 1))
            else:
                N10X.Editor.SetSelection((0, y1), (get_line_len(y2), y2))
            custom_mod = getattr(N10X, "_custom_utils_runtime", None) or sys.modules.get("CustomUtils")
            handled = False
            if custom_mod is not None and hasattr(custom_mod, "OnInterceptCommand"):
                handled = bool(custom_mod.OnInterceptCommand("ToggleComment"))
            if not handled:
                N10X.Editor.ExecuteCommand("ToggleComment")
            N10X.Editor.ClearSelection()
            g_Marks.record_change((0, y1), (get_line_len(y2), y2))
            set_cursor(first_non_blank(y1), y1)
        finally:
            pop_undo()
        return False

    if op in ("gq", "gw"):
        orig_pos = get_cursor()
        push_undo()
        try:
            src_lines = [get_line(y) for y in range(y1, y2 + 1)]
            wrapped = wrap_lines_to_width(src_lines, g_Opts.textwidth)
            N10X.Editor.SetTextRange(y1, y2, "\n".join(wrapped))
            g_Marks.record_change((0, y1), (0, min(get_max_y(), y1 + len(wrapped) - 1)))
            if op == "gw":
                set_cursor(orig_pos[0], min(orig_pos[1], get_max_y()))
            else:
                set_cursor(first_non_blank(y1), y1)
        finally:
            pop_undo()
        return False

    return False


# ========================================================================
# PASTE ENGINE (p, P, gp, gP, ]p, [p + Blockwise + Visual Paste)
# ========================================================================
def _reindent_lines(lines: list[str], target_indent: str) -> list[str]:
    non_empty = [ln for ln in lines if ln.strip() != ""]
    if not non_empty:
        return lines
    min_ws = min(len(ln) - len(ln.lstrip(" \t")) for ln in non_empty)
    out = []
    for ln in lines:
        if ln.strip() == "":
            out.append("")
        else:
            out.append(target_indent + ln[min_ws:])
    return out


def execute_paste(
    after: bool = True,
    reg: str | None = None,
    count: int = 1,
    cursor_after: bool = False,
    match_indent: bool = False,
):
    entry = g_Registers.read(reg, alternate_file=g_Marks.alternate_file)
    if entry.text == "" and entry.regtype != RegType.LINEWISE:
        return

    cx, cy = get_cursor()
    push_undo()
    N10X.Editor.BeginTextUpdate()
    try:
        if entry.regtype == RegType.LINEWISE:
            raw_lines = entry.text.split("\n")
            if match_indent:
                cur_indent_m = re.match(r"^[ \t]*", get_line(cy))
                cur_indent = cur_indent_m.group(0) if cur_indent_m else ""
                raw_lines = _reindent_lines(raw_lines, cur_indent)
            block_lines = raw_lines * max(1, count)

            if after:
                # Insert lines below cy via InsertText at EOL (safe for trailing blank lines in 10x)
                N10X.Editor.ClearSelection()
                N10X.Editor.SetCursorPos((get_line_len(cy), cy))
                N10X.Editor.InsertText("\n" + "\n".join(block_lines))
                first_pasted_y = cy + 1
                last_pasted_y = cy + len(block_lines)
            else:
                # Insert lines above cy via InsertText at BOL
                N10X.Editor.ClearSelection()
                N10X.Editor.SetCursorPos((0, cy))
                N10X.Editor.InsertText("\n".join(block_lines) + "\n")
                first_pasted_y = cy
                last_pasted_y = cy + len(block_lines) - 1

            g_Marks.record_change((0, first_pasted_y), (get_line_len(last_pasted_y), last_pasted_y))
            if cursor_after:
                dest_y = min(get_max_y(), last_pasted_y + 1)
                set_cursor(first_non_blank(dest_y), dest_y)
            else:
                set_cursor(first_non_blank(first_pasted_y), first_pasted_y)

        elif entry.regtype == RegType.BLOCKWISE:
            rows = entry.text.split("\n")
            cur_len = get_line_len(cy)
            ins_x = (cx + 1 if cur_len > 0 else 0) if after else cx
            # Ensure buffer has enough lines
            needed_max_y = cy + len(rows) - 1
            if needed_max_y > get_max_y():
                extra = needed_max_y - get_max_y()
                last_y = get_max_y()
                N10X.Editor.SetTextRange(last_y, last_y, get_line(last_y) + ("\n" * extra))
            max_w = max((len(r) for r in rows), default=0)
            for idx, r in enumerate(rows):
                ty = cy + idx
                ln = get_line(ty)
                if len(ln) < ins_x:
                    ln = ln + (" " * (ins_x - len(ln)))
                padded = r.ljust(max_w) if idx < len(rows) and len(rows) > 1 and False else r
                seg = padded * max(1, count)
                N10X.Editor.SetLine(ty, ln[:ins_x] + seg + ln[ins_x:])
            g_Marks.record_change((ins_x, cy), (ins_x + max_w * max(1, count) - 1, cy + len(rows) - 1))
            if cursor_after:
                set_cursor(ins_x + max_w * max(1, count), cy)
            else:
                set_cursor(ins_x, cy)

        else:
            # CHARWISE
            ln = get_line(cy)
            ins_x = min(len(ln), cx + 1) if (after and len(ln) > 0) else min(len(ln), cx)
            payload = entry.text * max(1, count)
            N10X.Editor.ClearSelection()
            N10X.Editor.SetCursorPos((ins_x, cy))
            N10X.Editor.InsertText(payload)
            end_x, end_y = N10X.Editor.GetCursorPos()
            g_Marks.record_change((ins_x, cy), (max(0, end_x - 1), end_y))
            if "\n" in payload:
                if cursor_after:
                    set_cursor(end_x, end_y)
                else:
                    set_cursor(ins_x, cy)
            else:
                if cursor_after:
                    set_cursor(end_x, end_y)
                else:
                    set_cursor(max(0, end_x - 1), end_y)
    finally:
        N10X.Editor.EndTextUpdate()
        pop_undo()


# ========================================================================
# NUMBER INCREMENT / DECREMENT (<C-a>, <C-x>, Visual g<C-a>, g<C-x>)
# ========================================================================
_NUM_TOKEN_RE = re.compile(r"0[xX][0-9a-fA-F]+|0[bB][01]+|-?[0-9]+")


def _increment_number_on_line(y: int, min_x: int, delta: int) -> tuple[int, int] | None:
    ln = get_line(y)
    if not ln:
        return None
    chosen = None
    for m in _NUM_TOKEN_RE.finditer(ln):
        if m.end() > min_x:
            chosen = m
            break
    if chosen is None:
        return None

    tok = chosen.group(0)
    s_col, e_col = chosen.start(), chosen.end()
    # Handle case like 'a-5' when cursor is at 'a': 'a-5' in Vim treats '-5' as negative number!
    if tok.startswith(("0x", "0X")):
        prefix = tok[:2]
        digits = tok[2:]
        is_upper = any(c.isupper() for c in digits) or (not any(c.islower() for c in digits) and prefix == "0X")
        val = max(0, int(digits, 16) + delta)
        fmt = f"{val:X}" if is_upper else f"{val:x}"
        if len(digits) > 1 and digits.startswith("0"):
            fmt = fmt.zfill(len(digits))
        repl = prefix + fmt
    elif tok.startswith(("0b", "0B")):
        prefix = tok[:2]
        digits = tok[2:]
        val = max(0, int(digits, 2) + delta)
        fmt = bin(val)[2:]
        if len(digits) > 1 and digits.startswith("0"):
            fmt = fmt.zfill(len(digits))
        repl = prefix + fmt
    else:
        neg = tok.startswith("-")
        digits = tok[1:] if neg else tok
        val = int(tok, 10) + delta
        if len(digits) > 1 and digits.startswith("0"):
            abs_s = str(abs(val)).zfill(len(digits))
            repl = ("-" + abs_s) if val < 0 else abs_s
        else:
            repl = str(val)

    new_ln = ln[:s_col] + repl + ln[e_col:]
    N10X.Editor.SetLine(y, new_ln)
    end_cursor_x = s_col + len(repl) - 1
    return (max(0, end_cursor_x), y)


def execute_inc_dec(delta: int):
    cx, cy = get_cursor()
    push_undo()
    try:
        res = _increment_number_on_line(cy, cx, delta)
        if res is not None:
            g_Marks.record_change(res)
            set_cursor(res[0], res[1])
    finally:
        pop_undo()


# ========================================================================
# GLOBAL ENGINE STATE (Modes, Grammar, Visual, Insert, Macros, Dot-Repeat)
# ========================================================================
g_Mode: int = Mode.INSERT
g_HandlingKey: bool = False
g_HandleKeyIntercepts: bool = True
g_HandleCharKeyIntercepts: bool = True
g_SuppressNextUserChar: bool = False
_last_explicit_scroll_ts: float = 0.0


def _mark_explicit_scroll():
    global _last_explicit_scroll_ts
    _last_explicit_scroll_ts = time.monotonic()

# Normal / Operator-Pending parser state
class PendingState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.reg: str | None = None
        self.awaiting_reg: bool = False
        self.count1: str = ""
        self.operator: str | None = None       # 'd', 'c', 'y', 'gu', 'gU', 'g~', '>', '<', '=', 'gc', 'gq', 'gw'
        self.motion_force: str | None = None   # 'v', 'V', '\x16' (from o_v, o_V, o_CTRL-V)
        self.count2: str = ""
        self.prefix: str = ""                  # 'g', 'z', '[', ']', "'", '`', 'm', 'f', 'F', 't', 'T', 'r', '@', 'q', 'Z', '<C-w>'

    def effective_count(self) -> int:
        c1 = int(self.count1) if self.count1 else 1
        c2 = int(self.count2) if self.count2 else 1
        return c1 * c2

    def has_explicit_count(self) -> bool:
        return bool(self.count1 or self.count2)

    def display_str(self) -> str:
        out = ""
        if self.awaiting_reg:
            out += '"'
        elif self.reg:
            out += '"' + self.reg
        out += self.count1
        if self.operator:
            out += self.operator
        if self.motion_force:
            out += "^V" if self.motion_force == "\x16" else self.motion_force
        out += self.count2
        if self.prefix and self.prefix != self.operator:
            out += "^W" if self.prefix == "\x17" else self.prefix
        return out


g_Pending = PendingState()

# Visual mode state
g_VisualAnchor: tuple[int, int] = (0, 0)
g_VisualBlockEnd: tuple[int, int] = (0, 0)
g_VisualDollar: bool = False

# Insert / Replace session state
class InsertSession:
    def __init__(self):
        self.active: bool = False
        self.start_pos: tuple[int, int] = (0, 0)
        self.typed_chars: list[str] = []
        self.events: list[tuple[str, object]] = []
        self.replace_mode: bool = False  # 'R' overtype
        self.single_replace: bool = False
        self.overwritten_stack: list[tuple[int, int, str | None]] = []
        self.ctrl_o_one_shot: bool = False
        self.awaiting_ctrl_r: bool = False
        self.ctrl_r_expr_mode: bool = False
        self.ctrl_r_expr_buf: str = ""
        self.block_edit: dict | None = None  # Visual Block I/A/c/C replication info
        self.repeat_count: int = 1           # e.g. '3iabc<Esc>' repeats 'abc' 3 times!


g_Insert = InsertSession()

# Exit-insert char sequence timer (e.g. 'jk')
g_ExitInsertTimer: float = 0.0
g_ExitInsertBuffer: str | None = None

# Dot-repeat & Macro state
class RepeatAndMacroManager:
    MAX_MACRO_DEPTH = 32

    def __init__(self):
        # Dot-repeat
        self.recording_change: bool = False
        self.current_change_events: list[tuple[str, object]] = []
        self.current_change_base_count: int = 1
        self.last_change_events: list[tuple[str, object]] = []
        self.replaying_dot: bool = False

        # Macros
        self.recording_reg: str = ""          # lowercase 'a'..'z'
        self.recording_append: bool = False
        self.macro_events: dict[str, list[tuple[str, object]]] = {}
        self.current_macro_buf: list[tuple[str, object]] = []
        self.last_recorded_reg: str = ""      # for 'Q' (Neovim 0.9+)
        self.last_executed_reg: str = ""      # for '@@'
        self.macro_depth: int = 0

    def begin_change_capture(self):
        if self.replaying_dot:
            return
        self.recording_change = True
        self.current_change_events = []

    def record_change_event(self, kind: str, payload: object):
        if self.replaying_dot or not self.recording_change:
            return
        self.current_change_events.append((kind, payload))

    def commit_change_capture(self):
        if self.replaying_dot:
            return
        if self.recording_change and self.current_change_events:
            self.last_change_events = list(self.current_change_events)
        self.recording_change = False
        self.current_change_events = []

    def cancel_change_capture(self):
        if self.replaying_dot:
            return
        self.recording_change = False
        self.current_change_events = []

    def events_to_string(self, events: list[tuple[str, object]]) -> str:
        parts = []
        for kind, payload in events:
            if kind == "char":
                parts.append(str(payload))
            elif kind == "key" and isinstance(payload, Key):
                k = payload
                if k.control and len(k.key) == 1:
                    parts.append(f"<C-{k.key.lower()}>")
                elif k.key == "Escape":
                    parts.append("<Esc>")
                elif k.key in ("Enter", "Return"):
                    parts.append("<CR>")
                elif k.key == "Backspace":
                    parts.append("<BS>")
                elif k.key == "Delete":
                    parts.append("<Del>")
                elif k.key == "Tab":
                    parts.append("<S-Tab>" if k.shift else "<Tab>")
        return "".join(parts)


g_Recorder = RepeatAndMacroManager()


# Command-line state (:, /, ?, =)
class CommandlineContext:
    def __init__(self):
        self.prompt: str = ":"          # ':', '/', '?', '='
        self.text: str = ""             # text AFTER prompt
        self.cursor_char: str = "_"
        self.cursor_pos: int = 0        # 0 .. len(self.text)
        self.command_history: list[str] = []
        self.search_history: list[str] = []
        self.history_index: int = 0
        self.history_filter: str | None = None
        self.history_limit: int = 200
        self.result: str = ""
        self.awaiting_ctrl_r: bool = False
        self.return_mode: int = Mode.NORMAL
        self.for_operator: PendingState | None = None  # When '/' or '?' invoked inside d/pat<CR>!
        self.tab_candidates: list[str] = []
        self.tab_index: int = -1

    @property
    def full_text(self) -> str:
        return self.prompt + self.text


g_Cmdline = CommandlineContext()


# ========================================================================
# MODE TRANSITIONS & VISUAL SELECTION SYNC
# ========================================================================
def in_visual_mode() -> bool:
    return bool(g_Opts.vim_enabled and g_Mode in (Mode.VISUAL, Mode.VISUAL_LINE, Mode.VISUAL_BLOCK))


def update_visual_selection():
    global g_VisualBlockEnd
    if not in_visual_mode():
        return
    end = get_cursor()
    start = g_VisualAnchor

    if g_Mode == Mode.VISUAL:
        s, e = sort_pos(start, end)
        N10X.Editor.SetSelection(s, (e[0] + 1, e[1]), cursor_index=1)
    elif g_Mode == Mode.VISUAL_LINE:
        y1, y2 = min(start[1], end[1]), max(start[1], end[1])
        if y2 >= get_max_y():
            N10X.Editor.SetSelection((0, y1), (get_line_len(y2), y2), cursor_index=1)
        else:
            N10X.Editor.SetSelection((0, y1), (0, y2 + 1), cursor_index=1)
    elif g_Mode == Mode.VISUAL_BLOCK:
        g_VisualBlockEnd = end
        y1, y2 = min(start[1], end[1]), max(start[1], end[1])
        if g_VisualDollar:
            max_r = max((get_line_len(y) for y in range(y1, y2 + 1)), default=0)
            x1 = min(start[0], end[0])
            N10X.Editor.SetCursorRectSelect((x1, y1), (max_r, y2))
        else:
            x1, x2 = min(start[0], end[0]), max(start[0], end[0])
            N10X.Editor.SetCursorRectSelect((x1, y1), (x2 + 1, y2))

    N10X.Editor.SetCursorVisible(1, False)


def save_visual_marks():
    f = g_Marks._cur_file()
    end = g_VisualBlockEnd if g_Mode == Mode.VISUAL_BLOCK else get_cursor()
    s, e = sort_pos(g_VisualAnchor, end)
    g_Marks.visual_start[f] = s
    g_Marks.visual_end[f] = e
    g_Marks.last_visual_mode = g_Mode


def enter_visual_mode(target_mode: int):
    global g_Mode, g_VisualAnchor, g_VisualBlockEnd, g_VisualDollar
    g_Cmdline.result = ""
    if not in_visual_mode():
        g_VisualAnchor = get_cursor()
        g_VisualBlockEnd = g_VisualAnchor
        g_VisualDollar = False
    g_Mode = target_mode
    g_Pending.reset()
    update_visual_selection()
    update_cursor_and_status()


def enter_insert_mode(
    already_pushed_undo: bool = False,
    replace_mode: bool = False,
    repeat_count: int = 1,
    block_edit: dict | None = None,
):
    global g_Mode
    if not already_pushed_undo:
        push_undo()
    g_Mode = Mode.REPLACE if replace_mode else Mode.INSERT
    g_Insert.active = True
    g_Insert.start_pos = get_cursor()
    g_Insert.typed_chars = []
    g_Insert.events = []
    g_Insert.replace_mode = replace_mode
    g_Insert.single_replace = False
    g_Insert.overwritten_stack = []
    g_Insert.awaiting_ctrl_r = False
    g_Insert.ctrl_r_expr_mode = False
    g_Insert.ctrl_r_expr_buf = ""
    g_Insert.block_edit = block_edit
    g_Insert.repeat_count = max(1, repeat_count)
    g_Pending.reset()
    if N10X.Editor.GetCursorCount() <= 1:
        N10X.Editor.ClearSelection()
    N10X.Editor.ResetCursorBlink()
    update_cursor_and_status()


def _finalize_insert_session():
    """Apply multi-count insert repetition (e.g. '3iab<Esc>') and Visual-Block I/A/c/C replication."""
    session_text = "".join(g_Insert.typed_chars)
    g_Registers.last_inserted = session_text
    sx, sy = g_Insert.start_pos
    cx, cy = get_cursor()
    g_Marks.last_insert_pos[g_Marks._cur_file()] = (cx, cy)

    # 1. Visual Block I / A / c / C multi-line replication
    if g_Insert.block_edit is not None:
        be = g_Insert.block_edit
        g_Insert.block_edit = None
        # Only replicate on single-line insert (standard Neovim rule: <CR> cancels block replication)
        if cy == sy and "\n" not in session_text and session_text != "":
            inserted = get_line(sy)[sx:cx] if cx >= sx else session_text
            y1, y2 = be["y1"], be["y2"]
            col = be["col"]
            bmode = be["mode"]
            dollar = be.get("dollar", False)
            N10X.Editor.BeginTextUpdate()
            try:
                for y in range(y1, y2 + 1):
                    if y == sy:
                        continue
                    ln = get_line(y)
                    if bmode == "I":
                        # Neovim skips empty lines if I started past col 0 unless line has text
                        if len(ln) == 0 and col > 0:
                            continue
                        ins_c = min(col, len(ln))
                        N10X.Editor.SetLine(y, ln[:ins_c] + inserted + ln[ins_c:])
                    elif bmode == "A":
                        if dollar:
                            N10X.Editor.SetLine(y, ln + inserted)
                        else:
                            if len(ln) < col:
                                ln = ln + (" " * (col - len(ln)))
                            N10X.Editor.SetLine(y, ln[:col] + inserted + ln[col:])
                    elif bmode in ("c", "C"):
                        if len(ln) < col:
                            ln = ln + (" " * (col - len(ln)))
                        N10X.Editor.SetLine(y, ln[:col] + inserted + ln[col:])
            finally:
                N10X.Editor.EndTextUpdate()
        set_cursor(max(0, cx - 1), sy)
        return

    # 2. Counted insert (e.g. '4i-<Esc>' -> '----')
    if g_Insert.repeat_count > 1 and session_text:
        extra = session_text * (g_Insert.repeat_count - 1)
        N10X.Editor.InsertText(extra)
        cx, cy = get_cursor()

    # Step cursor left 1 on leaving Insert mode (standard Vim/Neovim behavior)
    if cx > 0:
        set_cursor(cx - 1, cy)
    else:
        set_cursor(0, cy)


def enter_normal_mode(pop_insert_undo: bool = True, clear_result: bool = False):
    global g_Mode, g_VisualDollar
    was_insert = g_Mode in (Mode.INSERT, Mode.REPLACE) and g_Insert.active
    was_visual = in_visual_mode()
    was_cmdline = g_Mode == Mode.COMMANDLINE

    if clear_result:
        g_Cmdline.result = ""

    if was_visual:
        save_visual_marks()
        N10X.Editor.ClearSelection()
        N10X.Editor.ClearMultiCursors()
        g_VisualDollar = False
        # Clamp cursor onto valid Normal mode char (e.g. if cursor sat at EOL)
        cx, cy = get_cursor()
        set_cursor(cx, cy, allow_past_eol=False, update_curswant=False)

    if was_insert:
        g_Insert.active = False
        _finalize_insert_session()
        if pop_insert_undo:
            close_all_undo_groups()
        g_Recorder.commit_change_capture()
    elif not was_cmdline:
        g_Recorder.cancel_change_capture()

    g_Mode = Mode.NORMAL
    g_Pending.reset()
    N10X.Editor.ResetCursorBlink()
    update_cursor_and_status()


def enter_commandline_mode(
    prompt: str,
    initial_text: str = "",
    for_operator: PendingState | None = None,
    return_mode: int = Mode.NORMAL,
):
    global g_Mode
    g_Mode = Mode.COMMANDLINE
    g_Cmdline.prompt = prompt
    g_Cmdline.text = initial_text
    g_Cmdline.cursor_pos = len(initial_text)
    g_Cmdline.result = ""
    g_Cmdline.awaiting_ctrl_r = False
    g_Cmdline.for_operator = for_operator
    g_Cmdline.return_mode = return_mode
    g_Cmdline.history_filter = None
    g_Cmdline.tab_candidates = []
    g_Cmdline.tab_index = -1

    hist = g_Cmdline.command_history if prompt == ":" else g_Cmdline.search_history
    g_Cmdline.history_index = len(hist)
    update_cursor_and_status()


def update_cursor_and_status():
    rec_suffix = f"  recording @{g_Recorder.recording_reg}" if g_Recorder.recording_reg else ""

    if g_Mode == Mode.SUSPENDED:
        N10X.Editor.SetCursorVisible(0, True)
        N10X.Editor.SetCursorMode("Line")
        N10X.Editor.SetStatusBarText("-- VIM DISABLED --")
        return

    if g_Mode == Mode.COMMANDLINE:
        N10X.Editor.SetCursorVisible(0, prompt_keeps_cursor_visible(g_Cmdline.prompt))
        N10X.Editor.SetCursorMode("Block")
        t = g_Cmdline.text
        cp = clamp(0, len(t), g_Cmdline.cursor_pos)
        shown = g_Cmdline.prompt + t[:cp] + g_Cmdline.cursor_char + t[cp:]
        N10X.Editor.SetStatusBarText(shown + rec_suffix)
        return

    if g_Mode == Mode.INSERT:
        N10X.Editor.SetCursorVisible(0, True)
        if g_Insert.single_replace:
            N10X.Editor.SetCursorMode("Underscore")
            N10X.Editor.SetStatusBarText("r" + rec_suffix)
        elif g_Insert.ctrl_r_expr_mode:
            N10X.Editor.SetCursorMode("Line")
            N10X.Editor.SetStatusBarText("=" + g_Insert.ctrl_r_expr_buf + "_" + rec_suffix)
        else:
            N10X.Editor.SetCursorMode("Line")
            N10X.Editor.SetStatusBarText("-- INSERT --" + rec_suffix)
        return

    if g_Mode == Mode.REPLACE:
        N10X.Editor.SetCursorVisible(0, True)
        N10X.Editor.SetCursorMode("Underscore")
        N10X.Editor.SetStatusBarText("-- REPLACE --" + rec_suffix)
        return

    if g_Mode == Mode.VISUAL:
        N10X.Editor.SetCursorVisible(0, True)
        N10X.Editor.SetCursorMode("Block")
        pend = g_Pending.display_str()
        N10X.Editor.SetStatusBarText(f"-- VISUAL --  {pend}".rstrip() + rec_suffix)
        return

    if g_Mode == Mode.VISUAL_LINE:
        N10X.Editor.SetCursorVisible(0, True)
        N10X.Editor.SetCursorMode("Block")
        pend = g_Pending.display_str()
        N10X.Editor.SetStatusBarText(f"-- VISUAL LINE --  {pend}".rstrip() + rec_suffix)
        return

    if g_Mode == Mode.VISUAL_BLOCK:
        N10X.Editor.SetCursorVisible(0, True)
        N10X.Editor.SetCursorMode("Block")
        pend = g_Pending.display_str()
        N10X.Editor.SetStatusBarText(f"-- VISUAL BLOCK --  {pend}".rstrip() + rec_suffix)
        return

    # NORMAL / OPERATOR-PENDING
    N10X.Editor.SetCursorVisible(0, True)
    pend = g_Pending.display_str()
    if g_Pending.operator or g_Pending.prefix == "r":
        N10X.Editor.SetCursorMode("Underscore")
    else:
        N10X.Editor.SetCursorMode("Block")

    if g_Insert.ctrl_o_one_shot:
        base = "-- (insert) --"
        if pend:
            base += f"  {pend}"
        N10X.Editor.SetStatusBarText(base + rec_suffix)
    elif pend:
        N10X.Editor.SetStatusBarText(pend + rec_suffix)
    elif g_Cmdline.result:
        N10X.Editor.SetStatusBarText(g_Cmdline.result + rec_suffix)
    else:
        scope = ""
        if g_Opts.display_scope_name:
            sc = N10X.Editor.GetCurrentScopeName()
            if sc:
                scope = f"Scope: {sc}"
        N10X.Editor.SetStatusBarText((scope + rec_suffix).strip())


def prompt_keeps_cursor_visible(prompt: str) -> bool:
    return prompt in ("/", "?")


# ========================================================================
# SAFE EXPRESSION EVALUATOR (For "= register & <C-r>=)
# ========================================================================
import ast as _ast
import operator as _pyop

_SAFE_BINOPS = {
    _ast.Add: _pyop.add,
    _ast.Sub: _pyop.sub,
    _ast.Mult: _pyop.mul,
    _ast.Div: _pyop.truediv,
    _ast.FloorDiv: _pyop.floordiv,
    _ast.Mod: _pyop.mod,
    _ast.Pow: _pyop.pow,
}
_SAFE_UNARYOPS = {
    _ast.UAdd: _pyop.pos,
    _ast.USub: _pyop.neg,
}


def eval_vim_expr(expr: str) -> str:
    expr = expr.strip()
    if not expr:
        return ""
    try:
        node = _ast.parse(expr, mode="eval")

        def _eval(n):
            if isinstance(n, _ast.Expression):
                return _eval(n.body)
            if isinstance(n, _ast.Constant) and isinstance(n.value, (int, float, str)):
                return n.value
            if isinstance(n, _ast.BinOp) and type(n.op) in _SAFE_BINOPS:
                return _SAFE_BINOPS[type(n.op)](_eval(n.left), _eval(n.right))
            if isinstance(n, _ast.UnaryOp) and type(n.op) in _SAFE_UNARYOPS:
                return _SAFE_UNARYOPS[type(n.op)](_eval(n.operand))
            raise ValueError("Unsupported expression")

        val = _eval(node)
        if isinstance(val, float) and val.is_integer():
            return str(int(val))
        return str(val)
    except Exception:
        return ""


# ========================================================================
# JOIN LINES, OPEN FILE UNDER CURSOR, WINDOW COMMANDS
# ========================================================================
def join_lines_range(y1: int, y2: int, trim_spaces: bool = True):
    lo = clamp(0, get_max_y(), min(y1, y2))
    hi = clamp(0, get_max_y(), max(y1, y2))
    if hi == lo:
        hi = min(get_max_y(), lo + 1)
    if hi <= lo:
        return

    push_undo()
    N10X.Editor.BeginTextUpdate()
    try:
        acc = get_line(lo)
        join_col = len(acc)
        for y in range(lo + 1, hi + 1):
            nxt = get_line(y)
            if trim_spaces:
                nxt_stripped = nxt.lstrip(" \t")
                acc_r = acc.rstrip(" \t") if False else acc
                join_col = len(acc_r)
                if nxt_stripped == "":
                    acc = acc_r
                elif acc_r == "" or acc_r.endswith((" ", "\t")):
                    acc = acc_r + nxt_stripped
                else:
                    # Neovim default: nojoinspaces (always single space)
                    acc = acc_r + " " + nxt_stripped
            else:
                join_col = len(acc)
                acc = acc + nxt
        N10X.Editor.SetTextRange(lo, hi, acc)
        g_Marks.record_change((join_col, lo))
        set_cursor(join_col, lo)
    finally:
        N10X.Editor.EndTextUpdate()
        pop_undo()


def open_file_under_cursor():
    cx, cy = get_cursor()
    ln = get_line(cy)
    if not ln:
        return
    # Match path-like token including optional :line[:col]
    for m in re.finditer(r"[A-Za-z0-9_./\\:~-]+", ln):
        if m.start() <= cx < m.end() or m.start() > cx:
            raw = m.group(0).strip(".,;:'\"")
            break
    else:
        return

    target_line = None
    # Strip trailing :line[:col] (without breaking C:\ drive letter)
    m_line = re.match(r"^((?:[A-Za-z]:)?[^:]+):(\d+)(?::\d+)?$", raw)
    if m_line:
        raw = m_line.group(1)
        target_line = max(0, int(m_line.group(2)) - 1)

    candidates = [raw]
    cur_file = N10X.Editor.GetCurrentFilename()
    if cur_file:
        candidates.append(os.path.normpath(os.path.join(os.path.dirname(cur_file), raw)))
    ws = N10X.Editor.GetWorkspaceFilename()
    if ws:
        candidates.append(os.path.normpath(os.path.join(os.path.dirname(ws), raw)))

    resolved = None
    for c in candidates:
        if os.path.isfile(c):
            resolved = c
            break
    if resolved is None:
        base_low = os.path.basename(raw).lower()
        for wf in (N10X.Editor.GetWorkspaceFiles() or []):
            if wf.lower().endswith(raw.replace("/", "\\").lower()) or os.path.basename(wf).lower() == base_low:
                resolved = wf
                break

    if resolved:
        g_Marks.record_jump()
        cpos = (0, target_line) if target_line is not None else (-1, -1)
        N10X.Editor.OpenFile(resolved, (-1, -1), cpos)
        g_Marks.on_file_switched()
    else:
        g_Cmdline.result = f"E447: Can't find file \"{raw}\" in path"


def handle_window_cmd(ch: str, count: int = 1):
    if ch in ("h", "Left"):
        N10X.Editor.ExecuteCommand("MovePanelFocusLeft")
    elif ch in ("l", "Right"):
        N10X.Editor.ExecuteCommand("MovePanelFocusRight")
    elif ch in ("j", "Down"):
        N10X.Editor.ExecuteCommand("MovePanelFocusDown")
    elif ch in ("k", "Up"):
        N10X.Editor.ExecuteCommand("MovePanelFocusUp")
    elif ch == "H":
        N10X.Editor.ExecuteCommand("MovePanelLeft")
    elif ch == "L":
        N10X.Editor.ExecuteCommand("MovePanelRight")
    elif ch == "J":
        N10X.Editor.ExecuteCommand("MovePanelDown")
    elif ch == "K":
        N10X.Editor.ExecuteCommand("MovePanelUp")
    elif ch in ("w", "\x17"):
        pos = N10X.Editor.GetCurrentPanelGridPos()
        cols = N10X.Editor.GetColumnCount()
        if pos and cols > 1:
            if pos[0] + 1 < cols:
                N10X.Editor.ExecuteCommand("MovePanelFocusRight")
            else:
                for _ in range(cols - 1):
                    N10X.Editor.ExecuteCommand("MovePanelFocusLeft")
        else:
            N10X.Editor.ExecuteCommand("MovePanelFocusRight")
    elif ch in ("s", "n"):
        cx, cy = get_cursor()
        N10X.Editor.ExecuteCommand("DuplicatePanel")
        N10X.Editor.ExecuteCommand("MovePanelDown")
        if ch == "n":
            N10X.Editor.ExecuteCommand("NewTextFile")
        else:
            set_cursor(cx, cy)
    elif ch == "v":
        cx, cy = get_cursor()
        N10X.Editor.ExecuteCommand("DuplicatePanelRight")
        set_cursor(cx, cy)
    elif ch in ("c", "q"):
        N10X.Editor.ExecuteCommand("CloseFile")
    elif ch == "o":
        N10X.Editor.SetColumnCount(1)
    elif ch == "=":
        cols = N10X.Editor.GetColumnCount()
        if cols > 1:
            total = sum(N10X.Editor.GetColumnWidth(i) for i in range(cols))
            each = max(100, total // cols)
            for i in range(cols):
                N10X.Editor.SetColumnWidth(i, each)
    elif ch in (">", "<"):
        pos = N10X.Editor.GetCurrentPanelGridPos()
        cols = N10X.Editor.GetColumnCount()
        if pos and cols > 1:
            col = pos[0]
            other = 1 if col == 0 else col - 1
            delta = 40 * max(1, count) * (1 if ch == ">" else -1)
            w_cur = N10X.Editor.GetColumnWidth(col)
            w_oth = N10X.Editor.GetColumnWidth(other)
            if w_cur + delta >= 100 and w_oth - delta >= 100:
                N10X.Editor.SetColumnWidth(col, w_cur + delta)
                N10X.Editor.SetColumnWidth(other, w_oth - delta)
    elif ch == "d":
        show_line_diagnostic()


def jump_diagnostic(forward: bool = True, extreme: bool = False):
    _, cy = get_cursor()
    cx, _ = get_cursor()
    results_holder: list[list] = []

    def _on_done(items):
        results_holder.append(list(items or []))

    try:
        N10X.Editor.GetErrorsAndWarnings(_on_done)
    except Exception:
        pass

    if results_holder and results_holder[0]:
        diags = sorted(results_holder[0], key=lambda d: (d[1], d[2]))
        if extreme:
            chosen = diags[-1] if forward else diags[0]
        elif forward:
            chosen = next((d for d in diags if (d[1], d[2]) > (cy, cx)), diags[0])
        else:
            prevs = [d for d in diags if (d[1], d[2]) < (cy, cx)]
            chosen = prevs[-1] if prevs else diags[-1]
        g_Marks.record_jump()
        set_cursor(chosen[2], chosen[1])
        g_Cmdline.result = f"[{chosen[0]}] {chosen[3]}"
    else:
        cmd = "GotoNextBuildWarningOrError" if forward else "GotoPrevBuildWarningOrError"
        N10X.Editor.ExecuteCommand(cmd)


def show_line_diagnostic():
    _, cy = get_cursor()
    results_holder: list[list] = []
    try:
        N10X.Editor.GetErrorsAndWarnings(lambda items: results_holder.append(list(items or [])))
    except Exception:
        pass
    if results_holder and results_holder[0]:
        for lvl, li, ci, desc in results_holder[0]:
            if li == cy:
                g_Cmdline.result = f"[{lvl}] {desc}"
                return
    g_Cmdline.result = "No diagnostics on current line"


# ========================================================================
# MOTION TO SPAN CONVERTER (Handles inclusive, exclusive, linewise, forced)
# ========================================================================
def motion_to_span(
    origin: tuple[int, int],
    mres: MotionResult,
    motion_force: str | None = None,
) -> Span:
    dest = mres.op_override_end if mres.op_override_end is not None else mres.pos
    linewise = mres.linewise
    inclusive = mres.inclusive

    if motion_force == "V":
        linewise = True
    elif motion_force == "v":
        if linewise:
            linewise = False
            inclusive = False
        else:
            inclusive = not inclusive

    if linewise:
        y1, y2 = min(origin[1], dest[1]), max(origin[1], dest[1])
        return Span((0, y1), (get_line_len(y2), y2), RegType.LINEWISE)

    if pos_le(origin, dest):
        s, e = origin, dest
        if inclusive:
            ln_len = get_line_len(e[1])
            if e[0] < ln_len:
                e = (e[0] + 1, e[1])
            elif e[1] < get_max_y() and mres.op_override_end is None and False:
                e = (0, e[1] + 1)
    else:
        # Backward motion: e.g. 'db', 'dF(', 'd0':
        # Exclusive backward motion stops at `origin` (does NOT include char at origin)!
        # Inclusive backward motion (like 'ge' or backward '%') DOES include char at origin!
        s, e = dest, origin
        if inclusive:
            ln_len = get_line_len(e[1])
            if e[0] < ln_len:
                e = (e[0] + 1, e[1])

    return Span(s, e, RegType.CHARWISE)


def _check_ctrl_o_return():
    global g_Mode
    if g_Insert.ctrl_o_one_shot and g_Mode == Mode.NORMAL and g_Pending.display_str() == "":
        g_Insert.ctrl_o_one_shot = False
        g_Mode = Mode.INSERT
        g_Insert.active = True
        cx, cy = get_cursor()
        set_cursor(cx, cy, allow_past_eol=True, update_curswant=False)


# ========================================================================
# NORMAL & OPERATOR-PENDING GRAMMAR EXECUTION
# ========================================================================
# Rolling buffer of events for the command currently being formed
g_CurrentCmdEvents: list[tuple[str, object]] = []


def _mark_command_mutated(entered_insert: bool = False):
    """Commit or continue change capture for '.' repeat."""
    if g_Recorder.replaying_dot:
        return
    if entered_insert:
        g_Recorder.recording_change = True
        g_Recorder.current_change_events = list(g_CurrentCmdEvents)
    else:
        if g_CurrentCmdEvents:
            g_Recorder.last_change_events = list(g_CurrentCmdEvents)
        g_Recorder.recording_change = False
        g_Recorder.current_change_events = []


def replay_dot(override_count: int | None = None):
    events = list(g_Recorder.last_change_events)
    if not events:
        return

    # Neovim numbered-register walk: "1p -> . -> "2p -> . -> "3p ...
    if (
        override_count is None
        and len(events) == 3
        and events[0] == ("char", '"')
        and events[1][0] == "char"
        and str(events[1][1]) in "12345678"
        and events[2][0] == "char"
        and str(events[2][1]) in ("p", "P")
    ):
        nxt_num = str(int(str(events[1][1])) + 1)
        events[1] = ("char", nxt_num)
        g_Recorder.last_change_events = list(events)

    if override_count is not None:
        # Strip leading count digits (preserving optional leading register '"x')
        idx = 0
        prefix_evs: list[tuple[str, object]] = []
        if len(events) >= 2 and events[0] == ("char", '"'):
            prefix_evs = events[:2]
            idx = 2
        while idx < len(events) and events[idx][0] == "char" and str(events[idx][1]).isdigit():
            if idx == len(prefix_evs) and str(events[idx][1]) == "0":
                break
            idx += 1
        count_evs = [("char", d) for d in str(override_count)]
        events = prefix_evs + count_evs + events[idx:]
        g_Recorder.last_change_events = list(events)

    g_Recorder.replaying_dot = True
    push_undo()
    try:
        for kind, payload in events:
            if kind == "char":
                dispatch_char(str(payload), from_replay=True)
            elif kind == "key" and isinstance(payload, Key):
                dispatch_key(payload, from_replay=True)
    finally:
        close_all_undo_groups()
        g_Recorder.replaying_dot = False


def execute_macro(reg: str, count: int = 1):
    if g_Recorder.macro_depth >= RepeatAndMacroManager.MAX_MACRO_DEPTH:
        g_Cmdline.result = "Max macro recursion depth reached"
        return

    target = reg
    if target == "@":
        target = g_Recorder.last_executed_reg
    if not target:
        g_Cmdline.result = "E748: No previously used register"
        return

    low = target.lower()
    g_Recorder.last_executed_reg = low

    g_Recorder.macro_depth += 1
    push_undo()
    try:
        for _ in range(max(1, count)):
            if low in g_Recorder.macro_events:
                evs = list(g_Recorder.macro_events[low])
                for kind, payload in evs:
                    if kind == "char":
                        dispatch_char(str(payload), from_replay=True)
                    elif kind == "key" and isinstance(payload, Key):
                        dispatch_key(payload, from_replay=True)
            else:
                # Fallback: execute yanked register text as keystrokes (1-to-1 Neovim register==macro!)
                reg_entry = g_Registers.read(low, alternate_file=g_Marks.alternate_file)
                if not reg_entry.text:
                    break
                feed_macro_string(reg_entry.text)
    finally:
        if g_Mode not in (Mode.INSERT, Mode.REPLACE):
            close_all_undo_groups()
        g_Recorder.macro_depth -= 1


def feed_macro_string(text: str):
    """Execute a raw register string as Vim input events (supports @a on yanked text & :norm)."""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        i += 1
        if ch == "\x1b":
            dispatch_key(Key("Escape"), from_replay=True)
        elif ch in ("\r", "\n"):
            dispatch_key(Key("Enter"), from_replay=True)
        elif ch == "\x08":
            dispatch_key(Key("Backspace"), from_replay=True)
        elif 1 <= ord(ch) <= 26:
            letter = chr(ord("A") + ord(ch) - 1)
            dispatch_key(Key(letter, control=True), from_replay=True)
        else:
            dispatch_char(ch, from_replay=True)


def _apply_motion_result(mres: MotionResult):
    if not mres.valid:
        g_Pending.reset()
        g_CurrentCmdEvents.clear()
        return

    op = g_Pending.operator
    reg = g_Pending.reg
    mforce = g_Pending.motion_force

    if op is None:
        if mres.is_jump:
            g_Marks.record_jump()
        set_cursor(
            mres.pos[0],
            mres.pos[1],
            update_curswant=(not mres.preserve_curswant),
            curswant_eol=mres.curswant_eol,
        )
        g_Pending.reset()
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    # Operator-pending motion!
    origin = get_cursor()
    if mforce == "\x16":
        # Forced blockwise operator (e.g. d<C-v>j)
        txt, bw = extract_block_text(origin, mres.pos)
        if op == "y":
            g_Registers.write(reg, txt, RegType.BLOCKWISE, is_yank=True, block_width=bw)
            set_cursor(min(origin[0], mres.pos[0]), min(origin[1], mres.pos[1]))
            g_Pending.reset()
            g_CurrentCmdEvents.clear()
        else:
            y1, y2 = min(origin[1], mres.pos[1]), max(origin[1], mres.pos[1])
            x1, x2 = min(origin[0], mres.pos[0]), max(origin[0], mres.pos[0])
            push_undo()
            for y in range(y1, y2 + 1):
                ln = get_line(y)
                N10X.Editor.SetLine(y, ln[:x1] + ln[x2 + 1 :])
            g_Registers.write(reg, txt, RegType.BLOCKWISE, is_delete=True, block_width=bw)
            set_cursor(x1, y1, allow_past_eol=(op == "c"))
            g_Pending.reset()
            if op == "c":
                enter_insert_mode(
                    already_pushed_undo=True,
                    block_edit={"y1": y1, "y2": y2, "col": x1, "mode": "c", "dollar": False},
                )
                _mark_command_mutated(entered_insert=True)
            else:
                pop_undo()
                _mark_command_mutated(entered_insert=False)
                g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    span = motion_to_span(origin, mres, motion_force=mforce)
    g_Pending.reset()
    entered_ins = apply_operator_span(
        op,
        span,
        reg=reg,
        count=1 if op not in (">", "<") else 1,
        enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
    )
    if op != "y":
        _mark_command_mutated(entered_insert=entered_ins)
    if not entered_ins:
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()


def _apply_linewise_doubled_operator(op: str):
    count = g_Pending.effective_count()
    reg = g_Pending.reg
    _, cy = get_cursor()
    end_y = min(get_max_y(), cy + count - 1)
    span = Span((0, cy), (get_line_len(end_y), end_y), RegType.LINEWISE)
    g_Pending.reset()
    entered_ins = apply_operator_span(
        op,
        span,
        reg=reg,
        count=1,
        enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
    )
    if op != "y":
        _mark_command_mutated(entered_insert=entered_ins)
    if not entered_ins:
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()


def handle_normal_char(ch: str):
    p = g_Pending

    # 1. Awaiting register name after '"'
    if p.awaiting_reg:
        p.awaiting_reg = False
        if ch == "=":
            # Expression register '"={expr}<CR>'!
            p.reg = "="
            saved_pending = PendingState()
            saved_pending.reg = "="
            saved_pending.count1 = p.count1
            saved_pending.operator = p.operator
            enter_commandline_mode("=", for_operator=saved_pending, return_mode=Mode.NORMAL)
            return
        p.reg = ch
        return

    # 2. Multi-key prefix resolutions ('f','F','t','T', 'r', 'm', "'", '`', 'q', '@', 'Z', '\x17' (<C-w>), 'z', 'g', '[', ']', 'i', 'a')
    if p.prefix in ("f", "F", "t", "T"):
        kind = p.prefix
        p.prefix = ""
        mres = motion_char_find(get_cursor(), kind, ch, p.effective_count(), record=True)
        _apply_motion_result(mres)
        return

    if p.prefix == "r":
        p.prefix = ""
        cnt = p.effective_count()
        cx, cy = get_cursor()
        ln = get_line(cy)
        if cx + cnt <= len(ln):
            push_undo()
            try:
                N10X.Editor.SetLine(cy, ln[:cx] + (ch * cnt) + ln[cx + cnt :])
                dest_x = cx + cnt - 1
                g_Marks.record_change((cx, cy), (dest_x, cy))
                set_cursor(dest_x, cy)
            finally:
                pop_undo()
            _mark_command_mutated(entered_insert=False)
        p.reset()
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if p.prefix == "m":
        p.prefix = ""
        g_Marks.set_mark(ch)
        p.reset()
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if p.prefix in ("'", "`"):
        is_linewise = p.prefix == "'"
        p.prefix = ""
        mk = g_Marks.get_mark(ch)
        if mk is None:
            g_Cmdline.result = "E20: Mark not set"
            p.reset()
            g_CurrentCmdEvents.clear()
            return
        mf, mx, my = mk
        cur_f = g_Marks._cur_file()
        if mf != cur_f and mf != "__unnamed__" and p.operator is None:
            g_Marks.record_jump()
            N10X.Editor.OpenFile(mf)
            g_Marks.on_file_switched()
            dest_x = first_non_blank(my) if is_linewise else mx
            set_cursor(dest_x, my)
            p.reset()
            g_CurrentCmdEvents.clear()
            return
        dest_x = first_non_blank(my) if is_linewise else mx
        _apply_motion_result(MotionResult((dest_x, my), inclusive=False, linewise=is_linewise, is_jump=True))
        return

    if p.prefix == "q":
        p.prefix = ""
        if ch.isalnum():
            low = ch.lower()
            g_Recorder.recording_reg = low
            g_Recorder.recording_append = ch.isupper()
            g_Recorder.current_macro_buf = list(g_Recorder.macro_events.get(low, [])) if ch.isupper() else []
        p.reset()
        g_CurrentCmdEvents.clear()
        return

    if p.prefix == "@":
        p.prefix = ""
        cnt = p.effective_count()
        p.reset()
        g_CurrentCmdEvents.clear()
        execute_macro(ch, cnt)
        _check_ctrl_o_return()
        return

    if p.prefix == "Z":
        p.prefix = ""
        p.reset()
        g_CurrentCmdEvents.clear()
        if ch == "Z":
            if N10X.Editor.IsModified():
                N10X.Editor.SaveFile()
            N10X.Editor.ExecuteCommand("CloseFile")
        elif ch == "Q":
            N10X.Editor.DiscardUnsavedChanges()
            N10X.Editor.ExecuteCommand("CloseFile")
        return

    if p.prefix == "\x17":  # <C-w>
        p.prefix = ""
        cnt = p.effective_count()
        p.reset()
        g_CurrentCmdEvents.clear()
        handle_window_cmd(ch, cnt)
        return

    if p.prefix == "z":
        p.prefix = ""
        _, cy = get_cursor()
        cx, _ = get_cursor()
        if ch in ("t", "\r", "\n"):
            _mark_explicit_scroll()
            N10X.Editor.SetScrollLine(max(0, cy - 1))
            if ch != "t":
                set_cursor(first_non_blank(cy), cy)
        elif ch in ("z", "."):
            _mark_explicit_scroll()
            N10X.Editor.CenterViewAtLinePos(cy)
            if ch == ".":
                set_cursor(first_non_blank(cy), cy)
        elif ch in ("b", "-"):
            _mark_explicit_scroll()
            vis = N10X.Editor.GetVisibleLineCount()
            N10X.Editor.SetScrollLine(max(0, cy - vis + 2))
            if ch == "-":
                set_cursor(first_non_blank(cy), cy)
        elif ch == "c":
            N10X.Editor.ExecuteCommand("CollapseRegion")
        elif ch == "o":
            N10X._vim_folding_cmd = True
            try:
                N10X.Editor.ExecuteCommand("ExpandRegion")
            finally:
                N10X._vim_folding_cmd = False
        elif ch == "a":
            N10X.Editor.ExecuteCommand("ToggleCollapseExpandRegion")
        elif ch == "R":
            N10X.Editor.ExecuteCommand("ExpandAllRegions")
        elif ch == "M":
            N10X.Editor.ExecuteCommand("CollapseAllRegions")
        p.reset()
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if p.prefix in ("i", "a") and p.operator is not None:
        around = p.prefix == "a"
        p.prefix = ""
        cnt = p.effective_count()
        op = p.operator
        reg = p.reg
        span = resolve_text_object(get_cursor(), around=around, obj_ch=ch, count=cnt)
        p.reset()
        if span is not None:
            entered_ins = apply_operator_span(
                op,
                span,
                reg=reg,
                count=1,
                enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
            )
            if op != "y":
                _mark_command_mutated(entered_insert=entered_ins)
            if not entered_ins:
                g_CurrentCmdEvents.clear()
                _check_ctrl_o_return()
        else:
            g_CurrentCmdEvents.clear()
        return

    if p.prefix in ("[", "]"):
        br = p.prefix
        p.prefix = ""
        fwd = br == "]"
        cnt = p.effective_count()
        cx, cy = get_cursor()

        if ch == br or (br == "[" and ch == "]") or (br == "]" and ch == "["):
            # [[, ]], [], ][ -> jump to top-level '{' or '}' at column 0
            target_ch = "{" if ch == br else "}"
            y = cy
            for _ in range(cnt):
                step = 1 if fwd else -1
                ny = y + step
                while 0 <= ny <= get_max_y():
                    if get_line(ny).startswith(target_ch):
                        y = ny
                        break
                    ny += step
                else:
                    y = get_max_y() if fwd else 0
            _apply_motion_result(MotionResult((0, y), inclusive=False, is_jump=True))
            return
        if ch in ("{", "}"):
            hit = find_unmatched_enclosing((cx, cy), "{", "}", forward=fwd, count=cnt)
            if hit:
                _apply_motion_result(MotionResult(hit, inclusive=True, is_jump=True))
            else:
                p.reset()
                g_CurrentCmdEvents.clear()
            return
        if ch in ("(", ")"):
            hit = find_unmatched_enclosing((cx, cy), "(", ")", forward=fwd, count=cnt)
            if hit:
                _apply_motion_result(MotionResult(hit, inclusive=True, is_jump=True))
            else:
                p.reset()
                g_CurrentCmdEvents.clear()
            return
        if ch == "d":
            p.reset()
            g_CurrentCmdEvents.clear()
            jump_diagnostic(forward=fwd, extreme=False)
            return
        if ch == "D":
            p.reset()
            g_CurrentCmdEvents.clear()
            jump_diagnostic(forward=fwd, extreme=True)
            return
        if ch == "q":
            p.reset()
            g_CurrentCmdEvents.clear()
            N10X.Editor.ExecuteCommand("GotoNextResult" if fwd else "GotoPrevResult")
            return
        if ch == "b":
            p.reset()
            g_CurrentCmdEvents.clear()
            for _ in range(cnt):
                N10X.Editor.ExecuteCommand("NextPanelTab" if fwd else "PrevPanelTab")
            return
        if ch == " ":
            # [<Space> / ]<Space>: insert blank line(s) above/below cursor without moving cursor col!
            push_undo()
            try:
                N10X.Editor.ClearSelection()
                if fwd:
                    N10X.Editor.SetCursorPos((get_line_len(cy), cy))
                    N10X.Editor.InsertText("\n" * cnt)
                    set_cursor(cx, cy)
                else:
                    N10X.Editor.SetCursorPos((0, cy))
                    N10X.Editor.InsertText("\n" * cnt)
                    set_cursor(cx, cy + cnt)
            finally:
                pop_undo()
            _mark_command_mutated(entered_insert=False)
            p.reset()
            g_CurrentCmdEvents.clear()
            return
        if ch in ("p", "P"):
            reg = p.reg
            p.reset()
            execute_paste(after=fwd, reg=reg, count=cnt, match_indent=True)
            _mark_command_mutated(entered_insert=False)
            g_CurrentCmdEvents.clear()
            return
        p.reset()
        g_CurrentCmdEvents.clear()
        return

    if p.prefix in ("gr",):
        p.prefix = ""
        p.reset()
        g_CurrentCmdEvents.clear()
        if ch == "n":
            N10X.Editor.ExecuteCommand("RenameSymbol")
        elif ch in ("r", "i", "t"):
            N10X.Editor.ExecuteCommand("FindSymbolReferences")
        elif ch == "a":
            N10X.Editor.ExecuteCommand("ShowContextMenu")
        return

    if p.prefix == "g":
        p.prefix = ""
        cnt = p.effective_count()
        cx, cy = get_cursor()

        # Check doubled multi-char operators: guu / gugu, gUU / gUgU, g~~ / g~g~, gcc, gqq, gww
        if p.operator in ("gu", "gU", "g~") and ch == p.operator[1]:
            _apply_linewise_doubled_operator(p.operator)
            return

        if ch == "g":
            target_y = (cnt - 1) if p.has_explicit_count() else 0
            dest_x = first_non_blank(target_y) if g_Opts.startofline else cx
            _apply_motion_result(MotionResult((dest_x, clamp(0, get_max_y(), target_y)), linewise=True, is_jump=True))
            return
        if ch == "e":
            _apply_motion_result(motion_ge((cx, cy), cnt, big_word=False))
            return
        if ch == "E":
            _apply_motion_result(motion_ge((cx, cy), cnt, big_word=True))
            return
        if ch == "_":
            ty = min(get_max_y(), cy + cnt - 1)
            ln = get_line(ty).rstrip(" \t")
            _apply_motion_result(MotionResult((max(0, len(ln) - 1), ty), inclusive=True))
            return
        if ch == "0":
            _apply_motion_result(MotionResult((0, cy), inclusive=False))
            return
        if ch == "^":
            _apply_motion_result(MotionResult((first_non_blank(cy), cy), inclusive=False))
            return
        if ch == "$":
            _apply_motion_result(MotionResult((max(0, get_line_len(cy) - 1), cy), inclusive=True, curswant_eol=True))
            return
        if ch == "j":
            _apply_motion_result(MotionResult((cx, min(get_max_y(), cy + cnt)), linewise=False))
            return
        if ch == "k":
            _apply_motion_result(MotionResult((cx, max(0, cy - cnt)), linewise=False))
            return
        if ch in ("u", "U", "~", "c", "q", "w") and p.operator is None:
            p.operator = "g" + ch
            return
        if ch in ("n", "N"):
            fwd = g_Search.forward if ch == "n" else (not g_Search.forward)
            hit = g_Search.search_next((cx, cy), forward=fwd, count=cnt, allow_at_origin=True)
            if hit is None:
                p.reset()
                g_CurrentCmdEvents.clear()
                return
            sx, my, ex_excl = hit
            if p.operator is not None:
                op = p.operator
                reg = p.reg
                p.reset()
                entered_ins = apply_operator_span(
                    op,
                    Span((sx, my), (ex_excl, my), RegType.CHARWISE),
                    reg=reg,
                    enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
                )
                if op != "y":
                    _mark_command_mutated(entered_insert=entered_ins)
                if not entered_ins:
                    g_CurrentCmdEvents.clear()
                return
            else:
                p.reset()
                g_CurrentCmdEvents.clear()
                set_cursor(sx, my)
                enter_visual_mode(Mode.VISUAL)
                set_cursor(max(0, ex_excl - 1), my)
                update_visual_selection()
                return
        if ch in ("*", "#"):
            fwd = ch == "*"
            if g_Search.set_word_search(exact_word=False, forward=fwd):
                hit = g_Search.search_next((cx, cy), forward=fwd, count=cnt)
                if hit:
                    _apply_motion_result(MotionResult((hit[0], hit[1]), inclusive=False, is_jump=True))
                    return
            p.reset()
            g_CurrentCmdEvents.clear()
            return
        if ch == "J":
            p.reset()
            join_lines_range(cy, cy + max(1, cnt - 1) + (1 if cnt == 1 else 0), trim_spaces=False)
            _mark_command_mutated(entered_insert=False)
            g_CurrentCmdEvents.clear()
            return
        if ch in ("p", "P"):
            reg = p.reg
            p.reset()
            execute_paste(after=(ch == "p"), reg=reg, count=cnt, cursor_after=True)
            _mark_command_mutated(entered_insert=False)
            g_CurrentCmdEvents.clear()
            return
        if ch == "i":
            mk = g_Marks.get_mark("^")
            p.reset()
            if mk:
                set_cursor(mk[1], mk[2], allow_past_eol=True)
            enter_insert_mode(repeat_count=cnt)
            _mark_command_mutated(entered_insert=True)
            return
        if ch == "I":
            p.reset()
            set_cursor(0, cy, allow_past_eol=True)
            enter_insert_mode(repeat_count=cnt)
            _mark_command_mutated(entered_insert=True)
            return
        if ch == "v":
            f = g_Marks._cur_file()
            vs = g_Marks.visual_start.get(f)
            ve = g_Marks.visual_end.get(f)
            p.reset()
            g_CurrentCmdEvents.clear()
            if vs and ve:
                set_cursor(vs[0], vs[1])
                enter_visual_mode(g_Marks.last_visual_mode)
                set_cursor(ve[0], ve[1])
                update_visual_selection()
            return
        if ch == "f":
            p.reset()
            g_CurrentCmdEvents.clear()
            open_file_under_cursor()
            return
        if ch in ("d", "D"):
            p.reset()
            g_CurrentCmdEvents.clear()
            g_Marks.record_jump()
            N10X.Editor.ExecuteCommand("GotoSymbolDefinition")
            return
        if ch == "r":
            # Support both Neovim 0.11 'grn'/'grr' AND standalone 'gr' -> references?
            # Wait: in Neovim 0.11 'grr' is references, 'grn' is rename; let's enter 'gr' prefix!
            p.prefix = "gr"
            return
        if ch == "O":
            p.reset()
            g_CurrentCmdEvents.clear()
            N10X.Editor.ExecuteCommand("FindFunction")
            return
        if ch == "t":
            has_cnt = p.has_explicit_count()
            p.reset()
            g_CurrentCmdEvents.clear()
            if has_cnt:
                N10X.Editor.SetFocusedTab(cnt)
            else:
                N10X.Editor.ExecuteCommand("NextPanelTab")
            return
        if ch == "T":
            p.reset()
            g_CurrentCmdEvents.clear()
            for _ in range(cnt):
                N10X.Editor.ExecuteCommand("PrevPanelTab")
            return
        if ch == ";":
            p.reset()
            g_CurrentCmdEvents.clear()
            g_Marks.change_nav(-cnt)
            return
        if ch == ",":
            p.reset()
            g_CurrentCmdEvents.clear()
            g_Marks.change_nav(cnt)
            return
        if ch == "a":
            p.reset()
            g_CurrentCmdEvents.clear()
            ln = get_line(cy)
            if cx < len(ln):
                c_val = ord(ln[cx])
                g_Cmdline.result = f"<{ln[cx]}> {c_val}, Hex {c_val:02x}, Oct {c_val:03o}"
            else:
                g_Cmdline.result = "NUL"
            return
        p.reset()
        g_CurrentCmdEvents.clear()
        return

    # 3. Count accumulation (note: '0' with no active count is start-of-line motion!)
    if ch.isdigit():
        if p.operator is None:
            if ch != "0" or p.count1 != "":
                p.count1 += ch
                return
        else:
            if ch != "0" or p.count2 != "":
                p.count2 += ch
                return

    # 4. Register prefix '"' (only before operator or count2)
    if ch == '"' and p.operator is None:
        p.awaiting_reg = True
        return

    # 5. Operator-Pending specific tokens: doubled operators, motion forcing (v/V), text-object prefixes (i/a)
    if p.operator is not None:
        op = p.operator
        if (
            (ch == op)
            or (op in ("gu", "gU", "g~") and ch == op[1])
            or (op == "gc" and ch == "c")
            or (op == "gq" and ch == "q")
            or (op == "gw" and ch == "w")
        ):
            _apply_linewise_doubled_operator(op)
            return
        if ch in ("v", "V") and p.motion_force is None:
            p.motion_force = ch
            return
        if ch in ("i", "a"):
            p.prefix = ch
            return

    # 6. Multi-char prefix starters
    if ch in ("f", "F", "t", "T", "'", "`", "g", "[", "]"):
        p.prefix = ch
        return

    if p.operator is None and ch in ("m", "z", "Z", "@"):
        p.prefix = ch
        return

    if p.operator is None and ch == "q":
        if g_Recorder.recording_reg != "":
            # Stop macro recording! Trim trailing 'q' events recorded by interceptor
            reg_done = g_Recorder.recording_reg
            g_Recorder.recording_reg = ""
            buf = g_Recorder.current_macro_buf
            while buf and (
                (buf[-1][0] == "char" and buf[-1][1] == "q")
                or (buf[-1][0] == "key" and isinstance(buf[-1][1], Key) and buf[-1][1].key.upper() == "Q")
            ):
                buf.pop()
            g_Recorder.macro_events[reg_done] = list(buf)
            g_Recorder.last_recorded_reg = reg_done
            g_Registers.named[reg_done] = RegisterEntry(g_Recorder.events_to_string(buf), RegType.CHARWISE)
            p.reset()
            g_CurrentCmdEvents.clear()
            return
        else:
            p.prefix = "q"
            return

    # 7. Operators (when not already in operator-pending)
    if p.operator is None and ch in ("d", "c", "y", ">", "<", "="):
        p.operator = ch
        return

    # 8. Pure Motions (work identically in Normal AND Operator-Pending!)
    cx, cy = get_cursor()
    cnt = p.effective_count()

    if ch == "h":
        _apply_motion_result(MotionResult((max(0, cx - cnt), cy), inclusive=False))
        return
    if ch in ("l", " "):
        max_x = get_line_len(cy) if p.operator is not None else max(0, get_line_len(cy) - 1)
        _apply_motion_result(MotionResult((min(max_x, cx + cnt), cy), inclusive=False))
        return
    if ch == "j":
        ty = min(get_max_y(), cy + cnt)
        tx = first_non_blank(ty) if g_Opts.startofline else clamp(0, max(0, get_line_len(ty) - 1), g_Curswant)
        _apply_motion_result(MotionResult((tx, ty), linewise=True, preserve_curswant=(not g_Opts.startofline)))
        return
    if ch == "k":
        ty = max(0, cy - cnt)
        tx = first_non_blank(ty) if g_Opts.startofline else clamp(0, max(0, get_line_len(ty) - 1), g_Curswant)
        _apply_motion_result(MotionResult((tx, ty), linewise=True, preserve_curswant=(not g_Opts.startofline)))
        return
    if ch == "+":
        ty = min(get_max_y(), cy + cnt)
        _apply_motion_result(MotionResult((first_non_blank(ty), ty), linewise=True))
        return
    if ch == "-":
        ty = max(0, cy - cnt)
        _apply_motion_result(MotionResult((first_non_blank(ty), ty), linewise=True))
        return
    if ch == "0":
        _apply_motion_result(MotionResult((0, cy), inclusive=False))
        return
    if ch == "^":
        _apply_motion_result(MotionResult((first_non_blank(cy), cy), inclusive=False))
        return
    if ch == "_":
        ty = min(get_max_y(), cy + cnt - 1)
        _apply_motion_result(MotionResult((first_non_blank(ty), ty), linewise=(cnt > 1 or p.operator is not None)))
        return
    if ch == "$":
        ty = min(get_max_y(), cy + cnt - 1)
        ex = max(0, get_line_len(ty) - 1)
        _apply_motion_result(MotionResult((ex, ty), inclusive=True, curswant_eol=True))
        return
    if ch == "|":
        col = clamp(0, max(0, get_line_len(cy) - 1), cnt - 1)
        _apply_motion_result(MotionResult((col, cy), inclusive=False))
        return
    if ch == "w":
        _apply_motion_result(motion_w((cx, cy), cnt, big_word=False, for_operator=p.operator))
        return
    if ch == "W":
        _apply_motion_result(motion_w((cx, cy), cnt, big_word=True, for_operator=p.operator))
        return
    if ch == "b":
        _apply_motion_result(motion_b((cx, cy), cnt, big_word=False))
        return
    if ch == "B":
        _apply_motion_result(motion_b((cx, cy), cnt, big_word=True))
        return
    if ch == "e":
        _apply_motion_result(motion_e((cx, cy), cnt, big_word=False))
        return
    if ch == "E":
        _apply_motion_result(motion_e((cx, cy), cnt, big_word=True))
        return
    if ch in (";", ","):
        if g_LastCharFind is None:
            p.reset()
            g_CurrentCmdEvents.clear()
            return
        k0, target_c = g_LastCharFind
        rev_map = {"f": "F", "F": "f", "t": "T", "T": "t"}
        eff_kind = k0 if ch == ";" else rev_map[k0]
        _apply_motion_result(motion_char_find((cx, cy), eff_kind, target_c, cnt, record=False))
        return
    if ch == "{":
        _apply_motion_result(motion_paragraph((cx, cy), -1, cnt))
        return
    if ch == "}":
        _apply_motion_result(motion_paragraph((cx, cy), 1, cnt))
        return
    if ch == "(":
        _apply_motion_result(motion_sentence((cx, cy), -1, cnt))
        return
    if ch == ")":
        _apply_motion_result(motion_sentence((cx, cy), 1, cnt))
        return
    if ch == "%":
        if p.has_explicit_count():
            pct = clamp(1, 100, cnt)
            ty = int(((get_line_count() * pct) + 99) // 100) - 1
            ty = clamp(0, get_max_y(), ty)
            tx = first_non_blank(ty) if g_Opts.startofline else cx
            _apply_motion_result(MotionResult((tx, ty), linewise=True, is_jump=True))
        else:
            hit = find_matching_bracket_pos((cx, cy))
            if hit:
                _apply_motion_result(MotionResult(hit, inclusive=True, is_jump=True))
            else:
                p.reset()
                g_CurrentCmdEvents.clear()
        return
    if ch == "G":
        ty = clamp(0, get_max_y(), cnt - 1) if p.has_explicit_count() else get_max_y()
        tx = first_non_blank(ty) if g_Opts.startofline else clamp(0, max(0, get_line_len(ty) - 1), g_Curswant)
        _apply_motion_result(MotionResult((tx, ty), linewise=True, preserve_curswant=(not g_Opts.startofline), is_jump=True))
        return
    if ch == "H":
        top = N10X.Editor.GetScrollLine()
        ty = clamp(0, get_max_y(), top + cnt - 1)
        tx = first_non_blank(ty) if g_Opts.startofline else cx
        _apply_motion_result(MotionResult((tx, ty), linewise=True, is_jump=True))
        return
    if ch == "M":
        top = N10X.Editor.GetScrollLine()
        vis = N10X.Editor.GetVisibleLineCount()
        ty = clamp(0, get_max_y(), top + vis // 2)
        tx = first_non_blank(ty) if g_Opts.startofline else cx
        _apply_motion_result(MotionResult((tx, ty), linewise=True, is_jump=True))
        return
    if ch == "L":
        top = N10X.Editor.GetScrollLine()
        vis = N10X.Editor.GetVisibleLineCount()
        ty = clamp(0, get_max_y(), top + vis - 1 - cnt)
        tx = first_non_blank(ty) if g_Opts.startofline else cx
        _apply_motion_result(MotionResult((tx, ty), linewise=True, is_jump=True))
        return
    if ch in ("*", "#"):
        fwd = ch == "*"
        if g_Search.set_word_search(exact_word=True, forward=fwd):
            hit = g_Search.search_next((cx, cy), forward=fwd, count=cnt)
            if hit:
                g_Search.sync_10x_highlight(g_Search.pattern, fwd)
                _apply_motion_result(MotionResult((hit[0], hit[1]), inclusive=False, is_jump=True))
                return
        p.reset()
        g_CurrentCmdEvents.clear()
        return
    if ch in ("n", "N"):
        if g_Search.pattern:
            fwd = g_Search.forward if ch == "n" else (not g_Search.forward)
            hit = g_Search.search_next((cx, cy), forward=fwd, count=cnt)
            if hit:
                _apply_motion_result(MotionResult((hit[0], hit[1]), inclusive=False, is_jump=True))
                return
            else:
                g_Cmdline.result = f"E486: Pattern not found: {g_Search.pattern}"
        p.reset()
        g_CurrentCmdEvents.clear()
        return
    if ch in ("/", "?"):
        g_Marks.last_jump_pos = (cx, cy)
        if g_Opts.use_10x_find_panel and p.operator is None:
            p.reset()
            g_CurrentCmdEvents.clear()
            N10X.Editor.ExecuteCommand("FindInFile")
        else:
            saved_op = None
            if p.operator is not None:
                saved_op = PendingState()
                saved_op.reg = p.reg
                saved_op.count1 = p.count1
                saved_op.operator = p.operator
                saved_op.motion_force = p.motion_force
                saved_op.count2 = p.count2
            p.reset()
            enter_commandline_mode(ch, for_operator=saved_op, return_mode=Mode.NORMAL)
        return

    # If we were in Operator-Pending and got an unrecognized motion, abort cleanly like Neovim
    if p.operator is not None:
        p.reset()
        g_CurrentCmdEvents.clear()
        return

    # 9. Standalone Normal-Mode Commands
    reg = p.reg

    if ch == ".":
        override = cnt if p.has_explicit_count() else None
        p.reset()
        g_CurrentCmdEvents.clear()
        replay_dot(override_count=override)
        _check_ctrl_o_return()
        return

    if ch == "Q":
        # Neovim 0.9+ default: replay last recorded register!
        p.reset()
        g_CurrentCmdEvents.clear()
        if g_Recorder.last_recorded_reg:
            execute_macro(g_Recorder.last_recorded_reg, cnt)
        else:
            g_Cmdline.result = "E748: No previously recorded register"
        return

    if ch == "i":
        p.reset()
        enter_insert_mode(repeat_count=cnt)
        _mark_command_mutated(entered_insert=True)
        return

    if ch == "I":
        p.reset()
        set_cursor(first_non_blank_insert(cy), cy, allow_past_eol=True)
        enter_insert_mode(repeat_count=cnt)
        _mark_command_mutated(entered_insert=True)
        return

    if ch == "a":
        p.reset()
        ln_len = get_line_len(cy)
        set_cursor(min(ln_len, cx + 1), cy, allow_past_eol=True)
        enter_insert_mode(repeat_count=cnt)
        _mark_command_mutated(entered_insert=True)
        return

    if ch == "A":
        p.reset()
        set_cursor(get_line_len(cy), cy, allow_past_eol=True)
        enter_insert_mode(repeat_count=cnt)
        _mark_command_mutated(entered_insert=True)
        return

    if ch == "o":
        p.reset()
        push_undo()
        N10X.Editor.ExecuteCommand("InsertLineAfter")
        enter_insert_mode(already_pushed_undo=True, repeat_count=cnt)
        _mark_command_mutated(entered_insert=True)
        return

    if ch == "O":
        p.reset()
        push_undo()
        N10X.Editor.ExecuteCommand("InsertLine")
        enter_insert_mode(already_pushed_undo=True, repeat_count=cnt)
        _mark_command_mutated(entered_insert=True)
        return

    if ch == "r":
        p.prefix = "r"
        return

    if ch == "R":
        p.reset()
        enter_insert_mode(replace_mode=True, repeat_count=cnt)
        _mark_command_mutated(entered_insert=True)
        return

    if ch == "x":
        ln_len = get_line_len(cy)
        p.reset()
        if ln_len > 0:
            ex = min(ln_len, cx + cnt)
            apply_operator_span("d", Span((cx, cy), (ex, cy), RegType.CHARWISE), reg=reg)
            _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch == "X":
        p.reset()
        if cx > 0:
            sx = max(0, cx - cnt)
            apply_operator_span("d", Span((sx, cy), (cx, cy), RegType.CHARWISE), reg=reg)
            _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch == "s":
        # Substitute [count] chars cleanly inside ONE undo group!
        ln_len = get_line_len(cy)
        p.reset()
        ex = min(ln_len, cx + cnt)
        entered = apply_operator_span(
            "c",
            Span((cx, cy), (ex, cy), RegType.CHARWISE, empty_insert_pos=(cx, cy)),
            reg=reg,
            enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
        )
        _mark_command_mutated(entered_insert=entered)
        return

    if ch == "S":
        # Neovim 'S' == 'cc' (substitute [count] lines!)
        end_y = min(get_max_y(), cy + cnt - 1)
        p.reset()
        entered = apply_operator_span(
            "c",
            Span((0, cy), (get_line_len(end_y), end_y), RegType.LINEWISE),
            reg=reg,
            enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
        )
        _mark_command_mutated(entered_insert=entered)
        return

    if ch == "D":
        ty = min(get_max_y(), cy + cnt - 1)
        p.reset()
        apply_operator_span("d", Span((cx, cy), (get_line_len(ty), ty), RegType.CHARWISE), reg=reg)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch == "C":
        ty = min(get_max_y(), cy + cnt - 1)
        p.reset()
        entered = apply_operator_span(
            "c",
            Span((cx, cy), (get_line_len(ty), ty), RegType.CHARWISE, empty_insert_pos=(cx, cy)),
            reg=reg,
            enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
        )
        _mark_command_mutated(entered_insert=entered)
        return

    if ch == "Y":
        # Neovim 0.6+ default: 'Y' is 'y$' (yank to end of line)!
        ty = min(get_max_y(), cy + cnt - 1)
        p.reset()
        apply_operator_span("y", Span((cx, cy), (get_line_len(ty), ty), RegType.CHARWISE), reg=reg)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch in ("p", "P"):
        p.reset()
        execute_paste(after=(ch == "p"), reg=reg, count=cnt)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch == "~":
        ln = get_line(cy)
        p.reset()
        if len(ln) > 0:
            ex = min(len(ln), cx + cnt)
            push_undo()
            try:
                N10X.Editor.SetLine(cy, ln[:cx] + ln[cx:ex].swapcase() + ln[ex:])
                g_Marks.record_change((cx, cy), (ex - 1, cy))
                set_cursor(min(len(ln) - 1, ex), cy)
            finally:
                pop_undo()
            _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch == "J":
        p.reset()
        end_y = cy + max(1, cnt - 1)
        join_lines_range(cy, end_y, trim_spaces=True)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch == "u":
        p.reset()
        g_CurrentCmdEvents.clear()
        for _ in range(cnt):
            N10X.Editor.ExecuteCommand("Undo")
            sx, sy = N10X.Editor.GetSelectionStart()
            N10X.Editor.ClearSelection()
            set_cursor(sx, sy)
        _check_ctrl_o_return()
        return

    if ch == "&":
        p.reset()
        if g_Search.last_sub_pat:
            execute_ex_substitute(cy, cy, g_Search.last_sub_pat, g_Search.last_sub_repl, "")
            _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return

    if ch == "v":
        p.reset()
        g_CurrentCmdEvents.clear()
        enter_visual_mode(Mode.VISUAL)
        return

    if ch == "V":
        p.reset()
        g_CurrentCmdEvents.clear()
        enter_visual_mode(Mode.VISUAL_LINE)
        return

    if ch == ":":
        init = f".,.+{cnt - 1}" if p.has_explicit_count() and cnt > 1 else ( "." if p.has_explicit_count() else "" )
        p.reset()
        g_CurrentCmdEvents.clear()
        if g_Opts.use_10x_command_panel:
            N10X.Editor.ExecuteCommand("ShowCommandPanel")
            N10X.Editor.SetCommandPanelText(":" + init)
        else:
            enter_commandline_mode(":", initial_text=init, return_mode=Mode.NORMAL)
        return

    if ch == "K":
        p.reset()
        g_CurrentCmdEvents.clear()
        N10X.Editor.ExecuteCommand("ShowSymbolInfo")
        return

    # Unknown command: reset cleanly
    p.reset()
    g_CurrentCmdEvents.clear()


# ========================================================================
# NORMAL MODE SPECIAL / CONTROL KEYS
# ========================================================================
def _is_esc_key(key: Key) -> bool:
    return key == Key("Escape") or (key.control and not key.shift and not key.alt and key.key in ("[", "OpenBracket", "LeftBracket"))


def handle_normal_key(key: Key) -> tuple[bool, bool]:
    """
    Returns (handled, pass_through_to_10x).
    """
    p = g_Pending
    cx, cy = get_cursor()
    cnt = p.effective_count()

    # Handle <C-w> + control/arrow keys when <C-w> prefix is active
    if p.prefix == "\x17":
        p.prefix = ""
        p.reset()
        g_CurrentCmdEvents.clear()
        if _is_esc_key(key) or key == Key("C", control=True):
            return True, False
        klow = key.key.lower() if len(key.key) == 1 else key.key
        handle_window_cmd(klow, cnt)
        return True, False

    # Handle 'r' + <Enter> (replace char under cursor with newline!)
    if p.prefix == "r" and key.key in ("Enter", "Return") and not key.control and not key.alt:
        p.prefix = ""
        ln = get_line(cy)
        if cx + cnt <= len(ln):
            push_undo()
            try:
                head = ln[:cx]
                tail = ln[cx + cnt :]
                indent_m = re.match(r"^[ \t]*", head)
                indent = indent_m.group(0) if indent_m else ""
                N10X.Editor.SetTextRange(cy, cy, head + "\n" + indent + tail.lstrip(" \t"))
                set_cursor(len(indent), cy + 1)
                g_Marks.record_change((len(indent), cy + 1))
            finally:
                pop_undo()
            _mark_command_mutated(entered_insert=False)
        p.reset()
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return True, False

    if _is_esc_key(key) or key == Key("C", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        g_Cmdline.result = ""
        if N10X.Editor.GetCursorCount() > 1:
            N10X.Editor.ClearMultiCursors()
        if g_Insert.ctrl_o_one_shot:
            g_Insert.ctrl_o_one_shot = False
            enter_normal_mode(pop_insert_undo=True)
        return True, False

    # Suspend Vim bindings toggle
    if key == Key("F12", control=True, shift=True):
        N10X.Editor.RemoveSettingOverride("ReverseFindSelection")
        g_Mode_set_suspended()
        return True, False

    # Operator-pending <C-v>: force blockwise motion!
    if key == Key("V", control=True):
        if p.operator is not None:
            p.motion_force = "\x16"
            return True, False
        p.reset()
        g_CurrentCmdEvents.clear()
        enter_visual_mode(Mode.VISUAL_BLOCK)
        return True, False

    if key == Key("R", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        for _ in range(cnt):
            N10X.Editor.ExecuteCommand("Redo")
            N10X.Editor.ClearSelection()
        _check_ctrl_o_return()
        return True, False

    if key == Key("W", control=True):
        p.prefix = "\x17"
        return True, False

    if key == Key("A", control=True):
        p.reset()
        execute_inc_dec(cnt)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return True, False

    if key == Key("X", control=True):
        p.reset()
        execute_inc_dec(-cnt)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        return True, False

    # Scrolling: <C-d>, <C-u>, <C-f>, <C-b>, <C-e>, <C-y>
    if key == Key("D", control=True):
        half = max(1, N10X.Editor.GetVisibleLineCount() // 2)
        step = cnt if p.has_explicit_count() else half
        p.reset()
        g_CurrentCmdEvents.clear()
        ty = min(get_max_y(), cy + step)
        N10X.Editor.SetScrollLine(min(max(0, get_line_count() - 1), N10X.Editor.GetScrollLine() + step))
        set_cursor(first_non_blank(ty) if g_Opts.startofline else None, ty, update_curswant=False)
        return True, False

    if key == Key("U", control=True):
        half = max(1, N10X.Editor.GetVisibleLineCount() // 2)
        step = cnt if p.has_explicit_count() else half
        p.reset()
        g_CurrentCmdEvents.clear()
        ty = max(0, cy - step)
        N10X.Editor.SetScrollLine(max(0, N10X.Editor.GetScrollLine() - step))
        set_cursor(first_non_blank(ty) if g_Opts.startofline else None, ty, update_curswant=False)
        return True, False

    if key == Key("F", control=True) or key == Key("PageDown"):
        page = max(1, N10X.Editor.GetVisibleLineCount() - 2) * cnt
        p.reset()
        g_CurrentCmdEvents.clear()
        ty = min(get_max_y(), cy + page)
        N10X.Editor.SetScrollLine(min(get_max_y(), N10X.Editor.GetScrollLine() + page))
        set_cursor(first_non_blank(ty) if g_Opts.startofline else None, ty, update_curswant=False)
        return True, False

    if key == Key("B", control=True) or key == Key("PageUp"):
        page = max(1, N10X.Editor.GetVisibleLineCount() - 2) * cnt
        p.reset()
        g_CurrentCmdEvents.clear()
        ty = max(0, cy - page)
        N10X.Editor.SetScrollLine(max(0, N10X.Editor.GetScrollLine() - page))
        set_cursor(first_non_blank(ty) if g_Opts.startofline else None, ty, update_curswant=False)
        return True, False

    if key == Key("E", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        _mark_explicit_scroll()
        new_top = min(get_max_y(), N10X.Editor.GetScrollLine() + cnt)
        N10X.Editor.SetScrollLine(new_top)
        if cy < new_top:
            set_cursor(None, new_top, update_curswant=False, scroll_into_view=False)
        return True, False

    if key == Key("Y", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        _mark_explicit_scroll()
        new_top = max(0, N10X.Editor.GetScrollLine() - cnt)
        N10X.Editor.SetScrollLine(new_top)
        bot = new_top + max(1, N10X.Editor.GetVisibleLineCount()) - 1
        if cy > bot:
            set_cursor(None, bot, update_curswant=False, scroll_into_view=False)
        return True, False

    # Jumplist: <C-o>, <C-i>, <Tab> (strict vanilla Neovim: <Tab> == <C-i>)
    if key == Key("O", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        if not g_Marks.jump_back(cnt):
            N10X.Editor.ExecuteCommand("PrevLocation")
        return True, False

    if key == Key("I", control=True) or (key.key == "Tab" and not key.shift and not key.control and not key.alt):
        p.reset()
        g_CurrentCmdEvents.clear()
        if not g_Marks.jump_forward(cnt):
            N10X.Editor.ExecuteCommand("NextLocation")
        return True, False

    # Alternate file: <C-^> or <C-6>
    if (key.control and key.key in ("6", "^")) or key == Key("6", control=True, shift=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        if g_Marks.alternate_file:
            g_Marks.record_jump()
            N10X.Editor.OpenFile(g_Marks.alternate_file)
            g_Marks.on_file_switched()
        else:
            g_Cmdline.result = "E23: No alternate file"
        return True, False

    # Tag / Definition jump: <C-]>
    if key.control and key.key in ("]", "CloseBracket", "RightBracket"):
        p.reset()
        g_CurrentCmdEvents.clear()
        g_Marks.record_jump()
        N10X.Editor.ExecuteCommand("GotoSymbolDefinition")
        return True, False

    # Clear search highlight & redraw: <C-l>
    if key == Key("L", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        g_Search.clear_highlight()
        g_Cmdline.result = ""
        return True, False

    # File status info: <C-g>
    if key == Key("G", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        fname = N10X.Editor.GetCurrentFilename() or "[No Name]"
        mod = " [+]" if N10X.Editor.IsModified() else ""
        total = get_line_count()
        pct = int(((cy + 1) * 100) / max(1, total))
        g_Cmdline.result = f'"{fname}"{mod} {total} lines --{pct}%-- col {cx + 1}'
        return True, False

    # Enter / Return in Normal mode -> '+' motion (down [count] lines to first non-blank)
    if key.key in ("Enter", "Return") and not key.control and not key.alt:
        if p.prefix == "z":
            handle_normal_char("\r")
            return True, False
        handle_normal_char("+")
        return True, False

    # Backspace / <C-h> in Normal mode -> 'h' (left motion, wrapping lines in Vim!)
    if (key.key == "Backspace" and not key.control and not key.alt) or key == Key("H", control=True):
        # In Vim/Neovim, <BS> moves [count] chars left wrapping across lines!
        nx, ny = cx, cy
        for _ in range(cnt):
            if nx > 0:
                nx -= 1
            elif ny > 0:
                ny -= 1
                nx = max(0, get_line_len(ny) - 1)
        _apply_motion_result(MotionResult((nx, ny), inclusive=False))
        return True, False

    if key == Key("Delete"):
        handle_normal_char("x")
        return True, False

    if key == Key("Left") and not key.control and not key.alt:
        handle_normal_char("h")
        return True, False
    if key == Key("Right") and not key.control and not key.alt:
        handle_normal_char("l")
        return True, False
    if key == Key("Up") and not key.control and not key.alt:
        handle_normal_char("k")
        return True, False
    if key == Key("Down") and not key.control and not key.alt:
        handle_normal_char("j")
        return True, False
    if key == Key("Home") and not key.control and not key.alt:
        handle_normal_char("0")
        return True, False
    if key == Key("End") and not key.control and not key.alt:
        handle_normal_char("$")
        return True, False

    # Pass through non-Vim chords (Alt+..., F1..F12, Mouse) to 10x
    pass_through = (
        (key.control and key.key != "Control")
        or (key.alt and key.key != "Alt")
        or (key.key.startswith("F") and key.key[1:].isdigit())
        or key.key.startswith("Mouse")
    )
    return False, pass_through


def g_Mode_set_suspended():
    global g_Mode
    g_Mode = Mode.SUSPENDED
    update_cursor_and_status()


# ========================================================================
# VISUAL, VISUAL-LINE & VISUAL-BLOCK HANDLERS
# ========================================================================
def _visual_bounds() -> tuple[tuple[int, int], tuple[int, int]]:
    end = g_VisualBlockEnd if g_Mode == Mode.VISUAL_BLOCK else get_cursor()
    return sort_pos(g_VisualAnchor, end)


def _visual_to_span(force_linewise: bool = False) -> Span:
    s, e = _visual_bounds()
    if force_linewise or g_Mode == Mode.VISUAL_LINE:
        return Span((0, s[1]), (get_line_len(e[1]), e[1]), RegType.LINEWISE)
    return Span(s, (min(get_line_len(e[1]), e[0] + 1), e[1]), RegType.CHARWISE)


def _visual_paste(overwrite_unnamed: bool):
    """In Visual mode, 'p' updates unnamed register with replaced text; 'P' (Neovim 0.10+) does NOT!"""
    reg = g_Pending.reg
    cnt = g_Pending.effective_count()
    entry = g_Registers.read(reg, alternate_file=g_Marks.alternate_file)
    s, e = _visual_bounds()
    vmode = g_Mode
    dollar = g_VisualDollar

    push_undo()
    N10X.Editor.BeginTextUpdate()
    try:
        if vmode == Mode.VISUAL_BLOCK:
            old_txt, bw = extract_block_text(s, e, dollar_mode=dollar)
            y1, y2 = s[1], e[1]
            x1, x2 = s[0], e[0]
            for y in range(y1, y2 + 1):
                ln = get_line(y)
                N10X.Editor.SetLine(y, ln[:x1] if dollar else (ln[:x1] + ln[x2 + 1 :]))
            enter_normal_mode(pop_insert_undo=False)
            set_cursor(x1, y1, allow_past_eol=True)
            if entry.regtype == RegType.BLOCKWISE:
                rows = entry.text.split("\n")
                for idx, r in enumerate(rows):
                    ty = y1 + idx
                    if ty <= get_max_y():
                        ln = get_line(ty)
                        if len(ln) < x1:
                            ln += " " * (x1 - len(ln))
                        N10X.Editor.SetLine(ty, ln[:x1] + (r * cnt) + ln[x1:])
            else:
                N10X.Editor.InsertText(entry.text * cnt)
            if overwrite_unnamed:
                g_Registers.write(None, old_txt, RegType.BLOCKWISE, is_delete=True, block_width=bw)
            set_cursor(x1, y1)
        elif vmode == Mode.VISUAL_LINE:
            old_txt = extract_linewise_text(s[1], e[1])
            pasted_lines = entry.text.split("\n") * cnt
            N10X.Editor.SetTextRange(s[1], e[1], "\n".join(pasted_lines))
            enter_normal_mode(pop_insert_undo=False)
            if overwrite_unnamed:
                g_Registers.write(None, old_txt, RegType.LINEWISE, is_delete=True)
            set_cursor(first_non_blank(s[1]), s[1])
        else:
            ex_excl = (min(get_line_len(e[1]), e[0] + 1), e[1])
            old_txt = extract_charwise_text(s, ex_excl)
            delete_charwise_range(s, ex_excl)
            enter_normal_mode(pop_insert_undo=False)
            if entry.regtype == RegType.LINEWISE:
                # Linewise register pasted over charwise visual selection splits onto its own line(s)
                ln = get_line(s[1])
                head, tail = ln[:s[0]], ln[s[0]:]
                mid = entry.text.split("\n") * cnt
                N10X.Editor.SetTextRange(s[1], s[1], "\n".join([head] + mid + [tail]))
                set_cursor(first_non_blank(s[1] + 1), min(get_max_y(), s[1] + 1))
            else:
                N10X.Editor.SetCursorPos(s)
                N10X.Editor.InsertText(entry.text * cnt)
                ex_p, ey_p = N10X.Editor.GetCursorPos()
                set_cursor(max(0, ex_p - 1), ey_p)
            if overwrite_unnamed:
                g_Registers.write(None, old_txt, RegType.CHARWISE, is_delete=True)
        g_Marks.record_change(s)
    finally:
        N10X.Editor.EndTextUpdate()
        pop_undo()


def _visual_inc_dec(delta: int, sequential: bool):
    s, e = _visual_bounds()
    y1, y2 = s[1], e[1]
    x_min = s[0] if g_Mode == Mode.VISUAL_BLOCK else 0
    push_undo()
    N10X.Editor.BeginTextUpdate()
    try:
        step_mult = 1
        last_pos = s
        for y in range(y1, y2 + 1):
            eff_delta = delta * step_mult if sequential else delta
            col_start = x_min if g_Mode == Mode.VISUAL_BLOCK else (s[0] if (g_Mode == Mode.VISUAL and y == y1) else 0)
            res = _increment_number_on_line(y, col_start, eff_delta)
            if res is not None:
                step_mult += 1
                last_pos = res
        enter_normal_mode(pop_insert_undo=False)
        g_Marks.record_change(s, last_pos)
        set_cursor(s[0], s[1])
    finally:
        N10X.Editor.EndTextUpdate()
        pop_undo()


def handle_visual_char(ch: str):
    global g_Mode, g_VisualAnchor, g_VisualDollar
    p = g_Pending
    cx, cy = get_cursor()

    if p.awaiting_reg:
        p.awaiting_reg = False
        p.reg = ch
        return

    # Multi-key prefixes inside Visual mode
    if p.prefix in ("f", "F", "t", "T"):
        kind = p.prefix
        p.prefix = ""
        mres = motion_char_find((cx, cy), kind, ch, p.effective_count(), record=True)
        if mres.valid:
            g_VisualDollar = False
            set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=(g_Mode == Mode.VISUAL_BLOCK))
        p.reset()
        update_visual_selection()
        return

    if p.prefix == "r":
        p.prefix = ""
        s, e = _visual_bounds()
        vmode = g_Mode
        dollar = g_VisualDollar
        p.reset()
        push_undo()
        N10X.Editor.BeginTextUpdate()
        try:
            if vmode == Mode.VISUAL_BLOCK:
                for y in range(s[1], e[1] + 1):
                    ln = get_line(y)
                    if s[0] < len(ln):
                        end_c = len(ln) if dollar else min(len(ln), e[0] + 1)
                        N10X.Editor.SetLine(y, ln[:s[0]] + (ch * (end_c - s[0])) + ln[end_c:])
            elif vmode == Mode.VISUAL_LINE:
                for y in range(s[1], e[1] + 1):
                    ln = get_line(y)
                    N10X.Editor.SetLine(y, ch * len(ln))
            else:
                for y in range(s[1], e[1] + 1):
                    ln = get_line(y)
                    c1 = s[0] if y == s[1] else 0
                    c2 = min(len(ln), e[0] + 1) if y == e[1] else len(ln)
                    if c1 < c2:
                        N10X.Editor.SetLine(y, ln[:c1] + (ch * (c2 - c1)) + ln[c2:])
            enter_normal_mode(pop_insert_undo=False)
            g_Marks.record_change(s)
            set_cursor(s[0], s[1])
        finally:
            N10X.Editor.EndTextUpdate()
            pop_undo()
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return

    if p.prefix in ("'", "`"):
        is_lw = p.prefix == "'"
        p.prefix = ""
        mk = g_Marks.get_mark(ch)
        p.reset()
        if mk and mk[0] == g_Marks._cur_file():
            g_VisualDollar = False
            set_cursor(first_non_blank(mk[2]) if is_lw else mk[1], mk[2])
            update_visual_selection()
        return

    if p.prefix in ("i", "a"):
        around = p.prefix == "a"
        p.prefix = ""
        cnt = p.effective_count()
        p.reset()
        span = resolve_text_object((cx, cy), around=around, obj_ch=ch, count=cnt)
        if span is not None:
            g_VisualDollar = False
            if span.regtype == RegType.LINEWISE:
                g_Mode = Mode.VISUAL_LINE
                g_VisualAnchor = (0, span.start[1])
                set_cursor(0, span.end_excl[1])
            else:
                if g_Mode == Mode.VISUAL_LINE:
                    g_Mode = Mode.VISUAL
                end_inc = (max(0, span.end_excl[0] - 1), span.end_excl[1])
                g_VisualAnchor = span.start
                set_cursor(end_inc[0], end_inc[1])
            update_visual_selection()
        return

    if p.prefix == "g":
        p.prefix = ""
        cnt = p.effective_count()
        if ch == "g":
            ty = (cnt - 1) if p.has_explicit_count() else 0
            set_cursor(cx, clamp(0, get_max_y(), ty))
        elif ch == "e":
            mres = motion_ge((cx, cy), cnt, big_word=False)
            set_cursor(mres.pos[0], mres.pos[1])
        elif ch == "E":
            mres = motion_ge((cx, cy), cnt, big_word=True)
            set_cursor(mres.pos[0], mres.pos[1])
        elif ch == "_":
            ln = get_line(cy).rstrip(" \t")
            set_cursor(max(0, len(ln) - 1), cy)
        elif ch == "J":
            s, e = _visual_bounds()
            p.reset()
            enter_normal_mode(pop_insert_undo=False)
            join_lines_range(s[1], max(s[1] + 1, e[1]), trim_spaces=False)
            _mark_command_mutated(entered_insert=False)
            g_CurrentCmdEvents.clear()
            return
        elif ch == "c":
            span = _visual_to_span(force_linewise=True)
            p.reset()
            enter_normal_mode(pop_insert_undo=False)
            apply_operator_span("gc", span)
            _mark_command_mutated(entered_insert=False)
            g_CurrentCmdEvents.clear()
            return
        elif ch in ("q", "w"):
            span = _visual_to_span(force_linewise=True)
            p.reset()
            enter_normal_mode(pop_insert_undo=False)
            apply_operator_span("g" + ch, span)
            _mark_command_mutated(entered_insert=False)
            g_CurrentCmdEvents.clear()
            return
        elif ch in ("n", "N"):
            fwd = g_Search.forward if ch == "n" else (not g_Search.forward)
            hit = g_Search.search_next((cx, cy), forward=fwd, count=cnt, allow_at_origin=False)
            if hit:
                set_cursor(max(0, hit[2] - 1), hit[1])
        p.reset()
        update_visual_selection()
        return

    if p.prefix == "z":
        p.prefix = ""
        p.reset()
        if ch == "t":
            _mark_explicit_scroll()
            N10X.Editor.SetScrollLine(max(0, cy - 1))
        elif ch == "z":
            _mark_explicit_scroll()
            N10X.Editor.CenterViewAtLinePos(cy)
        elif ch == "b":
            _mark_explicit_scroll()
            vis = N10X.Editor.GetVisibleLineCount()
            N10X.Editor.SetScrollLine(max(0, cy - vis + 2))
        elif ch == "c":
            N10X.Editor.ExecuteCommand("CollapseRegion")
        elif ch == "o":
            N10X._vim_folding_cmd = True
            try:
                N10X.Editor.ExecuteCommand("ExpandRegion")
            finally:
                N10X._vim_folding_cmd = False
        elif ch == "a":
            N10X.Editor.ExecuteCommand("ToggleCollapseExpandRegion")
        return

    if p.prefix == "\x17":
        p.prefix = ""
        cnt = p.effective_count()
        p.reset()
        handle_window_cmd(ch, cnt)
        return

    # Counts & registers
    if ch.isdigit() and (ch != "0" or p.count1 != ""):
        p.count1 += ch
        return
    if ch == '"':
        p.awaiting_reg = True
        return

    if ch in ("f", "F", "t", "T", "'", "`", "z"):
        p.prefix = ch
        return
    if ch == "g":
        p.prefix = "g"
        return
    if ch in ("i", "a"):
        p.prefix = ch
        return

    cnt = p.effective_count()
    reg = p.reg
    allow_eol = g_Mode == Mode.VISUAL_BLOCK

    # Mode toggles
    if ch == "v":
        p.reset()
        if g_Mode == Mode.VISUAL:
            enter_normal_mode(pop_insert_undo=False)
        else:
            g_Mode = Mode.VISUAL
            update_visual_selection()
        return
    if ch == "V":
        p.reset()
        if g_Mode == Mode.VISUAL_LINE:
            enter_normal_mode(pop_insert_undo=False)
        else:
            g_Mode = Mode.VISUAL_LINE
            update_visual_selection()
        return

    # Swap visual selection anchor / corner ('o' and 'O')
    if ch == "o":
        p.reset()
        end = get_cursor()
        g_VisualAnchor, new_cur = end, g_VisualAnchor
        set_cursor(new_cur[0], new_cur[1], allow_past_eol=allow_eol)
        update_visual_selection()
        return
    if ch == "O":
        p.reset()
        end = get_cursor()
        if g_Mode == Mode.VISUAL_BLOCK:
            ax, ay = g_VisualAnchor
            ex, ey = end
            g_VisualAnchor = (ex, ay)
            set_cursor(ax, ey, allow_past_eol=True)
        else:
            g_VisualAnchor, new_cur = end, g_VisualAnchor
            set_cursor(new_cur[0], new_cur[1])
        update_visual_selection()
        return

    # Visual Motions
    if ch == "h":
        g_VisualDollar = False
        set_cursor(max(0, cx - cnt), cy, allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in ("l", " "):
        g_VisualDollar = False
        set_cursor(cx + cnt, cy, allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == "j":
        ty = min(get_max_y(), cy + cnt)
        set_cursor(None, ty, allow_past_eol=allow_eol, update_curswant=False)
        p.reset()
        update_visual_selection()
        return
    if ch == "k":
        ty = max(0, cy - cnt)
        set_cursor(None, ty, allow_past_eol=allow_eol, update_curswant=False)
        p.reset()
        update_visual_selection()
        return
    if ch == "0":
        g_VisualDollar = False
        set_cursor(0, cy, allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in ("^", "_"):
        g_VisualDollar = False
        set_cursor(first_non_blank(cy), cy, allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == "$":
        ty = min(get_max_y(), cy + cnt - 1)
        if g_Mode == Mode.VISUAL_BLOCK:
            g_VisualDollar = True
        set_cursor(max(0, get_line_len(ty) - 1), ty, allow_past_eol=allow_eol, curswant_eol=True)
        p.reset()
        update_visual_selection()
        return
    if ch in ("w", "W"):
        g_VisualDollar = False
        mres = motion_w((cx, cy), cnt, big_word=(ch == "W"))
        set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in ("b", "B"):
        g_VisualDollar = False
        mres = motion_b((cx, cy), cnt, big_word=(ch == "B"))
        set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in ("e", "E"):
        g_VisualDollar = False
        mres = motion_e((cx, cy), cnt, big_word=(ch == "E"))
        set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in (";", ","):
        if g_LastCharFind:
            k0, tc = g_LastCharFind
            rev_map = {"f": "F", "F": "f", "t": "T", "T": "t"}
            eff = k0 if ch == ";" else rev_map[k0]
            mres = motion_char_find((cx, cy), eff, tc, cnt, record=False)
            if mres.valid:
                set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == "{":
        mres = motion_paragraph((cx, cy), -1, cnt)
        set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == "}":
        mres = motion_paragraph((cx, cy), 1, cnt)
        set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == "(":
        mres = motion_sentence((cx, cy), -1, cnt)
        set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == ")":
        mres = motion_sentence((cx, cy), 1, cnt)
        set_cursor(mres.pos[0], mres.pos[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == "%":
        hit = find_matching_bracket_pos((cx, cy))
        if hit:
            set_cursor(hit[0], hit[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch == "G":
        ty = clamp(0, get_max_y(), cnt - 1) if p.has_explicit_count() else get_max_y()
        set_cursor(cx, ty, allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in ("H", "M", "L"):
        top = N10X.Editor.GetScrollLine()
        vis = N10X.Editor.GetVisibleLineCount()
        if ch == "H":
            ty = clamp(0, get_max_y(), top + cnt - 1)
        elif ch == "M":
            ty = clamp(0, get_max_y(), top + vis // 2)
        else:
            ty = clamp(0, get_max_y(), top + vis - 1 - cnt)
        set_cursor(cx, ty, allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in ("n", "N"):
        if g_Search.pattern:
            fwd = g_Search.forward if ch == "n" else (not g_Search.forward)
            hit = g_Search.search_next((cx, cy), forward=fwd, count=cnt)
            if hit:
                set_cursor(hit[0], hit[1], allow_past_eol=allow_eol)
        p.reset()
        update_visual_selection()
        return
    if ch in ("/", "?"):
        v_ret = g_Mode
        p.reset()
        enter_commandline_mode(ch, return_mode=v_ret)
        return

    # Visual Ex commandline ':' -> pre-populates '<,'> just like Neovim!
    if ch == ":":
        save_visual_marks()
        p.reset()
        g_CurrentCmdEvents.clear()
        N10X.Editor.ClearSelection()
        enter_commandline_mode(":", initial_text="'<,'>", return_mode=Mode.NORMAL)
        return

    # Visual Operators & Actions
    s, e = _visual_bounds()
    vmode = g_Mode
    dollar = g_VisualDollar

    if ch == "r":
        p.prefix = "r"
        return

    # Visual Block I and A!
    if ch in ("I", "A"):
        p.reset()
        if vmode == Mode.VISUAL_BLOCK:
            y1, y2 = s[1], e[1]
            col = s[0] if ch == "I" else (get_line_len(y1) if dollar else e[0] + 1)
            enter_normal_mode(pop_insert_undo=False)
            ln0 = get_line(y1)
            if ch == "A" and not dollar and len(ln0) < col:
                push_undo()
                N10X.Editor.SetLine(y1, ln0 + (" " * (col - len(ln0))))
                already_u = True
            else:
                already_u = False
            set_cursor(min(col, get_line_len(y1)), y1, allow_past_eol=True)
            enter_insert_mode(
                already_pushed_undo=already_u,
                block_edit={"y1": y1, "y2": y2, "col": col, "mode": ch, "dollar": dollar},
            )
            _mark_command_mutated(entered_insert=True)
            return
        else:
            # In Visual / Visual-Line mode, 'I' inserts at start of selection/first non-blank, 'A' appends at end!
            enter_normal_mode(pop_insert_undo=False)
            if ch == "I":
                col = first_non_blank_insert(s[1]) if vmode == Mode.VISUAL_LINE else s[0]
                set_cursor(col, s[1], allow_past_eol=True)
            else:
                col = get_line_len(e[1]) if vmode == Mode.VISUAL_LINE else min(get_line_len(e[1]), e[0] + 1)
                set_cursor(col, e[1], allow_past_eol=True)
            enter_insert_mode()
            _mark_command_mutated(entered_insert=True)
            return

    if ch in ("y", "Y"):
        p.reset()
        if vmode == Mode.VISUAL_BLOCK and ch != "Y":
            txt, bw = extract_block_text(s, e, dollar_mode=dollar)
            enter_normal_mode(pop_insert_undo=False)
            g_Registers.write(reg, txt, RegType.BLOCKWISE, is_yank=True, block_width=bw)
            set_cursor(s[0], s[1])
        else:
            span = _visual_to_span(force_linewise=(ch == "Y"))
            enter_normal_mode(pop_insert_undo=False)
            apply_operator_span("y", span, reg=reg)
            set_cursor(s[0] if ch != "Y" else first_non_blank(s[1]), s[1])
        g_CurrentCmdEvents.clear()
        return

    if ch in ("d", "x", "D", "X"):
        p.reset()
        force_lw = ch in ("D", "X")
        if vmode == Mode.VISUAL_BLOCK and not force_lw:
            txt, bw = extract_block_text(s, e, dollar_mode=dollar)
            push_undo()
            N10X.Editor.BeginTextUpdate()
            try:
                for y in range(s[1], e[1] + 1):
                    ln = get_line(y)
                    N10X.Editor.SetLine(y, ln[:s[0]] if dollar else (ln[:s[0]] + ln[e[0] + 1 :]))
                enter_normal_mode(pop_insert_undo=False)
                g_Registers.write(reg, txt, RegType.BLOCKWISE, is_delete=True, block_width=bw)
                g_Marks.record_change(s)
                set_cursor(s[0], s[1])
            finally:
                N10X.Editor.EndTextUpdate()
                pop_undo()
        else:
            span = _visual_to_span(force_linewise=force_lw)
            enter_normal_mode(pop_insert_undo=False)
            apply_operator_span("d", span, reg=reg)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return

    if ch in ("c", "s", "C", "S"):
        p.reset()
        if vmode == Mode.VISUAL_BLOCK and ch != "S":
            use_eol = dollar or ch == "C"
            txt, bw = extract_block_text(s, e, dollar_mode=use_eol)
            push_undo()
            for y in range(s[1], e[1] + 1):
                ln = get_line(y)
                N10X.Editor.SetLine(y, ln[:s[0]] if use_eol else (ln[:s[0]] + ln[e[0] + 1 :]))
            enter_normal_mode(pop_insert_undo=False)
            g_Registers.write(reg, txt, RegType.BLOCKWISE, is_delete=True, block_width=bw)
            set_cursor(s[0], s[1], allow_past_eol=True)
            enter_insert_mode(
                already_pushed_undo=True,
                block_edit={"y1": s[1], "y2": e[1], "col": s[0], "mode": "C" if use_eol else "c", "dollar": use_eol},
            )
            _mark_command_mutated(entered_insert=True)
            return
        span = _visual_to_span(force_linewise=(ch in ("C", "S")))
        enter_normal_mode(pop_insert_undo=False)
        entered = apply_operator_span(
            "c",
            span,
            reg=reg,
            enter_insert_cb=lambda already_pushed_undo=True: enter_insert_mode(already_pushed_undo=already_pushed_undo),
        )
        _mark_command_mutated(entered_insert=entered)
        return

    if ch in ("p", "P"):
        # Neovim 0.10+: 'p' updates unnamed register, 'P' preserves unnamed register!
        _visual_paste(overwrite_unnamed=(ch == "p"))
        p.reset()
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return

    if ch in ("~", "u", "U"):
        op_map = {"~": "g~", "u": "gu", "U": "gU"}
        op_name = op_map[ch]
        p.reset()
        if vmode == Mode.VISUAL_BLOCK:
            push_undo()
            N10X.Editor.BeginTextUpdate()
            try:
                for y in range(s[1], e[1] + 1):
                    ln = get_line(y)
                    end_c = len(ln) if dollar else min(len(ln), e[0] + 1)
                    if s[0] < end_c:
                        N10X.Editor.SetLine(y, ln[:s[0]] + transform_text_case(ln[s[0]:end_c], op_name) + ln[end_c:])
                enter_normal_mode(pop_insert_undo=False)
                g_Marks.record_change(s)
                set_cursor(s[0], s[1])
            finally:
                N10X.Editor.EndTextUpdate()
                pop_undo()
        else:
            span = _visual_to_span()
            enter_normal_mode(pop_insert_undo=False)
            apply_operator_span(op_name, span)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return

    if ch in (">", "<"):
        p.reset()
        if vmode == Mode.VISUAL_BLOCK:
            pad = " " * (g_Opts.shiftwidth * cnt) if g_Opts.expandtab else ("\t" * cnt)
            push_undo()
            N10X.Editor.BeginTextUpdate()
            try:
                for y in range(s[1], e[1] + 1):
                    ln = get_line(y)
                    if ch == ">":
                        if s[0] <= len(ln) and ln.strip() != "":
                            N10X.Editor.SetLine(y, ln[:s[0]] + pad + ln[s[0]:])
                    else:
                        rem_max = g_Opts.shiftwidth * cnt
                        sub = ln[s[0] : s[0] + rem_max]
                        spaces = len(sub) - len(sub.lstrip(" "))
                        N10X.Editor.SetLine(y, ln[:s[0]] + ln[s[0] + spaces :])
                enter_normal_mode(pop_insert_undo=False)
                set_cursor(s[0], s[1])
            finally:
                N10X.Editor.EndTextUpdate()
                pop_undo()
        else:
            span = _visual_to_span(force_linewise=True)
            enter_normal_mode(pop_insert_undo=False)
            apply_operator_span(ch, span, count=cnt)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return

    if ch == "=":
        p.reset()
        span = _visual_to_span(force_linewise=True)
        enter_normal_mode(pop_insert_undo=False)
        apply_operator_span("=", span)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return

    if ch == "J":
        p.reset()
        enter_normal_mode(pop_insert_undo=False)
        join_lines_range(s[1], max(s[1] + 1, e[1]), trim_spaces=True)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return

    p.reset()


def handle_visual_key(key: Key) -> tuple[bool, bool]:
    p = g_Pending
    cnt = p.effective_count()

    if _is_esc_key(key) or key == Key("C", control=True):
        p.reset()
        g_CurrentCmdEvents.clear()
        enter_normal_mode(pop_insert_undo=False)
        return True, False

    if key == Key("V", control=True):
        p.reset()
        if g_Mode == Mode.VISUAL_BLOCK:
            enter_normal_mode(pop_insert_undo=False)
        else:
            enter_visual_mode(Mode.VISUAL_BLOCK)
        return True, False

    if key == Key("A", control=True):
        seq = p.prefix == "g"
        p.reset()
        _visual_inc_dec(cnt, sequential=seq)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return True, False

    if key == Key("X", control=True):
        seq = p.prefix == "g"
        p.reset()
        _visual_inc_dec(-cnt, sequential=seq)
        _mark_command_mutated(entered_insert=False)
        g_CurrentCmdEvents.clear()
        return True, False

    if key == Key("Delete") or key == Key("Backspace"):
        if key == Key("Delete"):
            handle_visual_char("d")
        else:
            handle_visual_char("h")
        return True, False

    if key == Key("Left") and not key.control and not key.alt:
        handle_visual_char("h")
        return True, False
    if key == Key("Right") and not key.control and not key.alt:
        handle_visual_char("l")
        return True, False
    if key == Key("Up") and not key.control and not key.alt:
        handle_visual_char("k")
        return True, False
    if key == Key("Down") and not key.control and not key.alt:
        handle_visual_char("j")
        return True, False
    if key == Key("Home") and not key.control and not key.alt:
        handle_visual_char("0")
        return True, False
    if key == Key("End") and not key.control and not key.alt:
        handle_visual_char("$")
        return True, False

    if key in (Key("D", control=True), Key("U", control=True), Key("F", control=True), Key("B", control=True)):
        res = handle_normal_key(key)
        update_visual_selection()
        return res

    if key == Key("W", control=True):
        p.prefix = "\x17"
        return True, False

    pass_through = (
        (key.control and key.key != "Control")
        or (key.alt and key.key != "Alt")
        or (key.key.startswith("F") and key.key[1:].isdigit())
        or key.key.startswith("Mouse")
    )
    return False, pass_through


# ========================================================================
# INSERT & REPLACE MODE HANDLERS
# ========================================================================
def exit_insert_timer_check():
    global g_ExitInsertTimer, g_ExitInsertBuffer
    if g_ExitInsertBuffer is not None and (time.time() - g_ExitInsertTimer) > 0.4:
        buf = g_ExitInsertBuffer
        g_ExitInsertBuffer = None
        g_ExitInsertTimer = 0.0
        N10X.Editor.RemoveUpdateFunction(exit_insert_timer_check)
        N10X.Editor.InsertText(buf)
        g_Insert.typed_chars.append(buf)


def handle_insert_key(key: Key) -> bool:
    """Return True to suppress 10x handling, False to let 10x handle natively."""
    vuser = _get_vim_user()
    if vuser is not None:
        res = vuser.UserHandleInsertModeKey(key)
        if res == UserHandledResult.HANDLED:
            return True
        if res == UserHandledResult.PASS_TO_10X:
            return False

    # <C-r>= expression sub-prompt inside Insert mode!
    if g_Insert.ctrl_r_expr_mode:
        if _is_esc_key(key) or key == Key("C", control=True):
            g_Insert.ctrl_r_expr_mode = False
            g_Insert.ctrl_r_expr_buf = ""
            return True
        if key.key in ("Enter", "Return"):
            val = eval_vim_expr(g_Insert.ctrl_r_expr_buf)
            g_Registers.expr_result = val
            g_Insert.ctrl_r_expr_mode = False
            g_Insert.ctrl_r_expr_buf = ""
            if val:
                N10X.Editor.InsertText(val)
                g_Insert.typed_chars.append(val)
            return True
        if key.key == "Backspace" or key == Key("H", control=True):
            if g_Insert.ctrl_r_expr_buf:
                g_Insert.ctrl_r_expr_buf = g_Insert.ctrl_r_expr_buf[:-1]
            else:
                g_Insert.ctrl_r_expr_mode = False
            return True
        return True

    # <C-r><C-w> / <C-r><C-a> in Insert mode
    if g_Insert.awaiting_ctrl_r:
        if _is_esc_key(key) or key == Key("C", control=True):
            g_Insert.awaiting_ctrl_r = False
            return True
        if key == Key("W", control=True) or key == Key("A", control=True):
            g_Insert.awaiting_ctrl_r = False
            w = _word_under_cursor(big=(key.key == "A"))
            if w:
                N10X.Editor.InsertText(w)
                g_Insert.typed_chars.append(w)
            return True

    # Exit Insert mode: <Esc>, <C-[>, <C-c>
    if _is_esc_key(key) or key == Key("C", control=True):
        try:
            if N10X.Editor.IsShowingAutocomplete():
                N10X.Editor.ExecuteCommand("CancelAutocomplete")
        except Exception:
            pass
        if g_ExitInsertBuffer:
            N10X.Editor.InsertText(g_ExitInsertBuffer)
            g_Insert.typed_chars.append(g_ExitInsertBuffer)
            _clear_exit_insert_timer()
        enter_normal_mode(pop_insert_undo=True)
        return False if key == Key("Escape") else True

    # <C-o>: execute one Normal command then return to Insert mode!
    if key == Key("O", control=True):
        global g_Mode
        g_Insert.ctrl_o_one_shot = True
        g_Mode = Mode.NORMAL
        g_Pending.reset()
        return True

    # <C-r>: insert register contents
    if key == Key("R", control=True):
        g_Insert.awaiting_ctrl_r = True
        return True

    # <C-a>: insert previously inserted text (".)
    if key == Key("A", control=True):
        prev = g_Registers.last_inserted
        if prev:
            N10X.Editor.InsertText(prev)
            g_Insert.typed_chars.append(prev)
        return True

    # <BS> or <C-h>: backspace (with 'R' Replace mode character restoration!)
    if key.key == "Backspace" or key == Key("H", control=True):
        if g_Insert.typed_chars:
            g_Insert.typed_chars.pop()
        if g_Mode == Mode.REPLACE and g_Insert.overwritten_stack:
            ox, oy, orig_ch = g_Insert.overwritten_stack.pop()
            cx, cy = get_cursor()
            if cy == oy and cx > ox:
                ln = get_line(cy)
                if orig_ch is not None:
                    N10X.Editor.SetLine(cy, ln[:ox] + orig_ch + ln[cx:])
                else:
                    N10X.Editor.SetLine(cy, ln[:ox] + ln[cx:])
                set_cursor(ox, oy, allow_past_eol=True)
                return True
        if key == Key("H", control=True):
            send_key_raw("Backspace")
            return True
        return False

    # <C-w>: delete word before cursor (i_CTRL-W)
    if key == Key("W", control=True):
        cx, cy = get_cursor()
        ln = get_line(cy)
        if cx == 0:
            if cy > 0:
                send_key_raw("Backspace")
            return True
        i = cx
        while i > 0 and ln[i - 1] in (" ", "\t"):
            i -= 1
        if i > 0:
            c0 = char_class(ln[i - 1])
            while i > 0 and char_class(ln[i - 1]) == c0:
                i -= 1
        delete_charwise_range((i, cy), (cx, cy))
        set_cursor(i, cy, allow_past_eol=True)
        return True

    # <C-u>: delete before cursor back to indent or column 0 (i_CTRL-U)
    if key == Key("U", control=True):
        cx, cy = get_cursor()
        if cx == 0:
            if cy > 0:
                send_key_raw("Backspace")
            return True
        fnb = first_non_blank_insert(cy)
        target_x = fnb if cx > fnb else 0
        delete_charwise_range((target_x, cy), (cx, cy))
        set_cursor(target_x, cy, allow_past_eol=True)
        return True

    # <C-t> / <C-d>: indent / unindent current line in Insert mode (i_CTRL-T, i_CTRL-D)
    if key == Key("T", control=True):
        cx, cy = get_cursor()
        pad = (" " * g_Opts.shiftwidth) if g_Opts.expandtab else "\t"
        ln = get_line(cy)
        N10X.Editor.SetLine(cy, pad + ln)
        set_cursor(cx + len(pad), cy, allow_past_eol=True)
        return True

    if key == Key("D", control=True):
        cx, cy = get_cursor()
        ln = get_line(cy)
        if ln.startswith("\t"):
            rem = 1
        else:
            rem = min(g_Opts.shiftwidth, len(ln) - len(ln.lstrip(" ")))
        if rem > 0:
            N10X.Editor.SetLine(cy, ln[rem:])
            set_cursor(max(0, cx - rem), cy, allow_past_eol=True)
        return True

    # <C-y> / <C-e>: copy character at same column from line above / below!
    if key == Key("Y", control=True) or key == Key("E", control=True):
        cx, cy = get_cursor()
        src_y = (cy - 1) if key.key == "Y" else (cy + 1)
        if 0 <= src_y <= get_max_y():
            src_ln = get_line(src_y)
            if cx < len(src_ln):
                ch = src_ln[cx]
                N10X.Editor.InsertText(ch)
                g_Insert.typed_chars.append(ch)
        return True

    # <C-n> / <C-p>: autocomplete navigation / buffer keyword completion
    if key == Key("N", control=True) or key == Key("P", control=True):
        try:
            if N10X.Editor.IsShowingAutocomplete():
                N10X.Editor.ExecuteCommand("AutocompleteDown" if key.key == "N" else "AutocompleteUp")
                return True
        except Exception:
            pass
        _buffer_word_complete(forward=(key.key == "N"))
        return True

    if key.key in ("Enter", "Return") and not key.control and not key.alt:
        try:
            if not N10X.Editor.IsShowingAutocomplete():
                g_Insert.typed_chars.append("\n")
        except Exception:
            g_Insert.typed_chars.append("\n")
        return False

    return False


def _word_under_cursor(big: bool = False) -> str:
    cx, cy = get_cursor()
    ln = get_line(cy)
    if not ln:
        return ""
    cx = min(cx, len(ln) - 1)
    pat = r"\S+" if big else r"[A-Za-z0-9_]+"
    for m in re.finditer(pat, ln):
        if m.start() <= cx < m.end() or m.start() > cx:
            return m.group(0)
    return ""


def _buffer_word_complete(forward: bool = True):
    cx, cy = get_cursor()
    ln = get_line(cy)
    m = re.search(r"[A-Za-z0-9_]+$", ln[:cx])
    if not m:
        return
    prefix = m.group(0)
    words: list[str] = []
    seen: set[str] = {prefix}
    for y in range(get_line_count()):
        for wm in re.finditer(r"\b" + re.escape(prefix) + r"[A-Za-z0-9_]+\b", get_line(y)):
            w = wm.group(0)
            if w not in seen:
                seen.add(w)
                words.append(w)
    if not words:
        return
    chosen = words[0] if forward else words[-1]
    suffix = chosen[len(prefix):]
    N10X.Editor.InsertText(suffix)
    g_Insert.typed_chars.append(suffix)


def _clear_exit_insert_timer():
    global g_ExitInsertTimer, g_ExitInsertBuffer
    g_ExitInsertBuffer = None
    g_ExitInsertTimer = 0.0
    try:
        N10X.Editor.RemoveUpdateFunction(exit_insert_timer_check)
    except Exception:
        pass


def handle_insert_char(ch: str) -> bool:
    """Return True to suppress 10x char insertion, False to let 10x insert `ch`."""
    global g_ExitInsertTimer, g_ExitInsertBuffer

    if g_Insert.ctrl_r_expr_mode:
        g_Insert.ctrl_r_expr_buf += ch
        return True

    if g_Insert.awaiting_ctrl_r:
        g_Insert.awaiting_ctrl_r = False
        if ch == "=":
            g_Insert.ctrl_r_expr_mode = True
            g_Insert.ctrl_r_expr_buf = ""
            return True
        entry = g_Registers.read(ch, alternate_file=g_Marks.alternate_file)
        if entry.text:
            N10X.Editor.InsertText(entry.text)
            g_Insert.typed_chars.append(entry.text)
        return True

    # Optional exit-insert char sequence (e.g. 'jk')
    seq = g_Opts.exit_insert_seq
    if seq:
        if g_ExitInsertBuffer is None and ch == seq[0]:
            g_ExitInsertTimer = time.time()
            g_ExitInsertBuffer = ch
            N10X.Editor.AddUpdateFunction(exit_insert_timer_check)
            return True
        elif g_ExitInsertBuffer is not None:
            if (time.time() - g_ExitInsertTimer) <= 0.4:
                cand = g_ExitInsertBuffer + ch
                if cand == seq:
                    _clear_exit_insert_timer()
                    enter_normal_mode(pop_insert_undo=True)
                    return True
                elif seq.startswith(cand):
                    g_ExitInsertBuffer = cand
                    return True
            buf = g_ExitInsertBuffer
            _clear_exit_insert_timer()
            N10X.Editor.InsertText(buf)
            g_Insert.typed_chars.append(buf)
            # Fall through to process current `ch`

    # Replace mode ('R'): overwrite existing char on line and save overwritten char for <BS>!
    if g_Mode == Mode.REPLACE:
        cx, cy = get_cursor()
        ln = get_line(cy)
        if cx < len(ln):
            orig = ln[cx]
            g_Insert.overwritten_stack.append((cx, cy, orig))
            N10X.Editor.SetLine(cy, ln[:cx] + ch + ln[cx + 1 :])
            set_cursor(cx + 1, cy, allow_past_eol=True)
        else:
            g_Insert.overwritten_stack.append((cx, cy, None))
            N10X.Editor.InsertText(ch)
        g_Insert.typed_chars.append(ch)
        return True

    g_Insert.typed_chars.append(ch)
    return False


# ========================================================================
# EX COMMAND-LINE PARSER & EXECUTION (:w, :e, :s, :g, :norm, :m, :t, :sort, :set)
# ========================================================================
_EX_COMMANDS_LIST = [
    "write", "wall", "wq", "wqall", "update", "quit", "qall", "xit",
    "edit", "enew", "bnext", "bprevious", "bdelete", "buffer", "buffers", "ls",
    "split", "vsplit", "new", "vnew", "close", "only",
    "tabnext", "tabprevious", "tabclose", "tabonly", "tabnew",
    "substitute", "global", "vglobal", "normal", "delete", "yank", "put",
    "copy", "move", "join", "sort", "nohlsearch",
    "registers", "marks", "jumps", "changes", "set",
    "make", "copen", "cclose", "cnext", "cprevious",
]


def _parse_single_addr(s: str, idx: int, base_y: int) -> tuple[int | None, int]:
    """Parse one Ex line address starting at s[idx:], returning (0-indexed line, new_idx)."""
    n = len(s)
    while idx < n and s[idx] == " ":
        idx += 1
    if idx >= n:
        return None, idx

    y: int | None = None
    ch = s[idx]
    if ch == ".":
        y = base_y
        idx += 1
    elif ch == "$":
        y = get_max_y()
        idx += 1
    elif ch.isdigit():
        j = idx
        while j < n and s[j].isdigit():
            j += 1
        y = max(0, int(s[idx:j]) - 1)
        idx = j
    elif ch == "'" and idx + 1 < n:
        mk = g_Marks.get_mark(s[idx + 1])
        idx += 2
        if mk is None:
            return None, idx
        y = mk[2]
    elif ch in ("/", "?"):
        delim = ch
        j = idx + 1
        while j < n:
            if s[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if s[j] == delim:
                break
            j += 1
        pat = s[idx + 1 : j]
        idx = min(n, j + 1)
        prev_pat = g_Search.pattern
        g_Search.pattern = pat
        hit = g_Search.search_next((0, base_y), forward=(delim == "/"), count=1)
        if prev_pat:
            g_Search.pattern = prev_pat
        if hit is None:
            return None, idx
        y = hit[1]
    elif ch in ("+", "-"):
        y = base_y

    if y is None:
        return None, idx

    # Parse chained +N / -N offsets
    while idx < n:
        while idx < n and s[idx] == " ":
            idx += 1
        if idx < n and s[idx] in ("+", "-"):
            sign = 1 if s[idx] == "+" else -1
            idx += 1
            j = idx
            while j < n and s[j].isdigit():
                j += 1
            off = int(s[idx:j]) if j > idx else 1
            y += sign * off
            idx = j
        else:
            break

    return clamp(0, get_max_y(), y), idx


def parse_ex_range(raw: str) -> tuple[tuple[int, int] | None, str]:
    """
    Parse leading Ex range from `raw` (without leading ':').
    Returns ((start_y, end_y) or None, remaining_command_str).
    """
    s = raw.lstrip(" \t:")
    if not s:
        return None, ""

    if s.startswith("%"):
        return (0, get_max_y()), s[1:].lstrip(" ")
    if s.startswith("*"):
        mk_s = g_Marks.get_mark("<")
        mk_e = g_Marks.get_mark(">")
        if mk_s and mk_e:
            return (min(mk_s[2], mk_e[2]), max(mk_s[2], mk_e[2])), s[1:].lstrip(" ")

    _, cur_y = get_cursor()
    a1, idx = _parse_single_addr(s, 0, cur_y)
    if a1 is None:
        return None, s

    while idx < len(s) and s[idx] == " ":
        idx += 1
    if idx < len(s) and s[idx] in (",", ";"):
        sep = s[idx]
        idx += 1
        ref_y = a1 if sep == ";" else cur_y
        a2, idx2 = _parse_single_addr(s, idx, ref_y)
        if a2 is not None:
            return (min(a1, a2), max(a1, a2)), s[idx2:].lstrip(" ")
    return (a1, a1), s[idx:].lstrip(" ")


def _split_delimited(rest: str, delim: str) -> tuple[str, str, str] | None:
    """Split 'pat/repl/flags' on unescaped `delim`."""
    parts: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(rest)
    while i < n and len(parts) < 2:
        if rest[i] == "\\" and i + 1 < n:
            if rest[i + 1] == delim:
                cur.append(delim)
            else:
                cur.append(rest[i : i + 2])
            i += 2
            continue
        if rest[i] == delim:
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(rest[i])
        i += 1
    if len(parts) == 0:
        return None
    if len(parts) == 1:
        parts.append("".join(cur))
        flags = ""
    else:
        flags = rest[i:]
    return parts[0], parts[1], flags


def _expand_vim_sub_replacement(m: re.Match, repl: str) -> str:
    """Expand Vim :s replacement tokens (&, \\0, \\1..\\9, \\r, \\n, \\t, \\u, \\U, \\l, \\L, \\E)."""
    out: list[str] = []
    i = 0
    n = len(repl)
    case_mode: str | None = None  # 'u', 'U', 'l', 'L'

    def emit(txt: str):
        nonlocal case_mode
        if not txt:
            return
        if case_mode == "u":
            out.append(txt[0].upper() + txt[1:])
            case_mode = None
        elif case_mode == "l":
            out.append(txt[0].lower() + txt[1:])
            case_mode = None
        elif case_mode == "U":
            out.append(txt.upper())
        elif case_mode == "L":
            out.append(txt.lower())
        else:
            out.append(txt)

    while i < n:
        ch = repl[i]
        if ch == "&":
            emit(m.group(0))
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            nxt = repl[i + 1]
            i += 2
            if nxt == "0":
                emit(m.group(0))
            elif nxt.isdigit():
                g_idx = int(nxt)
                try:
                    emit(m.group(g_idx) or "")
                except IndexError:
                    pass
            elif nxt in ("r", "n"):
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt in ("u", "U", "l", "L"):
                case_mode = nxt
            elif nxt == "E":
                case_mode = None
            elif nxt == "&":
                emit("&")
            elif nxt == "\\":
                emit("\\")
            else:
                emit(nxt)
            continue
        emit(ch)
        i += 1
    return "".join(out)


def execute_ex_substitute(y1: int, y2: int, pat: str, repl: str, flags: str) -> bool:
    if pat == "":
        pat = g_Search.pattern or g_Search.last_sub_pat
    if not pat:
        g_Cmdline.result = "E33: No previous substitute regular expression"
        return True
    if repl == "~":
        repl = g_Search.last_sub_repl

    g_Search.last_sub_pat = pat
    g_Search.last_sub_repl = repl
    g_Search.last_sub_flags = flags
    g_Search.pattern = pat
    g_Registers.last_search = pat

    force_ic = True if "i" in flags else (False if "I" in flags else None)
    rx = g_Search.compile_vim_regex(pat, force_ic=force_ic)
    if rx is None:
        g_Cmdline.result = f"E476: Invalid pattern: {pat}"
        return True

    is_global = "g" in flags
    count_only = "n" in flags
    max_sub = 0 if is_global else 1

    total_subs = 0
    lines_changed = 0
    lo, hi = clamp(0, get_max_y(), min(y1, y2)), clamp(0, get_max_y(), max(y1, y2))

    if count_only:
        for y in range(lo, hi + 1):
            ms = list(rx.finditer(get_line(y)))
            if ms:
                total_subs += len(ms) if is_global else 1
                lines_changed += 1
        g_Cmdline.result = f"{total_subs} match(es) on {lines_changed} line(s)"
        return True

    new_lines: list[str] = []
    last_changed_y = lo
    for y in range(lo, hi + 1):
        ln = get_line(y)
        line_hits = 0

        def _sub_cb(m: re.Match) -> str:
            nonlocal line_hits
            line_hits += 1
            return _expand_vim_sub_replacement(m, repl)

        updated = rx.sub(_sub_cb, ln, count=max_sub)
        if line_hits > 0:
            total_subs += line_hits
            lines_changed += 1
            last_changed_y = len(new_lines) + lo
        if "\n" in updated:
            new_lines.extend(updated.split("\n"))
        else:
            new_lines.append(updated)

    if total_subs == 0:
        g_Cmdline.result = f"E486: Pattern not found: {pat}"
        return True

    push_undo()
    N10X.Editor.BeginTextUpdate()
    try:
        N10X.Editor.SetTextRange(lo, hi, "\n".join(new_lines))
        dest_y = clamp(0, get_max_y(), last_changed_y)
        g_Marks.record_change((0, lo), (get_line_len(dest_y), dest_y))
        set_cursor(first_non_blank(dest_y), dest_y)
    finally:
        N10X.Editor.EndTextUpdate()
        pop_undo()

    if total_subs > 1:
        g_Cmdline.result = f"{total_subs} substitutions on {lines_changed} line(s)"
    return True


def execute_ex_global(y1: int, y2: int, invert: bool, rest: str) -> bool:
    if not rest:
        return False
    delim = rest[0]
    j = 1
    n = len(rest)
    while j < n:
        if rest[j] == "\\" and j + 1 < n:
            j += 2
            continue
        if rest[j] == delim:
            break
        j += 1
    pat = rest[1:j]
    subcmd = rest[j + 1 :].strip() or "p"
    if not pat:
        pat = g_Search.pattern
    rx = g_Search.compile_vim_regex(pat)
    if rx is None:
        g_Cmdline.result = f"E476: Invalid pattern: {pat}"
        return True

    lo, hi = clamp(0, get_max_y(), min(y1, y2)), clamp(0, get_max_y(), max(y1, y2))
    matched_ys = [y for y in range(lo, hi + 1) if (rx.search(get_line(y)) is not None) != invert]
    if not matched_ys:
        g_Cmdline.result = f"Pattern not found: {pat}"
        return True

    push_undo()
    N10X.Editor.BeginTextUpdate()
    try:
        # Process bottom-to-top for deletions/line-count-changing commands?
        #Wait: in Vim :g processes top-to-bottom tracking line shifts! Let's track line offset `y_shift`:
        y_shift = 0
        for orig_y in matched_ys:
            cur_y = orig_y + y_shift
            if cur_y < 0 or cur_y > get_max_y():
                continue
            before_cnt = get_line_count()
            set_cursor(0, cur_y)
            SubmitCommandline(f":{cur_y + 1}{subcmd}", from_nested=True)
            after_cnt = get_line_count()
            y_shift += (after_cnt - before_cnt)
    finally:
        N10X.Editor.EndTextUpdate()
        pop_undo()
    return True


def _resolve_open_or_workspace_file(query: str) -> str:
    q = query.strip().strip('"')
    if os.path.isfile(q):
        return q
    cur = N10X.Editor.GetCurrentFilename()
    if cur:
        rel = os.path.normpath(os.path.join(os.path.dirname(cur), q))
        if os.path.isfile(rel):
            return rel
    q_low = q.lower().replace("/", "\\")
    for f in (N10X.Editor.GetOpenFiles() or []):
        if f.lower().endswith(q_low) or os.path.basename(f).lower() == q_low:
            return f
    for f in (N10X.Editor.GetWorkspaceFiles() or []):
        if f.lower().endswith(q_low) or os.path.basename(f).lower() == q_low:
            return f
    return q


def _execute_set_option(arg_str: str) -> bool:
    tokens = arg_str.strip().split()
    if not tokens:
        g_Cmdline.result = (
            f"clipboard={g_Opts.clipboard} ignorecase={g_Opts.ignorecase} "
            f"smartcase={g_Opts.smartcase} wrapscan={g_Opts.wrapscan}"
        )
        return True
    for tok in tokens:
        if tok.endswith("?"):
            name = tok[:-1]
            val = getattr(g_Opts, name, None)
            g_Cmdline.result = f"{name}={val}"
            continue
        if "=" in tok:
            k, v = tok.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k in ("cb", "clipboard"):
                g_Opts.clipboard = v
            elif k in ("tw", "textwidth") and v.isdigit():
                g_Opts.textwidth = int(v)
            elif k in ("sw", "shiftwidth") and v.isdigit():
                g_Opts.shiftwidth = int(v)
            elif k in ("ts", "tabstop") and v.isdigit():
                g_Opts.tabstop = int(v)
            else:
                return False
            continue
        val_bool = True
        name = tok
        if name.startswith("no"):
            val_bool = False
            name = name[2:]
        alias_map = {
            "ic": "ignorecase", "ignorecase": "ignorecase",
            "scs": "smartcase", "smartcase": "smartcase",
            "hls": "hlsearch", "hlsearch": "hlsearch",
            "is": "incsearch", "incsearch": "incsearch",
            "ws": "wrapscan", "wrapscan": "wrapscan",
            "sol": "startofline", "startofline": "startofline",
            "et": "expandtab", "expandtab": "expandtab",
        }
        if name in alias_map:
            setattr(g_Opts, alias_map[name], val_bool)
            if alias_map[name] == "hlsearch" and not val_bool:
                g_Search.clear_highlight()
        elif name == "wrap":
            N10X.Editor.ExecuteCommand("ToggleWordWrapForCurrentPanel")
        else:
            return False
    return True


def SubmitCommandline(command: str, from_nested: bool = False) -> bool:
    """Execute an Ex command string (e.g. ':w', ':%s/a/b/g', ':10,20d')."""
    vuser = _get_vim_user()
    if not from_nested and vuser is not None:
        user_res = vuser.UserHandleCommandline(command)
        if user_res == UserHandledResult.HANDLED:
            return True
        if user_res == UserHandledResult.PASS_TO_10X:
            return False

    raw = command[1:] if command.startswith(":") else command
    raw_stripped = raw.strip()
    if not raw_stripped:
        return True

    if not from_nested:
        g_Registers.last_command = raw_stripped

    rng, rest = parse_ex_range(raw_stripped)
    _, cur_y = get_cursor()

    # Pure line-number / range jump (e.g. ':42', ':$', ':%')
    if rest == "" and rng is not None:
        g_Marks.record_jump()
        dest_y = rng[1]
        set_cursor(first_non_blank(dest_y) if g_Opts.startofline else get_cursor()[0], dest_y)
        return True

    # Repeat substitute ':&[flags]'
    if rest.startswith("&"):
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        flags = rest[1:].strip() or g_Search.last_sub_flags
        return execute_ex_substitute(y1, y2, g_Search.last_sub_pat, g_Search.last_sub_repl, flags)

    # Indent / Dedent ':[range]>' / ':[range]<'
    if rest.startswith(">") or rest.startswith("<"):
        op_ch = rest[0]
        cnt = len(rest.strip())
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        apply_operator_span(op_ch, Span((0, y1), (get_line_len(y2), y2), RegType.LINEWISE), count=cnt)
        return True

    # Extract command word + optional '!' + argument tail
    if rest and rest[0].isupper():
        m_cmd = re.match(r"^([A-Z][A-Za-z0-9_]*)(!?)(.*)$", rest)
    else:
        m_cmd = re.match(r"^([A-Za-z]+)(!?)(.*)$", rest)
    if not m_cmd:
        return False
    cmd_word = m_cmd.group(1)
    bang = m_cmd.group(2) == "!"
    tail = m_cmd.group(3)
    arg = tail.strip()

    # Substitute :[range]s[ubstitute]/{pat}/{repl}/[flags]
    if cmd_word in ("s", "su", "sub", "subs", "subst", "substi", "substit", "substitu", "substitut", "substitute"):
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        if not tail or tail.isspace():
            return execute_ex_substitute(y1, y2, g_Search.last_sub_pat, g_Search.last_sub_repl, "")
        delim = tail[0]
        if delim.isalnum() or delim in ('"', "|"):
            return False
        parsed = _split_delimited(tail[1:], delim)
        if parsed is None:
            return False
        return execute_ex_substitute(y1, y2, parsed[0], parsed[1], parsed[2])

    # Global :[range]g[lobal][!]/{pat}/{cmd} and :[range]v[global]/{pat}/{cmd}
    if cmd_word in ("g", "gl", "glo", "glob", "globa", "global"):
        y1, y2 = rng if rng is not None else (0, get_max_y())
        return execute_ex_global(y1, y2, invert=bang, rest=tail.lstrip())

    if cmd_word in ("v", "vg", "vgl", "vglo", "vglob", "vgloba", "vglobal"):
        y1, y2 = rng if rng is not None else (0, get_max_y())
        return execute_ex_global(y1, y2, invert=True, rest=tail.lstrip())

    # Normal :[range]norm[al][!] {keys}
    if cmd_word in ("norm", "norma", "normal"):
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        keys_seq = tail[1:] if tail.startswith(" ") else tail
        if not keys_seq:
            return True
        push_undo()
        try:
            for y in range(y1, y2 + 1):
                if y <= get_max_y():
                    enter_normal_mode(pop_insert_undo=False)
                    set_cursor(0, y)
                    feed_macro_string(keys_seq)
                    if g_Mode in (Mode.INSERT, Mode.REPLACE):
                        enter_normal_mode(pop_insert_undo=False)
        finally:
            pop_undo()
        return True

    # Delete :[range]d[elete] [reg]
    if cmd_word in ("d", "de", "del", "dele", "delet", "delete"):
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        reg = arg[0] if arg else None
        apply_operator_span("d", Span((0, y1), (get_line_len(y2), y2), RegType.LINEWISE), reg=reg)
        return True

    # Yank :[range]y[ank] [reg]
    if cmd_word in ("y", "ya", "yan", "yank"):
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        reg = arg[0] if arg else None
        apply_operator_span("y", Span((0, y1), (get_line_len(y2), y2), RegType.LINEWISE), reg=reg)
        return True

    # Put :[range]pu[t][!] [reg]
    if cmd_word in ("pu", "put"):
        target_y = rng[1] if rng is not None else cur_y
        reg = arg[0] if arg else None
        entry = g_Registers.read(reg, alternate_file=g_Marks.alternate_file)
        p_lines = entry.text.split("\n")
        push_undo()
        try:
            N10X.Editor.ClearSelection()
            if not bang:
                N10X.Editor.SetCursorPos((get_line_len(target_y), target_y))
                N10X.Editor.InsertText("\n" + "\n".join(p_lines))
                dest_y = target_y + len(p_lines)
            else:
                N10X.Editor.SetCursorPos((0, target_y))
                N10X.Editor.InsertText("\n".join(p_lines) + "\n")
                dest_y = target_y + len(p_lines) - 1
            set_cursor(first_non_blank(dest_y), min(get_max_y(), dest_y))
        finally:
            pop_undo()
        return True

    # Copy / t :[range]co[py] {addr} or :[range]t {addr}
    if cmd_word in ("t", "co", "cop", "copy"):
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        if arg == "0":
            dest_after = -1
        else:
            dest_y, _ = _parse_single_addr(arg, 0, cur_y)
            if dest_y is None:
                return False
            dest_after = dest_y
        copied = [get_line(y) for y in range(y1, y2 + 1)]
        push_undo()
        try:
            if dest_after == -1:
                N10X.Editor.SetTextRange(0, 0, "\n".join(copied + [get_line(0)]))
                set_cursor(first_non_blank(len(copied) - 1), len(copied) - 1)
            else:
                N10X.Editor.SetTextRange(dest_after, dest_after, "\n".join([get_line(dest_after)] + copied))
                last_y = dest_after + len(copied)
                set_cursor(first_non_blank(last_y), min(get_max_y(), last_y))
        finally:
            pop_undo()
        return True

    # Move :[range]m[ove] {addr}
    if cmd_word in ("m", "mo", "mov", "move") and arg != "":
        y1, y2 = rng if rng is not None else (cur_y, cur_y)
        if arg == "0":
            dest_after = -1
        else:
            dest_y, _ = _parse_single_addr(arg, 0, cur_y)
            if dest_y is None:
                return False
            dest_after = dest_y
        if y1 <= dest_after <= y2:
            return True
        all_lns = [get_line(i) for i in range(get_line_count())]
        moved = all_lns[y1 : y2 + 1]
        remaining = all_lns[:y1] + all_lns[y2 + 1 :]
        ins_idx = 0 if dest_after == -1 else (dest_after + 1 if dest_after < y1 else dest_after + 1 - len(moved))
        rebuilt = remaining[:ins_idx] + moved + remaining[ins_idx:]
        push_undo()
        try:
            N10X.Editor.SetTextRange(0, get_max_y(), "\n".join(rebuilt))
            final_y = ins_idx + len(moved) - 1
            set_cursor(first_non_blank(final_y), clamp(0, get_max_y(), final_y))
        finally:
            pop_undo()
        return True

    # Join :[range]j[oin][!]
    if cmd_word in ("j", "jo", "joi", "join"):
        y1, y2 = rng if rng is not None else (cur_y, min(get_max_y(), cur_y + 1))
        if y1 == y2:
            y2 = min(get_max_y(), y1 + 1)
        join_lines_range(y1, y2, trim_spaces=(not bang))
        return True

    # Sort :[range]sor[t][!] [i] [u] [n]
    if cmd_word in ("sor", "sort"):
        y1, y2 = rng if rng is not None else (0, get_max_y())
        flags_set = set(arg.split())
        ignore_c = "i" in flags_set or "i" in arg
        unique = "u" in flags_set or "u" in arg
        numeric = "n" in flags_set or "n" in arg
        src = [get_line(y) for y in range(y1, y2 + 1)]

        def _sort_key(ln: str):
            if numeric:
                m_n = re.search(r"-?\d+", ln)
                num = int(m_n.group(0)) if m_n else 0
                return (num, ln.lower() if ignore_c else ln)
            return ln.lower() if ignore_c else ln

        src.sort(key=_sort_key, reverse=bang)
        if unique:
            dedup: list[str] = []
            seen_k = set()
            for ln in src:
                k = ln.lower() if ignore_c else ln
                if k not in seen_k:
                    seen_k.add(k)
                    dedup.append(ln)
            src = dedup
        push_undo()
        try:
            N10X.Editor.SetTextRange(y1, y2, "\n".join(src))
            set_cursor(first_non_blank(y1), y1)
        finally:
            pop_undo()
        return True

    # Write / Quit / Update / Exit
    if cmd_word in ("w", "wr", "wri", "writ", "write", "W", "up", "upd", "upda", "updat", "update"):
        if arg:
            # Write range or buffer to file
            target_path = _resolve_open_or_workspace_file(arg)
            y1, y2 = rng if rng is not None else (0, get_max_y())
            content = get_eol().join(get_line(y) for y in range(y1, y2 + 1))
            try:
                with open(target_path, "w", encoding="utf-8", newline="") as f:
                    f.write(content)
                g_Cmdline.result = f'"{target_path}" {y2 - y1 + 1}L written'
                return True
            except Exception as exc:
                g_Cmdline.result = f"E212: Can't open file for writing: {exc}"
                return True
        if cmd_word.startswith("up") and not N10X.Editor.IsModified():
            return True
        N10X.Editor.ExecuteCommand("SaveFile")
        fname = N10X.Editor.GetCurrentFilename() or "[No Name]"
        g_Cmdline.result = f'"{fname}" {get_line_count()}L written'
        return True

    if cmd_word in ("wa", "wal", "wall"):
        N10X.Editor.ExecuteCommand("SaveAll")
        g_Cmdline.result = "All files written"
        return True

    if cmd_word in ("wq", "x", "xi", "xit", "exi", "exit"):
        if cmd_word == "wq" or N10X.Editor.IsModified():
            N10X.Editor.ExecuteCommand("SaveFile")
        N10X.Editor.ExecuteCommand("CloseFile")
        return True

    if cmd_word in ("wqa", "wqal", "wqall", "xa", "xal", "xall"):
        N10X.Editor.ExecuteCommand("SaveAll")
        N10X.Editor.ExecuteCommand("CloseAll")
        return True

    if cmd_word in ("q", "qu", "qui", "quit", "Q"):
        if bang:
            N10X.Editor.DiscardUnsavedChanges()
        elif N10X.Editor.IsModified():
            g_Cmdline.result = "E37: No write since last change (add ! to override)"
            return True
        N10X.Editor.ExecuteCommand("CloseFile")
        return True

    if cmd_word in ("qa", "qal", "qall"):
        if bang:
            try:
                N10X.Editor.DiscardAllUnsavedChanges()
            except Exception:
                N10X.Editor.DiscardUnsavedChanges()
        N10X.Editor.ExecuteCommand("CloseAll")
        return True

    # Edit / Buffers
    if cmd_word in ("e", "ed", "edi", "edit"):
        if bang and not arg:
            N10X.Editor.DiscardUnsavedChanges()
            cur = N10X.Editor.GetCurrentFilename()
            if cur:
                N10X.Editor.OpenFile(cur)
            return True
        if arg == "#":
            if g_Marks.alternate_file:
                g_Marks.record_jump()
                N10X.Editor.OpenFile(g_Marks.alternate_file)
                g_Marks.on_file_switched()
            return True
        if arg:
            g_Marks.record_jump()
            N10X.Editor.OpenFile(_resolve_open_or_workspace_file(arg))
            g_Marks.on_file_switched()
            return True
        N10X.Editor.ExecuteCommand("FindFile")
        return True

    if cmd_word in ("ene", "enew"):
        N10X.Editor.ExecuteCommand("NewTextFile")
        return True

    if cmd_word in ("bn", "bne", "bnex", "bnext"):
        N10X.Editor.ExecuteCommand("NextPanelTab")
        return True

    if cmd_word in ("bp", "bpr", "bpre", "bprev", "bprevi", "bprevio", "bpreviou", "bprevious", "bN", "bNext"):
        N10X.Editor.ExecuteCommand("PrevPanelTab")
        return True

    if cmd_word in ("bd", "bde", "bdel", "bdele", "bdelet", "bdelete"):
        if bang:
            N10X.Editor.DiscardUnsavedChanges()
        elif N10X.Editor.IsModified():
            g_Cmdline.result = "E89: No write since last change for buffer (add ! to override)"
            return True
        N10X.Editor.ExecuteCommand("CloseFile")
        return True

    if cmd_word in ("b", "bu", "buf", "buff", "buffe", "buffer"):
        if arg == "#" and g_Marks.alternate_file:
            N10X.Editor.OpenFile(g_Marks.alternate_file)
            g_Marks.on_file_switched()
            return True
        if arg.isdigit():
            open_fs = N10X.Editor.GetOpenFiles() or []
            idx = int(arg) - 1
            if 0 <= idx < len(open_fs):
                N10X.Editor.OpenFile(open_fs[idx])
                g_Marks.on_file_switched()
            return True
        if arg:
            N10X.Editor.OpenFile(_resolve_open_or_workspace_file(arg))
            g_Marks.on_file_switched()
            return True
        return False

    if cmd_word in ("ls", "buffers", "files"):
        open_fs = N10X.Editor.GetOpenFiles() or []
        cur = N10X.Editor.GetCurrentFilename()
        summary = []
        for idx, f in enumerate(open_fs):
            flag = "%" if f == cur else ("#" if f == g_Marks.alternate_file else " ")
            print(f"{idx + 1:3d} {flag} \"{f}\"")
            summary.append(f"{idx + 1}:{os.path.basename(f)}")
        g_Cmdline.result = "  ".join(summary[:6]) or "[No buffers]"
        return True

    # Splits & Tabs
    if cmd_word in ("sp", "spl", "spli", "split", "new"):
        cx, cy = get_cursor()
        N10X.Editor.ExecuteCommand("DuplicatePanel")
        N10X.Editor.ExecuteCommand("MovePanelDown")
        if cmd_word == "new":
            N10X.Editor.ExecuteCommand("NewTextFile")
        elif arg:
            N10X.Editor.OpenFile(_resolve_open_or_workspace_file(arg))
        else:
            set_cursor(cx, cy)
        return True

    if cmd_word in ("vs", "vsp", "vspl", "vspli", "vsplit", "vne", "vnew"):
        cx, cy = get_cursor()
        N10X.Editor.ExecuteCommand("DuplicatePanelRight")
        if cmd_word.startswith("vn"):
            N10X.Editor.ExecuteCommand("NewTextFile")
        elif arg:
            N10X.Editor.OpenFile(_resolve_open_or_workspace_file(arg))
        else:
            set_cursor(cx, cy)
        return True

    if cmd_word in ("clo", "clos", "close"):
        N10X.Editor.ExecuteCommand("CloseFile")
        return True

    if cmd_word in ("on", "onl", "only"):
        N10X.Editor.SetColumnCount(1)
        return True

    if cmd_word in ("tabn", "tabne", "tabnex", "tabnext"):
        N10X.Editor.ExecuteCommand("NextPanelTab")
        return True

    if cmd_word in ("tabp", "tabpr", "tabpre", "tabprev", "tabprevious", "tabN", "tabNext"):
        N10X.Editor.ExecuteCommand("PrevPanelTab")
        return True

    if cmd_word in ("tabc", "tabcl", "tabclo", "tabclos", "tabclose"):
        N10X.Editor.ExecuteCommand("CloseFile")
        return True

    if cmd_word in ("tabo", "tabon", "tabonl", "tabonly"):
        N10X.Editor.ExecuteCommand("CloseAllOtherTabs")
        return True

    if cmd_word == "tabnew":
        N10X.Editor.ExecuteCommand("NewTextFile")
        return True

    # Search Highlight / Options / Info
    if cmd_word in ("noh", "nohl", "nohls", "nohlse", "nohlsea", "nohlsear", "nohlsearc", "nohlsearch"):
        g_Search.clear_highlight()
        return True

    if cmd_word in ("se", "set"):
        return _execute_set_option(arg)

    if cmd_word in ("reg", "regi", "regis", "regist", "registe", "register", "registers", "di", "dis", "disp", "displ", "displa", "display"):
        filter_chars = set(arg.replace(" ", "")) if arg else None
        items = [('"', g_Registers.read('"')), ("0", g_Registers.yank_zero), ("-", g_Registers.small_delete)]
        for i in range(9):
            items.append((str(i + 1), g_Registers.numbered[i]))
        for k in sorted(g_Registers.named.keys()):
            items.append((k, g_Registers.named[k]))
        shown = []
        for rname, ent in items:
            if filter_chars and rname not in filter_chars:
                continue
            if ent.text:
                preview = ent.text.replace("\n", "^J")
                print(f'"{rname}   {preview[:80]}')
                shown.append(f'"{rname}={preview[:20]}')
        g_Cmdline.result = "  ".join(shown[:4]) if shown else "--- Registers empty ---"
        return True

    if cmd_word == "marks":
        f = g_Marks._cur_file()
        loc = g_Marks.local_marks.get(f, {})
        parts = [f"'{k}:L{v[1] + 1}" for k, v in sorted(loc.items())]
        for k, (gf, gx, gy) in sorted(g_Marks.global_marks.items()):
            parts.append(f"'{k}:{os.path.basename(gf)}:L{gy + 1}")
        g_Cmdline.result = "  ".join(parts) if parts else "--- No marks set ---"
        return True

    if cmd_word in ("ju", "jum", "jump", "jumps"):
        parts = [f"{os.path.basename(jf)}:L{jy + 1}" for jf, jx, jy in g_Marks.jumplist[-6:]]
        g_Cmdline.result = " -> ".join(parts) if parts else "--- Jumplist empty ---"
        return True

    if cmd_word in ("ch", "cha", "chan", "chang", "change", "changes"):
        cl = g_Marks.changelists.get(g_Marks._cur_file(), [])
        parts = [f"L{cy_i + 1}:C{cx_i + 1}" for cx_i, cy_i in cl[-6:]]
        g_Cmdline.result = " -> ".join(parts) if parts else "--- Changelist empty ---"
        return True

    # Build / Quickfix
    if cmd_word in ("mak", "make"):
        N10X.Editor.ExecuteCommand("BuildActiveWorkspace")
        return True
    if cmd_word in ("cope", "copen"):
        N10X.Editor.ExecuteCommand("ShowBuildOutput")
        return True
    if cmd_word in ("ccl", "cclo", "cclos", "cclose"):
        N10X.Editor.ExecuteCommand("CloseBuildPanel")
        return True
    if cmd_word in ("cn", "cne", "cnex", "cnext"):
        N10X.Editor.ExecuteCommand("GotoNextResult")
        return True
    if cmd_word in ("cp", "cpr", "cpre", "cprev", "cprevious", "cN", "cNext"):
        N10X.Editor.ExecuteCommand("GotoPrevResult")
        return True

    # Neovim User Commands / 10x Commands (Uppercase, e.g. :MultiplySelection 2, :RoundSelection 2, :ApproximatePowerOfTwo)
    if cmd_word[0].isupper():
        temp_rect_sel = False
        if rng is not None:
            f_cur = g_Marks._cur_file()
            vs = g_Marks.visual_start.get(f_cur)
            ve = g_Marks.visual_end.get(f_cur)
            if raw_stripped.startswith("'<,'>") and vs and ve and g_Marks.last_visual_mode == Mode.VISUAL_BLOCK:
                x1, x2 = min(vs[0], ve[0]), max(vs[0], ve[0])
                y1, y2 = min(vs[1], ve[1]), max(vs[1], ve[1])
                N10X.Editor.SetCursorRectSelect((x1, y1), (x2 + 1, y2))
                temp_rect_sel = True
            elif raw_stripped.startswith("'<,'>") and vs and ve and g_Marks.last_visual_mode == Mode.VISUAL:
                N10X.Editor.SetSelection(vs, (min(get_line_len(ve[1]), ve[0] + 1), ve[1]), cursor_index=0)
            else:
                N10X.Editor.SetSelection((0, rng[0]), (get_line_len(rng[1]), rng[1]), cursor_index=0)

        user_cmds = getattr(N10X, "_user_commands", {})
        if cmd_word in user_cmds:
            if temp_rect_sel:
                N10X._vim_ex_temp_rect = True
            try:
                if arg:
                    user_cmds[cmd_word](arg)
                else:
                    user_cmds[cmd_word]()
            finally:
                if temp_rect_sel:
                    N10X._vim_ex_temp_rect = False
                    N10X.Editor.ClearMultiCursors()
                    N10X.Editor.ClearSelection()
            return True

        try:
            err = N10X.Editor.ExecuteCommand(cmd_word if not arg else f"{cmd_word}({arg})")
            if not err:
                return True
        finally:
            if temp_rect_sel:
                N10X.Editor.ClearMultiCursors()
                N10X.Editor.ClearSelection()

    return False


# ========================================================================
# COMMAND-LINE MODE INPUT HANDLERS (:, /, ?, =)
# ========================================================================
def _update_incsearch_preview():
    if g_Cmdline.prompt not in ("/", "?") or not g_Opts.incsearch:
        return
    query = g_Cmdline.text
    origin = g_Marks.last_jump_pos or get_cursor()
    if not query:
        set_cursor(origin[0], origin[1])
        return
    fwd = g_Cmdline.prompt == "/"
    g_Search.pattern = query
    g_Search.forward = fwd
    hit = g_Search.search_next(origin, forward=fwd, count=1)
    if hit:
        set_cursor(hit[0], hit[1], allow_past_eol=(g_Cmdline.return_mode == Mode.VISUAL_BLOCK))
        g_Search.sync_10x_highlight(query, fwd, origin)
        if g_Cmdline.return_mode in (Mode.VISUAL, Mode.VISUAL_LINE, Mode.VISUAL_BLOCK):
            saved = g_Mode
            globals()["g_Mode"] = g_Cmdline.return_mode
            update_visual_selection()
            globals()["g_Mode"] = saved


def _push_history(hist: list[str], item: str):
    if not item:
        return
    if item in hist:
        hist.remove(item)
    hist.append(item)
    if len(hist) > g_Cmdline.history_limit:
        hist.pop(0)


def _cmdline_tab_complete(reverse: bool = False):
    if g_Cmdline.prompt != ":":
        return
    txt = g_Cmdline.text
    if not g_Cmdline.tab_candidates:
        if " " not in txt:
            prefix = txt.lstrip()
            g_Cmdline.tab_candidates = [c for c in _EX_COMMANDS_LIST if c.startswith(prefix)]
            if g_Cmdline.tab_candidates:
                g_Cmdline.tab_index = -1
        else:
            cmd_part, file_part = txt.split(" ", 1)
            fp_low = file_part.strip().lower()
            wfiles = N10X.Editor.GetWorkspaceFiles() or N10X.Editor.GetOpenFiles() or []
            matches = [
                os.path.basename(f) if "/" not in file_part and "\\" not in file_part else f
                for f in wfiles
                if fp_low in f.lower()
            ]
            g_Cmdline.tab_candidates = [f"{cmd_part} {m}" for m in matches[:50]]
            g_Cmdline.tab_index = -1

    if not g_Cmdline.tab_candidates:
        return
    step = -1 if reverse else 1
    g_Cmdline.tab_index = (g_Cmdline.tab_index + step) % len(g_Cmdline.tab_candidates)
    g_Cmdline.text = g_Cmdline.tab_candidates[g_Cmdline.tab_index]
    g_Cmdline.cursor_pos = len(g_Cmdline.text)


def handle_cmdline_key(key: Key) -> bool:
    global g_Mode

    if g_Cmdline.awaiting_ctrl_r:
        if _is_esc_key(key) or key == Key("C", control=True):
            g_Cmdline.awaiting_ctrl_r = False
            return True
        if key == Key("W", control=True) or key == Key("A", control=True):
            g_Cmdline.awaiting_ctrl_r = False
            w = _word_under_cursor(big=(key.key == "A"))
            if w:
                cp = g_Cmdline.cursor_pos
                g_Cmdline.text = g_Cmdline.text[:cp] + w + g_Cmdline.text[cp:]
                g_Cmdline.cursor_pos += len(w)
                _update_incsearch_preview()
            return True

    # Cancel commandline
    if _is_esc_key(key) or key == Key("C", control=True):
        if g_Cmdline.prompt in ("/", "?") and g_Marks.last_jump_pos:
            set_cursor(g_Marks.last_jump_pos[0], g_Marks.last_jump_pos[1])
        ret = g_Cmdline.return_mode
        g_Cmdline.text = ""
        g_Cmdline.for_operator = None
        if ret in (Mode.VISUAL, Mode.VISUAL_LINE, Mode.VISUAL_BLOCK):
            g_Mode = ret
            update_visual_selection()
        else:
            enter_normal_mode(pop_insert_undo=False)
            _check_ctrl_o_return()
        return True

    # Submit commandline
    if key.key in ("Enter", "Return"):
        prompt = g_Cmdline.prompt
        body = g_Cmdline.text
        for_op = g_Cmdline.for_operator
        ret_mode = g_Cmdline.return_mode
        g_Cmdline.text = ""
        g_Cmdline.for_operator = None

        if prompt == "=":
            g_Registers.expr_result = eval_vim_expr(body)
            g_Mode = Mode.NORMAL
            if for_op is not None:
                g_Pending.reg = "="
                g_Pending.count1 = for_op.count1
                g_Pending.operator = for_op.operator
            update_cursor_and_status()
            return True

        if prompt in ("/", "?"):
            fwd = prompt == "/"
            pat = body if body != "" else g_Search.pattern
            _push_history(g_Cmdline.search_history, pat)
            g_Search.pattern = pat
            g_Search.forward = fwd
            g_Search.highlight_active = True
            g_Registers.last_search = pat

            origin = g_Marks.last_jump_pos or get_cursor()
            cnt = for_op.effective_count() if for_op is not None else 1
            hit = g_Search.search_next(origin, forward=fwd, count=cnt)

            if ret_mode in (Mode.VISUAL, Mode.VISUAL_LINE, Mode.VISUAL_BLOCK):
                g_Mode = ret_mode
                if hit:
                    set_cursor(hit[0], hit[1], allow_past_eol=(ret_mode == Mode.VISUAL_BLOCK))
                update_visual_selection()
                update_cursor_and_status()
                return True

            g_Mode = Mode.NORMAL
            if hit is None:
                set_cursor(origin[0], origin[1])
                g_Cmdline.result = f"E486: Pattern not found: {pat}"
                g_CurrentCmdEvents.clear()
                update_cursor_and_status()
                return True

            if for_op is not None and for_op.operator is not None:
                set_cursor(origin[0], origin[1])
                g_Pending.reg = for_op.reg
                g_Pending.count1 = ""
                g_Pending.operator = for_op.operator
                g_Pending.motion_force = for_op.motion_force
                _apply_motion_result(MotionResult((hit[0], hit[1]), inclusive=False, is_jump=True))
                update_cursor_and_status()
                return True

            g_Marks.record_jump(origin)
            set_cursor(hit[0], hit[1])
            g_Search.sync_10x_highlight(pat, fwd, origin)
            g_CurrentCmdEvents.clear()
            _check_ctrl_o_return()
            update_cursor_and_status()
            return True

        # ':' Ex command
        _push_history(g_Cmdline.command_history, body)
        g_Mode = Mode.NORMAL
        ok = SubmitCommandline(":" + body)
        if not ok:
            g_Cmdline.result = f"E492: Not an editor command: {body}"
        g_CurrentCmdEvents.clear()
        _check_ctrl_o_return()
        update_cursor_and_status()
        return True

    # Editing keys
    if key.key == "Backspace" or key == Key("H", control=True):
        g_Cmdline.tab_candidates = []
        if len(g_Cmdline.text) == 0:
            if g_Cmdline.prompt in ("/", "?") and g_Marks.last_jump_pos:
                set_cursor(g_Marks.last_jump_pos[0], g_Marks.last_jump_pos[1])
            enter_normal_mode(pop_insert_undo=False)
            return True
        if g_Cmdline.cursor_pos > 0:
            cp = g_Cmdline.cursor_pos
            g_Cmdline.text = g_Cmdline.text[: cp - 1] + g_Cmdline.text[cp:]
            g_Cmdline.cursor_pos -= 1
            g_Cmdline.history_filter = None
            _update_incsearch_preview()
        return True

    if key.key == "Delete" or key == Key("D", control=True):
        g_Cmdline.tab_candidates = []
        cp = g_Cmdline.cursor_pos
        if cp < len(g_Cmdline.text):
            g_Cmdline.text = g_Cmdline.text[:cp] + g_Cmdline.text[cp + 1 :]
            g_Cmdline.history_filter = None
            _update_incsearch_preview()
        return True

    if key == Key("U", control=True):
        g_Cmdline.tab_candidates = []
        g_Cmdline.text = g_Cmdline.text[g_Cmdline.cursor_pos :]
        g_Cmdline.cursor_pos = 0
        _update_incsearch_preview()
        return True

    if key == Key("W", control=True):
        g_Cmdline.tab_candidates = []
        cp = g_Cmdline.cursor_pos
        s = g_Cmdline.text
        i = cp
        while i > 0 and s[i - 1] == " ":
            i -= 1
        if i > 0:
            c0 = char_class(s[i - 1])
            while i > 0 and char_class(s[i - 1]) == c0:
                i -= 1
        g_Cmdline.text = s[:i] + s[cp:]
        g_Cmdline.cursor_pos = i
        _update_incsearch_preview()
        return True

    if key == Key("R", control=True):
        g_Cmdline.awaiting_ctrl_r = True
        return True

    if key.key == "Left":
        g_Cmdline.cursor_pos = max(0, g_Cmdline.cursor_pos - 1)
        return True
    if key.key == "Right":
        g_Cmdline.cursor_pos = min(len(g_Cmdline.text), g_Cmdline.cursor_pos + 1)
        return True
    if key.key == "Home" or key == Key("B", control=True):
        g_Cmdline.cursor_pos = 0
        return True
    if key.key == "End" or key == Key("E", control=True):
        g_Cmdline.cursor_pos = len(g_Cmdline.text)
        return True

    if key.key == "Tab":
        _cmdline_tab_complete(reverse=key.shift)
        return True

    if key.key in ("Up", "Down") or key in (Key("P", control=True), Key("N", control=True)):
        is_up = key.key == "Up" or key.key == "P"
        hist = g_Cmdline.command_history if g_Cmdline.prompt == ":" else g_Cmdline.search_history
        if g_Cmdline.history_filter is None:
            g_Cmdline.history_filter = g_Cmdline.text if g_Opts.filtered_history else ""
            g_Cmdline.history_index = len(hist)
        filt = g_Cmdline.history_filter
        candidates = [h for h in hist if h.startswith(filt)] + [filt]
        if is_up:
            g_Cmdline.history_index = max(0, min(len(candidates) - 1, g_Cmdline.history_index - 1))
        else:
            g_Cmdline.history_index = min(len(candidates) - 1, g_Cmdline.history_index + 1)
        g_Cmdline.text = candidates[g_Cmdline.history_index]
        g_Cmdline.cursor_pos = len(g_Cmdline.text)
        _update_incsearch_preview()
        return True

    return False


def handle_cmdline_char(ch: str) -> bool:
    g_Cmdline.tab_candidates = []
    g_Cmdline.history_filter = None

    if g_Cmdline.awaiting_ctrl_r:
        g_Cmdline.awaiting_ctrl_r = False
        ins = g_Registers.read(ch, alternate_file=g_Marks.alternate_file).text.replace("\n", " ")
        cp = g_Cmdline.cursor_pos
        g_Cmdline.text = g_Cmdline.text[:cp] + ins + g_Cmdline.text[cp:]
        g_Cmdline.cursor_pos += len(ins)
        _update_incsearch_preview()
        return True

    cp = g_Cmdline.cursor_pos
    g_Cmdline.text = g_Cmdline.text[:cp] + ch + g_Cmdline.text[cp:]
    g_Cmdline.cursor_pos += 1
    _update_incsearch_preview()
    return True


# ========================================================================
# CENTRAL DISPATCHERS & 10X CALLBACKS
# ========================================================================
def send_key_raw(key: str, shift: bool = False, control: bool = False, alt: bool = False):
    global g_HandleKeyIntercepts
    g_HandleKeyIntercepts = False
    try:
        N10X.Editor.SendKey(key, shift, control, alt)
    finally:
        g_HandleKeyIntercepts = True


def send_char_raw(ch: str):
    global g_HandleCharKeyIntercepts
    g_HandleCharKeyIntercepts = False
    try:
        N10X.Editor.SendCharKey(ch)
    finally:
        g_HandleCharKeyIntercepts = True


def _detect_external_cursor_move():
    """Keep curswant in sync if 10x or mouse moved the cursor outside Vim motions."""
    global g_PrevEditorPos, g_Curswant
    cur = N10X.Editor.GetCursorPos()
    if cur != g_PrevEditorPos:
        g_Curswant = cur[0]
        g_PrevEditorPos = cur


def dispatch_key(key: Key, from_replay: bool = False) -> bool:
    global g_HandlingKey
    if g_HandlingKey and not from_replay:
        return False

    prev_handling = g_HandlingKey
    g_HandlingKey = True
    try:
        if g_Mode == Mode.SUSPENDED:
            if key == Key("F12", control=True, shift=True):
                N10X.Editor.OverrideSetting("ReverseFindSelection", "true")
                enter_normal_mode(pop_insert_undo=False)
                return True
            return False

        _detect_external_cursor_move()

        if g_Mode in (Mode.INSERT, Mode.REPLACE):
            if g_Recorder.recording_change and not from_replay:
                g_Recorder.record_change_event("key", key)
            suppressed = handle_insert_key(key)
            if from_replay and not suppressed:
                send_key_raw(key.key, key.shift, key.control, key.alt)
                suppressed = True
            update_cursor_and_status()
            return suppressed

        if g_Mode == Mode.COMMANDLINE:
            if g_Recorder.recording_change and not from_replay:
                g_Recorder.record_change_event("key", key)
            elif not from_replay and g_Cmdline.for_operator is not None:
                g_CurrentCmdEvents.append(("key", key))
            suppressed = handle_cmdline_key(key)
            update_cursor_and_status()
            return suppressed

        # VimUser override for Normal / Visual modes
        vuser = _get_vim_user()
        if not from_replay and vuser is not None:
            ures = vuser.UserHandleCommandModeKey(key)
            if ures == UserHandledResult.HANDLED:
                if not key.control and not key.alt and (len(key.key) == 1 or key.key == "Space"):
                    globals()["g_SuppressNextUserChar"] = True
                return True
            if ures == UserHandledResult.PASS_TO_10X:
                if not key.control and not key.alt and (len(key.key) == 1 or key.key == "Space"):
                    globals()["g_SuppressNextUserChar"] = True
                return False

        # Ignore pure modifier key presses so we don't corrupt pending state or AltGr
        if key.key in ("Shift", "Control", "Alt"):
            return False

        # Only record non-plain keys in g_CurrentCmdEvents (plain printable keys arrive via dispatch_char!)
        is_special_or_ctrl = (
            key.control
            or key.alt
            or len(key.key) > 1
        ) and key.key != "Space"
        if is_special_or_ctrl and not from_replay:
            g_CurrentCmdEvents.append(("key", key))

        if in_visual_mode():
            handled, pass_through = handle_visual_key(key)
            update_visual_selection()
        else:
            handled, pass_through = handle_normal_key(key)

        update_cursor_and_status()
        return not pass_through
    finally:
        g_HandlingKey = prev_handling


def dispatch_char(ch: str, from_replay: bool = False) -> bool:
    if not from_replay and globals().get("g_SuppressNextUserChar", False):
        globals()["g_SuppressNextUserChar"] = False
        return True

    if g_Mode == Mode.SUSPENDED:
        return False

    _detect_external_cursor_move()

    if g_Mode in (Mode.INSERT, Mode.REPLACE):
        if g_Recorder.recording_change and not from_replay:
            g_Recorder.record_change_event("char", ch)
        suppressed = handle_insert_char(ch)
        if from_replay and not suppressed:
            send_char_raw(ch)
            suppressed = True
        update_cursor_and_status()
        return suppressed

    if g_Mode == Mode.COMMANDLINE:
        if g_Recorder.recording_change and not from_replay:
            g_Recorder.record_change_event("char", ch)
        elif not from_replay and g_Cmdline.for_operator is not None:
            g_CurrentCmdEvents.append(("char", ch))
        handle_cmdline_char(ch)
        update_cursor_and_status()
        return True

    # VimUser character override for Normal / Visual modes (e.g. <Space> leader chords)
    vuser = _get_vim_user()
    if not from_replay and vuser is not None and hasattr(vuser, "UserHandleCommandModeChar"):
        ures = vuser.UserHandleCommandModeChar(ch)
        if ures == UserHandledResult.HANDLED:
            return True
        if ures == UserHandledResult.PASS_TO_10X:
            return False

    if not from_replay:
        # Don't record '.' or 'q' or '@' macro invocations into dot-repeat buffer
        if not (g_Pending.display_str() == "" and ch in (".", "u", "q", "@", "Q")):
            g_CurrentCmdEvents.append(("char", ch))

    if in_visual_mode():
        handle_visual_char(ch)
        update_visual_selection()
    else:
        handle_normal_char(ch)

    update_cursor_and_status()
    return True


# --- 10x Registered Callbacks ---
def OnInterceptKey(key: str, shift: bool, control: bool, alt: bool) -> bool:
    if not g_HandleKeyIntercepts or getattr(N10X, "_modal_input_active", False):
        return False
    if not N10X.Editor.TextEditorHasFocus():
        return False

    k = Key(key, shift, control, alt)
    if g_Recorder.recording_reg != "" and k.key not in ("Shift", "Control", "Alt"):
        is_special = k.control or k.alt or (len(k.key) > 1 and k.key != "Space")
        if is_special:
            g_Recorder.current_macro_buf.append(("key", k))

    return dispatch_key(k, from_replay=False)


def OnInterceptCharKey(ch: str) -> bool:
    if not g_HandleCharKeyIntercepts or getattr(N10X, "_modal_input_active", False):
        return False
    if not N10X.Editor.TextEditorHasFocus():
        return False
    if not ch or ord(ch[0]) < 32 or ord(ch[0]) == 127:
        return g_Mode not in (Mode.INSERT, Mode.SUSPENDED)

    if g_Recorder.recording_reg != "":
        g_Recorder.current_macro_buf.append(("char", ch))

    return dispatch_char(ch, from_replay=False)


def OnFileLosingFocus():
    global g_Mode, g_VisualDollar
    _clear_exit_insert_timer()
    if g_Mode == Mode.SUSPENDED or g_Mode == Mode.NORMAL:
        return
    if in_visual_mode():
        # Preserve the highlighted region on cursor 0 so 10x Command Panel (Ctrl+Shift+X) commands see the selection!
        save_visual_marks()
        s, e = _visual_bounds()
        vmode = g_Mode
        dollar = g_VisualDollar
        g_VisualDollar = False
        g_Mode = Mode.NORMAL
        g_Pending.reset()
        N10X.Editor.ClearMultiCursors()
        if vmode == Mode.VISUAL_BLOCK:
            max_r = max((get_line_len(y) for y in range(s[1], e[1] + 1)), default=0) if dollar else e[0] + 1
            N10X.Editor.SetCursorRectSelect((s[0], s[1]), (max_r, e[1]))
        elif vmode == Mode.VISUAL_LINE:
            if e[1] >= get_max_y():
                N10X.Editor.SetSelection((0, s[1]), (get_line_len(e[1]), e[1]), cursor_index=0)
            else:
                N10X.Editor.SetSelection((0, s[1]), (0, e[1] + 1), cursor_index=0)
        else:
            N10X.Editor.SetSelection(s, (min(get_line_len(e[1]), e[0] + 1), e[1]), cursor_index=0)
        update_cursor_and_status()
        return
    enter_normal_mode(pop_insert_undo=True)


def OnFileOpened():
    g_Marks.on_file_switched()


def OnMouseSelectStarted(pos):
    global g_VisualAnchor
    if g_Mode != Mode.SUSPENDED:
        g_VisualAnchor = pos
    return False


def OnMouseSelectFinished(pos):
    global g_Mode, g_VisualAnchor
    if g_Mode == Mode.SUSPENDED:
        return
    # Do not collapse multi-cursor Alt+Drag selections into single-cursor Visual mode
    if N10X.Editor.GetCursorCount() > 1 or getattr(N10X, "_rect_drag_active", False):
        return
    s_sel, e_sel = N10X.Editor.GetSelectionStart(), N10X.Editor.GetSelectionEnd()
    if s_sel != e_sel:
        g_Mode = Mode.VISUAL
        g_VisualAnchor = s_sel
        end_inc = (max(0, e_sel[0] - 1), e_sel[1]) if e_sel[0] > 0 else e_sel
        set_cursor(end_inc[0], end_inc[1])
        update_visual_selection()
        update_cursor_and_status()


def HandleCommandPanelCommand(command: str) -> bool:
    if command.startswith(":"):
        return SubmitCommandline(command)
    return False


# Backward-compatible public entrypoints
def EnterCommandMode(pop_undo_group: bool = True):
    enter_normal_mode(pop_insert_undo=pop_undo_group)


def EnterInsertMode():
    enter_insert_mode()


def EnterVisualMode(mode: int = Mode.VISUAL):
    enter_visual_mode(mode)


def EnableVim():
    seq = N10X.Editor.GetSetting("VimExitInsertModeCharSequence")
    if seq:
        if 2 <= len(seq) <= 3:
            g_Opts.exit_insert_seq = seq
        else:
            g_Opts.exit_insert_seq = None
            print("[vim] VimExitInsertModeCharSequence must be 2 or 3 characters")
    else:
        g_Opts.exit_insert_seq = None

    enable_vim                  = GetSettingBool("Vim", default_value="false")
    g_Opts.smartcase            = GetSettingBool("VimSmartCaseEnabled", default_value="true")
    g_Opts.ignorecase           = GetSettingBool("VimIgnoreCase", default_value="false")
    g_Opts.use_10x_command_panel = GetSettingBool("VimUse10xCommandPanel", default_value="false")
    g_Opts.use_10x_find_panel   = GetSettingBool("VimUse10xFindPanel", default_value="false")
    g_Opts.filtered_history     = GetSettingBool("VimCommandlineFilteredHistory", default_value="true")
    g_Opts.display_scope_name   = GetSettingBool("VimDisplayCurrentScopeName", default_value="true")

    # Default to clipboard=unnamedplus unless explicitly disabled in settings
    if GetSettingBool("VimClipboardUnnamedPlus", default_value="true"):
        g_Opts.clipboard = "unnamedplus"
    else:
        g_Opts.clipboard = ""

    if g_Opts.vim_enabled != enable_vim:
        g_Opts.vim_enabled = enable_vim
        if enable_vim:
            N10X._vim_runtime = sys.modules[__name__]
            print("[nvim] Enabling 1-to-1 Neovim mode")
            N10X.Editor.AddOnInterceptCharKeyFunction(OnInterceptCharKey)
            N10X.Editor.AddOnInterceptKeyFunction(OnInterceptKey)
            N10X.Editor.AddOnFileLosingFocusFunction(OnFileLosingFocus)
            N10X.Editor.AddOnFileOpenedFunction(OnFileOpened)
            N10X.Editor.AddMouseSelectStartedFunction(OnMouseSelectStarted)
            N10X.Editor.AddMouseSelectFinishedFunction(OnMouseSelectFinished)
            N10X.Editor.OverrideSetting("ReverseFindSelection", "true")
            g_Marks.on_file_switched()
            enter_normal_mode(pop_insert_undo=False)
        else:
            print("[nvim] Disabling Neovim mode")
            close_all_undo_groups()
            globals()["g_Mode"] = Mode.INSERT
            N10X.Editor.ResetCursorMode()
            N10X.Editor.SetStatusBarText("")
            N10X.Editor.RemoveOnInterceptCharKeyFunction(OnInterceptCharKey)
            N10X.Editor.RemoveOnInterceptKeyFunction(OnInterceptKey)
            N10X.Editor.RemoveOnFileLosingFocusFunction(OnFileLosingFocus)
            N10X.Editor.RemoveOnFileOpenedFunction(OnFileOpened)
            N10X.Editor.RemoveMouseSelectStartedFunction(OnMouseSelectStarted)
            N10X.Editor.RemoveMouseSelectFinishedFunction(OnMouseSelectFinished)
            N10X.Editor.RemoveSettingOverride("ReverseFindSelection")


def OnSettingsChanged():
    EnableVim()


def InitialiseVim():
    EnableVim()


if __name__ == "__main__":
    N10X._vim_runtime = sys.modules[__name__]
    N10X.Editor.AddOnSettingsChangedFunction(OnSettingsChanged)
    N10X.Editor.AddCommandPanelHandlerFunction(HandleCommandPanelCommand)
    N10X.Editor.CallOnMainThread(InitialiseVim)
