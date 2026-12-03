import sys
import N10X
from Vim import UserHandledResult, Key

#------------------------------------------------------------------------
# VimUser - Personal Neovim Leader Keybindings (<Space>) for CustomUtils
# Keeps Vim.py vanilla while exposing 2-keystroke chords in Normal & Visual modes.
#------------------------------------------------------------------------
_leader_pending = False

_LEADER_HELP = (
    "<Space>: [j]ump [a]lign [A]norm+align [n]orm [m]ul [x]math "
    "[r]ound [2]pow2 [s]tats [i]nc [c]lean2if [o]utline [t]odo [T]able | Esc"
)

# Map second character after <Space> -> CustomUtils function name
_LEADER_ACTIONS = {
    "j": "JumpToChar",
    "a": "AlignBy",
    "A": "NormalizeAndAlign",
    "n": "NormalizeWhitespace",
    "m": "MultiplySelection",
    "x": "MathSelection",
    "r": "RoundSelection",
    "2": "ApproximatePowerOfTwo",
    "s": "StatsSelection",
    "i": "IncrementList",
    "c": "Clean2ifFile",
    "o": "JumpTo2ifSection",
    "t": "ToggleCheckbox",
    "T": "FormatMarkdownTables",
}


def _get_vim_mod():
    return sys.modules.get("Vim")


def _get_custom_utils():
    cu = sys.modules.get("CustomUtils")
    if cu is None:
        try:
            import CustomUtils as cu
        except Exception:
            return None
    return cu


def _cancel_leader():
    global _leader_pending
    _leader_pending = False
    vim_mod = _get_vim_mod()
    if vim_mod is not None and hasattr(vim_mod, "update_cursor_and_status"):
        vim_mod.update_cursor_and_status()


"""
Key handler for Normal / Visual modes (handles Esc / non-printable cancel while <Space> leader is pending)
"""
def UserHandleCommandModeKey(key: Key) -> UserHandledResult:
    if not _leader_pending:
        return UserHandledResult.UNHANDLED

    # Ignore bare modifier presses so Shift+<key> chords like <Space>A or <Space>T work
    if key.key in ("Shift", "Control", "Alt"):
        return UserHandledResult.UNHANDLED

    if key.key == "Escape" or (key.control and key.key.upper() in ("C", "OPENBRACKET")):
        _cancel_leader()
        return UserHandledResult.HANDLED

    # Cancel leader on non-printable/chorded keys; allow printable keys through to UserHandleCommandModeChar
    if key.control or key.alt or (len(key.key) > 1 and key.key != "Space"):
        _cancel_leader()
        return UserHandledResult.HANDLED

    return UserHandledResult.UNHANDLED


"""
Character handler for Normal / Visual modes (<Space> leader prefix + 2nd-key dispatch)
"""
def UserHandleCommandModeChar(ch: str) -> UserHandledResult:
    global _leader_pending
    vim_mod = _get_vim_mod()

    if not _leader_pending:
        if ch == " ":
            # Never hijack <Space> when Vim has a pending prefix/operator/count (e.g. [<Space>, ]<Space>, f<Space>, d<Space>)
            if vim_mod is not None:
                pending = getattr(vim_mod, "g_Pending", None)
                if pending is not None and pending.display_str() != "":
                    return UserHandledResult.UNHANDLED
            _leader_pending = True
            N10X.Editor.SetStatusBarText(_LEADER_HELP)
            return UserHandledResult.HANDLED
        return UserHandledResult.UNHANDLED

    _leader_pending = False
    fn_name = _LEADER_ACTIONS.get(ch)
    if fn_name:
        cu = _get_custom_utils()
        fn = getattr(cu, fn_name, None) if cu is not None else None
        if callable(fn):
            fn()
            return UserHandledResult.HANDLED

    if vim_mod is not None and hasattr(vim_mod, "update_cursor_and_status"):
        vim_mod.update_cursor_and_status()
    return UserHandledResult.HANDLED


"""
Key handler for insert mode
"""
def UserHandleInsertModeKey(key: Key) -> UserHandledResult:
    return UserHandledResult.UNHANDLED


"""
Command handler for commandline mode, e.g. :q, :w, etc.
"""
def UserHandleCommandline(command) -> UserHandledResult:
    return UserHandledResult.UNHANDLED
