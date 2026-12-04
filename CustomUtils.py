import sys
import N10X
import re
import os

N10X._custom_utils_runtime = sys.modules[__name__]


def _get_vim_mod():
    """Returns the live active Vim runtime (whether loaded in __main__ by 10x or as module 'Vim')."""
    return getattr(N10X, "_vim_runtime", None) or sys.modules.get("Vim")

# ========================================================================
# PRE-COMPILED REGULAR EXPRESSIONS (Optimized for Speed)
# ========================================================================
RE_EMPTY_CHECK = re.compile(r"^(\s*)-\s\[\s\]\s(.*)")
RE_FULL_CHECK  = re.compile(r"^(\s*)-\s\[x\]\s(.*)", re.IGNORECASE)
RE_BULLET      = re.compile(r"^(\s*)-\s(.*)")
RE_LEADING_WS  = re.compile(r"^(\s*)(.*)")
RE_REMOVE_CB   = re.compile(r"^(\s*)-\s(?:\[[\sxX]\]\s)?")
RE_WORDS       = re.compile(r"\w+")
RE_MULTI_SPACE = re.compile(r"[ \t]+")
RE_NUMBER      = re.compile(r"\d+")
RE_SOLO_HASH   = re.compile(r"^[ \t]*#[ \t]*$")


def _normalize_line_slice(line_clean, c1, c2):
    """
    Collapses multiple spaces/tabs inside line_clean[c1:c2] into single spaces,
    strictly preserving leading indentation when the slice covers the start of the line's text.
    Returns (new_line_clean, new_c2).
    """
    c1 = max(0, min(len(line_clean), c1))
    c2 = max(c1, min(len(line_clean), c2))
    prefix = line_clean[:c1]
    selected = line_clean[c1:c2]
    suffix = line_clean[c2:]

    if prefix == "" or prefix.isspace():
        m = RE_LEADING_WS.match(selected)
        lead_in_sel, rest_sel = m.groups()
        collapsed = RE_MULTI_SPACE.sub(" ", rest_sel)
        if suffix == "":
            collapsed = collapsed.rstrip(" \t")
        norm_sel = lead_in_sel + collapsed
    else:
        collapsed = RE_MULTI_SPACE.sub(" ", selected)
        if suffix == "":
            collapsed = collapsed.rstrip(" \t")
        norm_sel = collapsed

    return prefix + norm_sel + suffix, c1 + len(norm_sel)


# ========================================================================
# WHITESPACE NORMALIZATION
# ========================================================================
def NormalizeWhitespace():
    """
    Collapses multiple horizontal spaces/tabs into a single space across ANY selection
    (single-line, multi-line, rectangular, multi-cursor, or Vim Visual / Visual-Line / Visual-Block),
    or on the active cursor line(s) when nothing is selected.
    Strictly preserves leading indentation and keeps the selection active afterward.
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return
    vim_mod = _get_vim_mod()
    in_vim_visual = bool(vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)())

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()

    try:
        # 1. Active Vim Visual / Visual-Line / Visual-Block selection
        if in_vim_visual:
            s, e = vim_mod._visual_bounds()
            vmode = vim_mod.g_Mode
            dollar = getattr(vim_mod, "g_VisualDollar", False)
            last_new_c2 = e[0]

            for y in range(s[1], e[1] + 1):
                if not (0 <= y < line_count):
                    continue
                raw_line = N10X.Editor.GetLine(y)
                if not raw_line:
                    continue
                line_clean = raw_line.rstrip("\r\n")
                eol = raw_line[len(line_clean):]

                if vmode == vim_mod.Mode.VISUAL_BLOCK:
                    c1 = min(s[0], len(line_clean))
                    c2 = len(line_clean) if dollar else min(len(line_clean), e[0] + 1)
                elif vmode == vim_mod.Mode.VISUAL_LINE:
                    c1, c2 = 0, len(line_clean)
                else:
                    c1 = s[0] if y == s[1] else 0
                    c2 = min(len(line_clean), e[0] + 1) if y == e[1] else len(line_clean)

                new_clean, new_c2 = _normalize_line_slice(line_clean, c1, c2)
                if new_clean != line_clean:
                    N10X.Editor.SetLine(y, new_clean + eol)
                if y == e[1]:
                    last_new_c2 = max(0, new_c2 - 1)

            # Keep the Vim visual selection active across the normalized range so follow-up commands (e.g. AlignBy) work immediately
            if vmode == vim_mod.Mode.VISUAL:
                vim_mod.g_VisualAnchor = s
                vim_mod.set_cursor(last_new_c2, e[1])
            elif vmode == vim_mod.Mode.VISUAL_LINE:
                vim_mod.g_VisualAnchor = (0, s[1])
                vim_mod.set_cursor(0, e[1])
            vim_mod.update_visual_selection()
            vim_mod.update_cursor_and_status()
            return

        # 2. Check rectangular selection or native 10x single/multi-cursor selections
        rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
        if rect_sel is not None:
            (sx, sy), (ex, ey) = rect_sel
            y1, y2 = min(sy, ey), max(sy, ey)
            x1, x2 = min(sx, ex), max(sx, ex)
            max_new_x2 = x1
            for y in range(y1, y2 + 1):
                if 0 <= y < line_count:
                    raw_line = N10X.Editor.GetLine(y)
                    if not raw_line:
                        continue
                    line_clean = raw_line.rstrip("\r\n")
                    eol = raw_line[len(line_clean):]
                    new_clean, new_c2 = _normalize_line_slice(line_clean, x1, x2)
                    if new_clean != line_clean:
                        N10X.Editor.SetLine(y, new_clean + eol)
                    max_new_x2 = max(max_new_x2, new_c2)
            N10X.Editor.SetCursorRectSelect((x1, y1), (max_new_x2, y2))
            return

        cursor_cnt = max(1, N10X.Editor.GetCursorCount())
        cursor_selections = []
        for idx in range(cursor_cnt):
            sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
            if sp != ep:
                if (sp[1], sp[0]) > (ep[1], ep[0]):
                    sp, ep = ep, sp
                cursor_selections.append((idx, sp, ep))

        if cursor_selections:
            # Group slices per line so multi-cursor selections on the same line apply right-to-left cleanly
            per_line_ops = {}  # y -> list of (c1, c2, cursor_idx, is_end_line)
            updated_ends = {}  # cursor_idx -> (new_ex, ey)

            for idx, sp, ep in cursor_selections:
                sy, ey = sp[1], ep[1]
                ends_at_col0 = (ey > sy and ep[0] == 0)
                eff_ey = (ey - 1) if ends_at_col0 else ey
                if ends_at_col0:
                    updated_ends[idx] = (0, ey)
                for y in range(sy, eff_ey + 1):
                    if 0 <= y < line_count:
                        raw_line = N10X.Editor.GetLine(y) or ""
                        line_clean = raw_line.rstrip("\r\n")
                        c1 = sp[0] if y == sy else 0
                        c2 = ep[0] if (y == ey and not ends_at_col0) else len(line_clean)
                        per_line_ops.setdefault(y, []).append((c1, c2, idx, y == ey and not ends_at_col0))

            for y in sorted(per_line_ops.keys()):
                raw_line = N10X.Editor.GetLine(y)
                if not raw_line:
                    continue
                line_clean = raw_line.rstrip("\r\n")
                eol = raw_line[len(line_clean):]
                cur_str = line_clean

                for c1, c2, idx, is_end in sorted(per_line_ops[y], key=lambda item: item[0], reverse=True):
                    cur_str, new_c2 = _normalize_line_slice(cur_str, c1, c2)
                    if is_end:
                        updated_ends[idx] = (new_c2, y)

                if cur_str != line_clean:
                    N10X.Editor.SetLine(y, cur_str + eol)

            # Restore selections across all active cursors so follow-up operations see the exact normalized selection
            for idx, sp, ep in cursor_selections:
                new_ep = updated_ends.get(idx, ep)
                N10X.Editor.SetSelection(sp, new_ep, cursor_index=idx)
            return

        # 3. Fallback: No active selection -> Normalize current cursor line(s) after indentation
        lines = {N10X.Editor.GetCursorPos(i)[1] for i in range(cursor_cnt)}
        for y in sorted(lines):
            if not (0 <= y < line_count):
                continue
            raw_line = N10X.Editor.GetLine(y)
            if not raw_line:
                continue
            line_clean = raw_line.rstrip("\r\n")
            eol = raw_line[len(line_clean):]
            new_clean, _ = _normalize_line_slice(line_clean, 0, len(line_clean))
            if new_clean != line_clean:
                N10X.Editor.SetLine(y, new_clean + eol)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()


# ========================================================================
# CHECKBOX UTILITIES (Selection, Multi-Cursor & Vim Visual Friendly)
# ========================================================================
def _get_unique_cursor_lines():
    return sorted({N10X.Editor.GetCursorPos(i)[1] for i in range(N10X.Editor.GetCursorCount())})

def ToggleCheckbox():
    if N10X.Editor.GetLineCount() <= 0:
        return

    target_lines, restore_single_sel, used_vim_visual = _collect_comment_target_lines()
    if not target_lines:
        return

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for line_index in target_lines:
            line_text = N10X.Editor.GetLine(line_index)
            if line_text is None:
                continue

            line_clean = line_text.rstrip('\r\n')
            eol = line_text[len(line_clean):]

            if RE_EMPTY_CHECK.match(line_clean):
                new_line = line_clean.replace("[ ]", "[x]", 1)
            elif RE_FULL_CHECK.match(line_clean):
                new_line = RE_FULL_CHECK.sub(r"\1- [ ] \2", line_clean)
            elif RE_BULLET.match(line_clean):
                new_line = line_clean.replace("- ", "- [ ] ", 1)
            else:
                whitespace, content = RE_LEADING_WS.match(line_clean).groups()
                new_line = f"{whitespace}- [ ] {content}"

            if new_line != line_clean:
                N10X.Editor.SetLine(line_index, new_line + eol)

        if restore_single_sel and not used_vim_visual:
            sp, ep = restore_single_sel
            end_len = len((N10X.Editor.GetLine(ep[1]) or "").rstrip("\r\n"))
            new_ex = min(end_len, ep[0]) if ep[0] > 0 else 0
            N10X.Editor.SetSelection(sp, (new_ex, ep[1]), cursor_index=0)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

def RemoveCheckbox():
    if N10X.Editor.GetLineCount() <= 0:
        return

    target_lines, restore_single_sel, used_vim_visual = _collect_comment_target_lines()
    if not target_lines:
        return

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for line_index in target_lines:
            line_text = N10X.Editor.GetLine(line_index)
            if line_text is None:
                continue
            line_clean = line_text.rstrip('\r\n')
            eol = line_text[len(line_clean):]
            new_line = RE_REMOVE_CB.sub(r"\1", line_clean)
            if new_line != line_clean:
                N10X.Editor.SetLine(line_index, new_line + eol)

        if restore_single_sel and not used_vim_visual:
            sp, ep = restore_single_sel
            end_len = len((N10X.Editor.GetLine(ep[1]) or "").rstrip("\r\n"))
            new_ex = min(end_len, ep[0]) if ep[0] > 0 else 0
            N10X.Editor.SetSelection(sp, (new_ex, ep[1]), cursor_index=0)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()


# ========================================================================
# MARKDOWN TABLE FORMATTER
# ========================================================================
def _is_md_table_line(text):
    s = text.strip()
    return len(s) >= 2 and s.startswith('|') and s.endswith('|')


def _compute_md_table_edits(start_y, end_y):
    """
    Computes formatted lines for a Markdown table spanning [start_y..end_y].
    Preserves line endings, leading indentation, and separator alignment colons
    (:---, :---:, ---:). Returns list of (y, new_full_line) for lines that changed.
    """
    raw_lines = []
    raw_rows = []
    is_separator_row = {}
    col_align = {}  # col_idx -> 'default' | 'left' | 'right' | 'center'
    max_num_columns = 0

    for idx, y in enumerate(range(start_y, end_y + 1)):
        raw = N10X.Editor.GetLine(y) or ""
        line_clean = raw.rstrip("\r\n")
        eol = raw[len(line_clean):]
        stripped = line_clean.strip()
        indent = line_clean[: len(line_clean) - len(line_clean.lstrip(" \t"))]
        raw_lines.append((y, line_clean, eol, indent))

        inner = stripped[1:-1]
        cells = [cell.strip() for cell in inner.split('|')]
        is_sep = bool(cells) and all(bool(c) and all(ch in '-: ' for ch in c) and '-' in c for c in cells)
        is_separator_row[idx] = is_sep

        if is_sep:
            for col_idx, cell in enumerate(cells):
                c = cell.replace(" ", "")
                starts_c = c.startswith(":")
                ends_c = c.endswith(":")
                if starts_c and ends_c:
                    col_align[col_idx] = "center"
                elif ends_c:
                    col_align[col_idx] = "right"
                elif starts_c:
                    col_align[col_idx] = "left"
                else:
                    col_align.setdefault(col_idx, "default")

        raw_rows.append(cells)
        if len(cells) > max_num_columns:
            max_num_columns = len(cells)

    if max_num_columns == 0:
        return []

    max_col_widths = [3] * max_num_columns
    for idx, cells in enumerate(raw_rows):
        if len(cells) < max_num_columns:
            cells.extend([""] * (max_num_columns - len(cells)))
        if not is_separator_row[idx]:
            for col_idx, cell in enumerate(cells):
                if len(cell) > max_col_widths[col_idx]:
                    max_col_widths[col_idx] = len(cell)

    edits = []
    for idx, (y, line_clean, eol, indent) in enumerate(raw_lines):
        cells = raw_rows[idx]
        if is_separator_row[idx]:
            formatted = []
            for col in range(max_num_columns):
                w = max_col_widths[col]
                al = col_align.get(col, "default")
                if al == "center":
                    formatted.append(":" + "-" * max(1, w) + ":")
                elif al == "right":
                    formatted.append("-" * (w + 1) + ":")
                elif al == "left":
                    formatted.append(":" + "-" * (w + 1))
                else:
                    formatted.append("-" * (w + 2))
        else:
            formatted = []
            for col in range(max_num_columns):
                w = max_col_widths[col]
                al = col_align.get(col, "default")
                if al == "right":
                    formatted.append(f" {cells[col].rjust(w)} ")
                elif al == "center":
                    formatted.append(f" {cells[col].center(w)} ")
                else:
                    formatted.append(f" {cells[col].ljust(w)} ")

        new_clean = indent + "|" + "|".join(formatted) + "|"
        if new_clean != line_clean:
            edits.append((y, new_clean + eol))

    return edits


def FormatMarkdownTables(silent_if_outside=False, format_all=False):
    if not N10X.Editor.TextEditorHasFocus():
        return

    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return

    table_ranges = []
    if format_all:
        in_fence = False
        fence_char = ""
        y = 0
        while y < line_count:
            line = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
            s = line.lstrip(" \t")
            if s.startswith("```") or s.startswith("~~~"):
                fc = s[0]
                if not in_fence:
                    in_fence = True
                    fence_char = fc
                elif fc == fence_char:
                    in_fence = False
                y += 1
                continue
            if not in_fence and _is_md_table_line(line):
                sy = y
                while y + 1 < line_count and _is_md_table_line((N10X.Editor.GetLine(y + 1) or "").rstrip("\r\n")):
                    y += 1
                if y > sy or "|" in line.strip()[1:-1]:
                    table_ranges.append((sy, y))
            y += 1
    else:
        _, current_y = N10X.Editor.GetCursorPos()
        current_line_text = (N10X.Editor.GetLine(current_y) or "").rstrip("\r\n")
        if not _is_md_table_line(current_line_text):
            if not silent_if_outside:
                N10X.Editor.SetStatusBarText("Not inside a Markdown table block.")
            return
        start_y = current_y
        while start_y > 0 and _is_md_table_line((N10X.Editor.GetLine(start_y - 1) or "").rstrip("\r\n")):
            start_y -= 1
        end_y = current_y
        while end_y < line_count - 1 and _is_md_table_line((N10X.Editor.GetLine(end_y + 1) or "").rstrip("\r\n")):
            end_y += 1
        table_ranges.append((start_y, end_y))

    all_edits = []
    for sy, ey in table_ranges:
        all_edits.extend(_compute_md_table_edits(sy, ey))

    if not all_edits:
        if not silent_if_outside:
            N10X.Editor.SetStatusBarText("Markdown table already formatted.")
        return

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for y, full_line in all_edits:
            N10X.Editor.SetLine(y, full_line)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    if not silent_if_outside:
        N10X.Editor.SetStatusBarText("Table auto-completed and formatted!")

def OnPreSave(filename):
    if filename and filename.lower().endswith((".md", ".markdown")):
        FormatMarkdownTables(silent_if_outside=True, format_all=True)

N10X.Editor.AddPreFileSaveFunction(OnPreSave)


# ========================================================================
# SCROLL MARGINS
# ========================================================================
import time as _cu_time

SCROLL_MARGIN = 10

def force_margins():
    if not N10X.Editor.TextEditorHasFocus():
        return
    if getattr(N10X, "_modal_input_active", False):
        return

    margin = SCROLL_MARGIN
    vim_mod = _get_vim_mod()
    if vim_mod is not None and getattr(vim_mod, "g_Opts", None) and vim_mod.g_Opts.vim_enabled:
        if (_cu_time.monotonic() - getattr(vim_mod, "_last_explicit_scroll_ts", 0.0)) < 0.25:
            return
        vim_so = getattr(vim_mod.g_Opts, "scrolloff", 0)
        if vim_so > 0:
            margin = vim_so

    _, cursor_y = N10X.Editor.GetCursorPos()
    scroll_top_y = N10X.Editor.GetScrollLine()
    visible_lines = N10X.Editor.GetVisibleLineCount()

    if visible_lines <= margin * 2:
        return

    scroll_bottom_y = scroll_top_y + visible_lines

    if cursor_y < (scroll_top_y + margin):
        new_scroll_top = max(0, cursor_y - margin)
        if new_scroll_top != scroll_top_y:
            N10X.Editor.SetScrollLine(new_scroll_top)

    elif cursor_y > (scroll_bottom_y - margin - 1):
        max_scroll = max(0, N10X.Editor.GetLineCount() - visible_lines)
        new_scroll_top = min(max_scroll, cursor_y - visible_lines + margin + 1)
        if new_scroll_top > scroll_top_y:
            N10X.Editor.SetScrollLine(new_scroll_top)

N10X.Editor.AddCursorMovedFunction(force_margins)


# ========================================================================
# UNIFIED BRACE & BRACKET SELECTION
# ========================================================================
BRACE_MAP   = {'{': '}'}
BRACKET_MAP = {'[': ']', '(': ')'}

def _find_matching_close(start_x, start_y, open_char, close_char, line_count):
    nest_level = 1
    for y in range(start_y, line_count):
        line_text = N10X.Editor.GetLine(y)
        x_start = start_x if y == start_y else 0
        for x in range(x_start, len(line_text)):
            char = line_text[x]
            if char == open_char:
                nest_level += 1
            elif char == close_char:
                nest_level -= 1
                if nest_level == 0:
                    return (x, y)
    return None

def _find_enclosing_pair(start_x, start_y, pair_map, line_count):
    reverse_nest = {close_c: 0 for close_c in pair_map.values()}

    for y in range(start_y, -1, -1):
        line_text = N10X.Editor.GetLine(y)
        x_start = (start_x - 1) if y == start_y else (len(line_text) - 1)
        
        for x in range(x_start, -1, -1):
            char = line_text[x]
            if char in reverse_nest:
                reverse_nest[char] += 1
            elif char in pair_map:
                close_char = pair_map[char]
                if reverse_nest[close_char] > 0:
                    reverse_nest[close_char] -= 1
                else:
                    open_pos = (x + 1, y)
                    match_pos = _find_matching_close(x + 1, y, char, close_char, line_count)
                    if match_pos and (match_pos[1], match_pos[0]) > (start_y, start_x):
                        return open_pos, match_pos, char, close_char
    return None

def _select_inside_pairs(pair_map, label):
    if not N10X.Editor.GetCurrentFilename():
        return

    start_x, start_y = N10X.Editor.GetCursorPos()
    line_count = N10X.Editor.GetLineCount()

    # Priority 1: Already inside a pair
    enclosing = _find_enclosing_pair(start_x, start_y, pair_map, line_count)
    if enclosing:
        open_pos, close_pos, open_char, close_char = enclosing
        N10X.Editor.SetSelection(open_pos, close_pos, 0)
        N10X.Editor.CenterViewAtLinePos(close_pos[1])
        N10X.Editor.SetStatusBarText(f"Selected inside current {open_char}{close_char}")
        return

    # Priority 2: Look ahead for the next opening character
    for y in range(start_y, line_count):
        line_text = N10X.Editor.GetLine(y)
        x_start = start_x if y == start_y else 0
        for x in range(x_start, len(line_text)):
            char = line_text[x]
            if char in pair_map:
                open_pos = (x + 1, y)
                close_char = pair_map[char]
                close_pos = _find_matching_close(open_pos[0], open_pos[1], char, close_char, line_count)
                if close_pos:
                    N10X.Editor.SetSelection(open_pos, close_pos, 0)
                    N10X.Editor.CenterViewAtLinePos(close_pos[1])
                    N10X.Editor.SetStatusBarText(f"Selected next upcoming {char}{close_char}")
                else:
                    N10X.Editor.SetStatusBarText(f"Mismatched {label} ahead.")
                return

    N10X.Editor.SetStatusBarText(f"No {label} found inside or ahead.")

def SelectInsideNextBraces():
    _select_inside_pairs(BRACE_MAP, "braces")

def SelectInsideNextBrackets():
    _select_inside_pairs(BRACKET_MAP, "brackets")


# ========================================================================
# LINE & PARAGRAPH NAVIGATION / SELECTION
# ========================================================================
def CopyEntireSelectedLines():
    start_pos = N10X.Editor.GetSelectionStart()
    end_pos = N10X.Editor.GetSelectionEnd()
    orig_cursor = N10X.Editor.GetCursorPos()

    start_y = min(start_pos[1], end_pos[1])
    end_y = max(start_pos[1], end_pos[1])

    last_line_len = len(N10X.Editor.GetLine(end_y).rstrip('\r\n'))
    N10X.Editor.SetSelection((0, start_y), (last_line_len, end_y), 0)
    N10X.Editor.ExecuteCommand("Copy")
    
    N10X.Editor.SetSelection(start_pos, end_pos, 0)
    N10X.Editor.SetCursorPos(orig_cursor)

    total_lines = (end_y - start_y) + 1
    N10X.Editor.SetStatusBarText(f"Copied {total_lines} full line(s) to clipboard.")

def HighlightCurrentLine():
    _, line_index = N10X.Editor.GetCursorPos()
    line_text = N10X.Editor.GetLine(line_index)
    line_length = len(line_text.rstrip('\r\n')) if line_text else 0
    N10X.Editor.SetSelection((0, line_index), (line_length, line_index))

def MoveCursorParagraphUp():
    if not N10X.Editor.TextEditorHasFocus():
        return
    _, current_y = N10X.Editor.GetCursorPos()
    if current_y <= 0:
        return

    target_y = 0
    inside_current_block = True

    for y in range(current_y - 1, -1, -1):
        line_text = N10X.Editor.GetLine(y).strip()
        if inside_current_block:
            if not line_text:
                inside_current_block = False
        elif line_text:
            target_y = y
            break

    N10X.Editor.SetCursorPos((0, target_y))
    N10X.Editor.ScrollCursorIntoView()

def MoveCursorParagraphDown():
    if not N10X.Editor.TextEditorHasFocus():
        return
    _, current_y = N10X.Editor.GetCursorPos()
    line_count = N10X.Editor.GetLineCount()
    if current_y >= line_count - 1:
        return

    target_y = line_count - 1
    inside_current_block = True

    for y in range(current_y + 1, line_count):
        line_text = N10X.Editor.GetLine(y).strip()
        if inside_current_block:
            if not line_text:
                inside_current_block = False
        elif line_text:
            target_y = y
            break

    N10X.Editor.SetCursorPos((0, target_y))
    N10X.Editor.ScrollCursorIntoView()

def SelectParagraph():
    if not N10X.Editor.TextEditorHasFocus():
        return
    
    _, cy = N10X.Editor.GetCursorPos()
    line_count = N10X.Editor.GetLineCount()
    if not N10X.Editor.GetLine(cy).strip():
        return

    target_up_y = 0
    for y in range(cy - 1, -1, -1):
        if not N10X.Editor.GetLine(y).strip():
            target_up_y = y + 1
            break

    target_down_y = line_count - 1
    for y in range(cy + 1, line_count):
        if not N10X.Editor.GetLine(y).strip():
            target_down_y = y - 1
            break

    last_line_length = len(N10X.Editor.GetLine(target_down_y).rstrip('\r\n'))
    N10X.Editor.SetSelection((0, target_up_y), (last_line_length, target_down_y), cursor_index=0)


# ========================================================================
# WORKSPACE ROOT SEARCH (TODO / FIXME)
# ========================================================================
def _handle_workspace_tag_search(results, truncated, tag_name):
    N10X.Editor.ClearBuildOutput()
    N10X.Editor.ShowBuildOutput()

    workspace_path = N10X.Editor.GetWorkspaceFilename()
    if not workspace_path:
        N10X.Editor.LogToBuildOutput("Error: No workspace currently open.\n")
        return

    root_folder = os.path.normcase(os.path.normpath(os.path.dirname(workspace_path)))
    root_results = [
        item for item in (results or [])
        if os.path.normcase(os.path.normpath(os.path.dirname(item[0]))) == root_folder
    ]

    if not root_results:
        N10X.Editor.LogToBuildOutput(f"=== No {tag_name}s found in the root folder ===\n")
        N10X.Editor.SetStatusBarText(f"{tag_name} Search: 0 matches found in root.")
        return

    N10X.Editor.LogToBuildOutput(f"=== Root {tag_name}s ({len(root_results)} found) ===\n")
    for filename, _, line_index, line_text in root_results:
        N10X.Editor.LogToBuildOutput(f"{filename}({line_index + 1}): info: {line_text.strip()}\n")

    if truncated:
        N10X.Editor.LogToBuildOutput("\n... [Warning: Results truncated by search limit] ...\n")
        
    N10X.Editor.LogToBuildOutput("=== Scan Completed ===\n")
    N10X.Editor.ParseBuildOutput()
    N10X.Editor.SetStatusBarText(f"{tag_name} Search complete. Found {len(root_results)} items.")

def OnTodoSearchFinished(results, truncated):
    _handle_workspace_tag_search(results, truncated, "TODO")

def OnFixmeSearchFinished(results, truncated):
    _handle_workspace_tag_search(results, truncated, "FIXME")

def ListTodos():
    N10X.Editor.SetStatusBarText("Searching root workspace for TODOs...")
    N10X.Editor.FindTextInFiles("TODO:", OnTodoSearchFinished, False, False, False)

def ListFix():
    N10X.Editor.SetStatusBarText("Searching root workspace for FIXMEs...")
    N10X.Editor.FindTextInFiles("FIXME:", OnFixmeSearchFinished, False, False, False)


# ========================================================================
# WORD & NUMBER MANIPULATION
# ========================================================================
def DeleteWord():
    if not N10X.Editor.TextEditorHasFocus():
        return
    N10X.Editor.PushUndoGroup()
    N10X.Editor.ExecuteCommand("SelectCurrentWord")
    N10X.Editor.ExecuteCommand("Delete")
    N10X.Editor.PopUndoGroup()

def IncrementList(step=None):
    """
    Sequentially increments numbers across multi-cursors, block/rectangular selections,
    standard selections, or Vim Visual selections starting from the first (top-left) number.
    - Supports positive/negative integers, floats, and preserves zero-padding (e.g. 001 -> 002).
    - Optional `step` defaults to 1 (e.g. IncrementList(10) or ':IncrementList -5').
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    if step is None or str(step).strip() == "":
        step_dec = Decimal(1)
        step_exact = True
    else:
        parsed_step = _parse_multiplier_value(step)
        if parsed_step is None:
            N10X.Editor.SetStatusBarText(f"IncrementList: Invalid step '{step}'.")
            return
        step_dec, step_exact = parsed_step

    captured = _collect_selection_number_targets()
    if captured["total_count"] == 0:
        N10X.Editor.SetStatusBarText("IncrementList: No numbers found in selection or under cursors.")
        return

    # Flatten target tokens in strict top-to-bottom, left-to-right reading order
    ordered_tokens = []
    for y in sorted(captured["targets_by_line"].keys()):
        for s_col, e_col, tok in sorted(captured["targets_by_line"][y], key=lambda item: item[0]):
            ordered_tokens.append((y, s_col, e_col, tok))

    first_tok = ordered_tokens[0][3]
    try:
        start_val = Decimal(first_tok)
    except InvalidOperation:
        N10X.Editor.SetStatusBarText(f"IncrementList: Invalid starting number '{first_tok}'.")
        return

    # Detect integer zero-padding on the starting number (e.g. '001', '-05')
    pad_width = 0
    raw_unsigned = first_tok.lstrip("+-")
    if "." not in first_tok and "e" not in first_tok.lower() and len(raw_unsigned) > 1 and raw_unsigned.startswith("0"):
        if step_dec == step_dec.to_integral_value():
            pad_width = len(raw_unsigned)

    seq_values = {}
    with localcontext() as ctx:
        ctx.prec = 28
        for idx, (y, s_col, e_col, _) in enumerate(ordered_tokens):
            val = start_val + (step_dec * idx)
            if pad_width > 0 and val == val.to_integral_value():
                iv = int(val)
                if iv < 0:
                    formatted = "-" + str(-iv).zfill(pad_width)
                else:
                    formatted = str(iv).zfill(pad_width)
            else:
                formatted = _format_decimal_clean(val, allow_repeating_round=(not step_exact))
            seq_values[(y, s_col, e_col)] = formatted

    # Apply via shared _apply_number_transform-compatible pass with exact per-span lookup
    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for y in sorted(captured["targets_by_line"].keys()):
            raw_line = N10X.Editor.GetLine(y)
            if raw_line is None:
                continue
            line_clean = raw_line.rstrip("\r\n")
            eol = raw_line[len(line_clean):]
            updated = line_clean
            for s_col, e_col, _ in sorted(captured["targets_by_line"][y], key=lambda item: item[0], reverse=True):
                replacement = seq_values[(y, s_col, e_col)]
                updated = updated[:s_col] + replacement + updated[e_col:]
            if updated != line_clean:
                N10X.Editor.SetLine(y, updated + eol)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    step_disp = _format_decimal_clean(step_dec, allow_repeating_round=(not step_exact))
    N10X.Editor.SetStatusBarText(
        f"Incremented {len(ordered_tokens)} number(s) from {first_tok} by {step_disp}."
    )

def TransposeWords():
    if not N10X.Editor.TextEditorHasFocus():
        return
        
    x, y = N10X.Editor.GetCursorPos()
    line = N10X.Editor.GetLine(y)
    if not line:
        return

    matches = [(m.start(), m.end(), m.group()) for m in RE_WORDS.finditer(line)]
    if len(matches) < 2:
        return

    word1_idx = -1
    for i, (start, end, _) in enumerate(matches):
        if end >= x:
            word1_idx = (0 if i == 0 else i - 1) if x <= start else i
            break
            
    if word1_idx == -1 or word1_idx == len(matches) - 1:
        word1_idx = len(matches) - 2
    if word1_idx < 0:
        return
        
    w1_start, w1_end, w1_text = matches[word1_idx]
    w2_start, w2_end, w2_text = matches[word1_idx + 1]
    
    separator = line[w1_end:w2_start]
    transposed = w2_text + separator + w1_text
    new_line = line[:w1_start] + transposed + line[w2_end:]

    N10X.Editor.PushUndoGroup()
    N10X.Editor.SetLine(y, new_line)
    N10X.Editor.SetCursorPos((w1_start + len(transposed), y))
    N10X.Editor.PopUndoGroup()


# ========================================================================
# COLUMN AUTO-RESIZE (65/35 Split)
# ========================================================================
_last_active_column = -1
_auto_resize_enabled = False

def ToggleAutoResizeMode():
    global _auto_resize_enabled, _last_active_column
    _auto_resize_enabled = not _auto_resize_enabled
    if _auto_resize_enabled:
        _last_active_column = -1 
        N10X.Editor.SetStatusBarText("Auto-Resize Mode: ON (65/35)")
    else:
        N10X.Editor.SetStatusBarText("Auto-Resize Mode: OFF")

def OnUpdateAutoResizeColumns():
    if not _auto_resize_enabled:
        return

    global _last_active_column
    pos = N10X.Editor.GetCurrentPanelGridPos()
    if not pos:
        return
        
    active_column = pos[0]
    if active_column != _last_active_column:
        _last_active_column = active_column
        try:
            total_width = N10X.Editor.GetColumnWidth(0) + N10X.Editor.GetColumnWidth(1)
            if total_width > 0:
                w_large = int(total_width * 0.65)
                w_small = total_width - w_large
                if active_column == 0:
                    N10X.Editor.SetColumnWidth(0, w_large)
                    N10X.Editor.SetColumnWidth(1, w_small)
                elif active_column == 1:
                    N10X.Editor.SetColumnWidth(0, w_small)
                    N10X.Editor.SetColumnWidth(1, w_large)
        except Exception:
            pass

N10X.Editor.AddUpdateFunction(OnUpdateAutoResizeColumns)


# ========================================================================
# CUSTOM SYNTAX COMMENT TOGGLING (.2if / .uflex2f)
# ========================================================================
def _collect_comment_target_lines():
    """
    Returns (sorted_line_indices, restore_single_sel, used_vim_visual) across:
      1. Active Vim Visual / Visual-Line / Visual-Block mode
      2. Active rectangular selection
      3. Active 10x single/multi-cursor selections (+ any non-selected cursor lines)
      4. Fallback: all unique cursor lines
    """
    line_count = N10X.Editor.GetLineCount()
    vim_mod = _get_vim_mod()

    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        s, e = vim_mod._visual_bounds()
        y1 = max(0, min(s[1], e[1]))
        y2 = min(line_count - 1, max(s[1], e[1]))
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        return list(range(y1, y2 + 1)), None, True

    rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
    if rect_sel is not None:
        (_, sy), (_, ey) = rect_sel
        y1 = max(0, min(sy, ey))
        y2 = min(line_count - 1, max(sy, ey))
        return list(range(y1, y2 + 1)), None, False

    cursor_cnt = max(1, N10X.Editor.GetCursorCount())
    selected_lines = set()
    sel_ranges = []

    for idx in range(cursor_cnt):
        sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
        if sp != ep:
            if (sp[1], sp[0]) > (ep[1], ep[0]):
                sp, ep = ep, sp
            sel_ranges.append((sp, ep))
            sy, ey = sp[1], ep[1]
            # Exclude trailing line if selection stops at column 0 of the line after the selection
            if ey > sy and ep[0] == 0:
                ey -= 1
            for y in range(max(0, sy), min(line_count - 1, ey) + 1):
                selected_lines.add(y)
        else:
            cy = N10X.Editor.GetCursorPos(idx)[1]
            if 0 <= cy < line_count:
                selected_lines.add(cy)

    restore_single_sel = sel_ranges[0] if len(sel_ranges) == 1 else None
    if not selected_lines:
        return _get_unique_cursor_lines(), None, False
    return sorted(selected_lines), restore_single_sel, False


def _uflex2f_apply_comment(mode="toggle"):
    """
    Comments, uncomments, or toggles '#' comments for .2if / .uflex2f files across
    any selection (single/multi-line, rectangular, multi-cursor, or Vim Visual modes).
    Uses shared minimum indentation across selected non-empty lines so table columns stay aligned.
    """
    lines_to_toggle, restore_single_sel, used_vim_visual = _collect_comment_target_lines()
    if not lines_to_toggle:
        return

    non_empty = []
    for y in lines_to_toggle:
        raw = N10X.Editor.GetLine(y)
        if raw is not None and raw.strip():
            non_empty.append((y, raw))

    if not non_empty:
        return

    if mode == "comment":
        do_uncomment = False
    elif mode == "uncomment":
        do_uncomment = True
    else:
        do_uncomment = all(raw.lstrip().startswith("#") for _, raw in non_empty)

    min_indent = min(len(raw) - len(raw.lstrip(" \t")) for _, raw in non_empty)
    start_line_delta = 0
    end_line_delta = 0
    sel_start_y = restore_single_sel[0][1] if restore_single_sel else -1
    sel_start_x = restore_single_sel[0][0] if restore_single_sel else -1
    sel_end_y = restore_single_sel[1][1] if restore_single_sel else -1
    sel_end_x = restore_single_sel[1][0] if restore_single_sel else -1

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for y, raw in non_empty:
            line_clean = raw.rstrip("\r\n")
            eol = raw[len(line_clean):]
            if do_uncomment:
                stripped = line_clean.lstrip(" \t")
                if not stripped.startswith("#"):
                    continue
                idx = line_clean.find("#")
                remove_len = 2 if (idx + 1 < len(line_clean) and line_clean[idx + 1] == " ") else 1
                new_clean = line_clean[:idx] + line_clean[idx + remove_len :]
                N10X.Editor.SetLine(y, new_clean + eol)
                if y == sel_start_y and sel_start_x > idx:
                    start_line_delta -= min(remove_len, sel_start_x - idx)
                if y == sel_end_y and sel_end_x > idx:
                    end_line_delta -= min(remove_len, sel_end_x - idx)
            else:
                new_clean = line_clean[:min_indent] + "# " + line_clean[min_indent:]
                N10X.Editor.SetLine(y, new_clean + eol)
                if y == sel_start_y and sel_start_x > min_indent:
                    start_line_delta += 2
                if y == sel_end_y and sel_end_x > min_indent:
                    end_line_delta += 2

        if restore_single_sel and not used_vim_visual:
            sp, ep = restore_single_sel
            new_sx = max(0, sp[0] + start_line_delta) if sp[0] > 0 else 0
            new_ex = max(0, ep[0] + end_line_delta) if ep[0] > 0 else 0
            N10X.Editor.SetSelection((new_sx, sp[1]), (new_ex, ep[1]), cursor_index=0)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()


def ToggleUflex2fComment():
    _uflex2f_apply_comment(mode="toggle")


def CommentUflex2f():
    _uflex2f_apply_comment(mode="comment")


def UncommentUflex2f():
    _uflex2f_apply_comment(mode="uncomment")


def Clean2ifFile():
    """
    Cleans a .2if / .uflex2f file by replacing lines containing only '#'
    (with optional leading/trailing spaces or tabs) with empty lines,
    while keeping all comment lines that contain any other text intact.
    Cleans the active selection if one exists (10x selection, rectangular
    selection, or Vim Visual mode), otherwise cleans the entire file.
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return

    vim_mod = _get_vim_mod()
    in_selection = False
    used_vim_visual = False

    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        s, e = vim_mod._visual_bounds()
        y1 = max(0, min(s[1], e[1]))
        y2 = min(line_count - 1, max(s[1], e[1]))
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        target_lines = list(range(y1, y2 + 1))
        in_selection = True
        used_vim_visual = True
    else:
        rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
        if rect_sel is not None:
            (_, sy), (_, ey) = rect_sel
            y1 = max(0, min(sy, ey))
            y2 = min(line_count - 1, max(sy, ey))
            target_lines = list(range(y1, y2 + 1))
            in_selection = True
        else:
            cursor_cnt = max(1, N10X.Editor.GetCursorCount())
            selected_lines = set()
            for idx in range(cursor_cnt):
                sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
                if sp != ep:
                    if (sp[1], sp[0]) > (ep[1], ep[0]):
                        sp, ep = ep, sp
                    sy, ey = sp[1], ep[1]
                    if ey > sy and ep[0] == 0:
                        ey -= 1
                    for y in range(max(0, sy), min(line_count - 1, ey) + 1):
                        selected_lines.add(y)
            if selected_lines:
                target_lines = sorted(selected_lines)
                in_selection = True
            else:
                target_lines = list(range(line_count))

    lines_to_clear = []
    for y in target_lines:
        raw = N10X.Editor.GetLine(y)
        if not raw:
            continue
        line_clean = raw.rstrip("\r\n")
        if RE_SOLO_HASH.match(line_clean):
            eol = raw[len(line_clean):]
            lines_to_clear.append((y, eol))

    if not lines_to_clear:
        scope = " in selection" if in_selection else ""
        N10X.Editor.SetStatusBarText(f"Clean2ifFile: no standalone '#' lines found{scope}")
        return

    cleared_ys = {y for y, _ in lines_to_clear}

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for y, eol in lines_to_clear:
            N10X.Editor.SetLine(y, eol)

        if not in_selection:
            cursor_cnt = max(1, N10X.Editor.GetCursorCount())
            for idx in range(cursor_cnt):
                cx, cy = N10X.Editor.GetCursorPos(idx)
                if cy in cleared_ys and cx > 0:
                    N10X.Editor.SetCursorPos((0, cy), idx)
        elif not used_vim_visual:
            N10X.Editor.ClearSelection()
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    n = len(lines_to_clear)
    noun = "line" if n == 1 else "lines"
    scope = " (selection)" if in_selection else ""
    N10X.Editor.SetStatusBarText(f"Clean2ifFile: replaced {n} standalone '#' {noun} with empty {noun}{scope}")


def OnInterceptCommand(command):
    cmd_low = (command or "").lower()
    if cmd_low in ("togglecomment", "commentline", "uncommentline"):
        filename = N10X.Editor.GetCurrentFilename()
        if filename and filename.lower().endswith((".2if", ".uflex2f")):
            if cmd_low == "commentline":
                CommentUflex2f()
            elif cmd_low == "uncommentline":
                UncommentUflex2f()
            else:
                ToggleUflex2fComment()
            return True
    elif cmd_low == "expandregion" and not getattr(N10X, "_vim_folding_cmd", False):
        ExpandSelection()
        return True
    elif command == "StartDraggingRectSelect":
        _begin_rect_drag()
        return False
    return False

N10X.Editor.AddInterceptCommandFunction(OnInterceptCommand)

# ========================================================================
# SHARED INLINE STATUS-BAR PROMPT ENGINE
# ========================================================================
_status_prompt_state = None
# Expose alias for backwards compatibility in tests
_multiply_prompt_state = None


def _render_status_prompt():
    if _status_prompt_state is None:
        return
    txt = _status_prompt_state["text"]
    cp = _status_prompt_state["cursor"]
    label = _status_prompt_state["label"]
    hint_fn = _status_prompt_state.get("hint_fn")
    hint = hint_fn(txt) if callable(hint_fn) else _status_prompt_state["hint"]
    shown = txt[:cp] + "_" + txt[cp:]
    N10X.Editor.SetStatusBarText(f"{label}: {shown}  ({hint})")


def _close_status_prompt(cancel_msg=None):
    global _status_prompt_state, _multiply_prompt_state
    _status_prompt_state = None
    _multiply_prompt_state = None
    N10X._modal_input_active = False
    if cancel_msg:
        N10X.Editor.SetStatusBarText(cancel_msg)


def _open_status_prompt(label, hint, on_submit, allow_empty=False, cancel_label="Operation", hint_fn=None):
    global _status_prompt_state, _multiply_prompt_state
    _status_prompt_state = {
        "label": label,
        "hint": hint,
        "hint_fn": hint_fn,
        "on_submit": on_submit,
        "allow_empty": allow_empty,
        "cancel_label": cancel_label,
        "text": "",
        "cursor": 0,
    }
    _multiply_prompt_state = _status_prompt_state
    N10X._modal_input_active = True
    _render_status_prompt()


def _on_status_prompt_key(key, shift, control, alt):
    if _status_prompt_state is None:
        return False

    cancel_label = _status_prompt_state["cancel_label"]

    if key == "Escape" or (control and key in ("C", "[", "OpenBracket", "LeftBracket")):
        _close_status_prompt(f"{cancel_label} cancelled.")
        return True

    if key in ("Return", "Enter"):
        state = _status_prompt_state
        expr = state["text"]
        _close_status_prompt()
        if not state["allow_empty"] and not expr.strip():
            N10X.Editor.SetStatusBarText(f"{cancel_label} cancelled (empty input).")
        else:
            state["on_submit"](expr)
        return True

    txt = _status_prompt_state["text"]
    cp = _status_prompt_state["cursor"]

    if key == "Backspace" or (control and key == "H"):
        if cp > 0:
            _status_prompt_state["text"] = txt[: cp - 1] + txt[cp:]
            _status_prompt_state["cursor"] = cp - 1
            _render_status_prompt()
        return True

    if key == "Delete" or (control and key == "D"):
        if cp < len(txt):
            _status_prompt_state["text"] = txt[:cp] + txt[cp + 1 :]
            _render_status_prompt()
        return True

    if control and key == "U":
        _status_prompt_state["text"] = ""
        _status_prompt_state["cursor"] = 0
        _render_status_prompt()
        return True

    if key == "Left":
        _status_prompt_state["cursor"] = max(0, cp - 1)
        _render_status_prompt()
        return True

    if key == "Right":
        _status_prompt_state["cursor"] = min(len(txt), cp + 1)
        _render_status_prompt()
        return True

    if key == "Home" or (control and key == "B"):
        _status_prompt_state["cursor"] = 0
        _render_status_prompt()
        return True

    if key == "End" or (control and key == "E"):
        _status_prompt_state["cursor"] = len(txt)
        _render_status_prompt()
        return True

    return True


def _on_status_prompt_char(ch):
    if _status_prompt_state is None:
        return False
    if ch and ord(ch[0]) >= 32 and ord(ch[0]) != 127:
        txt = _status_prompt_state["text"]
        cp = _status_prompt_state["cursor"]
        _status_prompt_state["text"] = txt[:cp] + ch + txt[cp:]
        _status_prompt_state["cursor"] = cp + 1
        _render_status_prompt()
    return True


def _on_status_prompt_focus_lost():
    if _status_prompt_state is not None:
        _close_status_prompt()


# Keep callback aliases so existing hooks/tests referencing them continue working
_on_multiply_prompt_key = _on_status_prompt_key
_on_multiply_prompt_char = _on_status_prompt_char
_on_multiply_focus_lost = _on_status_prompt_focus_lost


# ========================================================================
# SMART TABLE & DELIMITER ALIGNMENT (INLINE STATUS-BAR PROMPT)
# ========================================================================
RE_NON_WS       = re.compile(r"\S+")
RE_INT_CELL     = re.compile(r"^[+-]?\d+$")
RE_NUMERIC_CELL = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _classify_table_token(tok):
    if RE_INT_CELL.match(tok):
        return "INT"
    if RE_NUMERIC_CELL.match(tok):
        return "FLOAT"
    if len(tok) <= 4 and tok.isalpha():
        return "CODE"
    return "TEXT"


def _token_compat_score(tok, ref_tok, tok_kind, ref_kind):
    if tok == ref_tok:
        return 4.0
    if tok_kind == ref_kind:
        return 3.0
    tok_num = tok_kind in ("INT", "FLOAT")
    ref_num = ref_kind in ("INT", "FLOAT")
    if tok_num and ref_num:
        return 2.0
    if (not tok_num) and (not ref_num):
        return 1.0
    return -4.0


def _capture_align_state():
    """
    Captures target lines from any active selection (Vim Visual / Visual-Line / Visual-Block,
    10x single/multi-line selection, rectangular selection, or multi-cursors), or None
    when no selection is active (allowing contiguous block auto-detection).
    """
    cx, cy = N10X.Editor.GetCursorPos()
    line_count = N10X.Editor.GetLineCount()
    target_lines = None

    vim_mod = _get_vim_mod()
    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        s, e = vim_mod._visual_bounds()
        y1, y2 = max(0, min(s[1], e[1])), min(line_count - 1, max(s[1], e[1]))
        target_lines = list(range(y1, y2 + 1))
        vim_mod.enter_normal_mode(pop_insert_undo=False)
    else:
        rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
        if rect_sel is not None:
            (sx, sy), (ex, ey) = rect_sel
            y1, y2 = max(0, min(sy, ey)), min(line_count - 1, max(sy, ey))
            target_lines = list(range(y1, y2 + 1))
        else:
            cursor_cnt = max(1, N10X.Editor.GetCursorCount())
            selected_ys = set()
            for idx in range(cursor_cnt):
                sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
                if sp != ep:
                    if (sp[1], sp[0]) > (ep[1], ep[0]):
                        sp, ep = ep, sp
                    sy, ey = sp[1], ep[1]
                    if ey > sy and ep[0] == 0:
                        ey -= 1
                    for y in range(max(0, sy), min(line_count - 1, ey) + 1):
                        selected_ys.add(y)
            if selected_ys:
                target_lines = sorted(selected_ys)
            elif cursor_cnt > 1:
                # True multi-cursor mode (not Vim's hidden visual cursor)
                vim_visual_active = vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)()
                if not vim_visual_active:
                    target_lines = _get_unique_cursor_lines()

    return {
        "cursor_pos": (cx, cy),
        "line_count": line_count,
        "target_lines": target_lines,
    }


def _align_whitespace_columns(target_lines):
    """
    Smart table column alignment for whitespace-separated data where header/lead rows
    may have more columns than continuation rows below (even after NormalizeWhitespace!).
    - Maps partial rows into their true structural columns using token-type compatibility,
      indentation cues, and tail/visual anchoring (never overflowing total table columns).
    - Left-aligns text columns and right-aligns numeric columns.
    """
    row_tokens = {}
    max_token_count = 0

    for y in target_lines:
        line = N10X.Editor.GetLine(y)
        if line is None:
            continue
        line_clean = line.rstrip("\r\n")
        eol = line[len(line_clean):]
        expanded = line_clean.expandtabs(4)
        tokens = [(m.start(), m.end(), m.group(), _classify_table_token(m.group())) for m in RE_NON_WS.finditer(expanded)]
        row_tokens[y] = {"tokens": tokens, "eol": eol, "raw": line_clean}
        if len(tokens) > max_token_count:
            max_token_count = len(tokens)

    full_rows_ys = [y for y in target_lines if y in row_tokens and len(row_tokens[y]["tokens"]) == max_token_count]
    if max_token_count < 2 or not full_rows_ys:
        N10X.Editor.SetStatusBarText("Align: Not enough columns to align.")
        return 0

    # Base outer indentation is the minimum leading column of full-width rows (or overall min)
    base_indent_col = min(row_tokens[y]["tokens"][0][0] for y in full_rows_ys)
    all_min_col = min(d["tokens"][0][0] for d in row_tokens.values() if d["tokens"])
    base_indent_col = min(base_indent_col, all_min_col)
    base_indent = " " * base_indent_col

    grid = {}
    total_cols = max_token_count

    # Track the most recent full-width row above each line so multi-section tables match their own header!
    active_ref_y = full_rows_ys[0]

    for y in target_lines:
        data = row_tokens.get(y)
        if not data or not data["tokens"]:
            grid[y] = None
            continue

        tokens = data["tokens"]
        num_tok = len(tokens)

        if num_tok == max_token_count:
            active_ref_y = y
            col_offset = 0
        else:
            ref_tokens = row_tokens[active_ref_y]["tokens"]
            max_offset = max_token_count - num_tok
            first_start = tokens[0][0]
            ref_first_start = ref_tokens[0][0]
            is_indented = first_start > ref_first_start

            best_offset = 0
            best_score = -1e9

            for cand_off in range(0, max_offset + 1):
                score = 0.0
                for j in range(num_tok):
                    _, _, t_str, t_kind = tokens[j]
                    _, _, r_str, r_kind = ref_tokens[cand_off + j]
                    score += _token_compat_score(t_str, r_str, t_kind, r_kind)

                if not is_indented:
                    # Un-indented shorter rows default to left-aligned (omitted trailing columns) unless types strongly disagree
                    if cand_off == 0:
                        score += 3.5
                else:
                    # Indented shorter rows intentionally skip leading column(s)
                    if cand_off == 0:
                        score -= 3.5
                    elif cand_off == max_offset:
                        # Continuation rows omitting leading header tokens most commonly lock to the right/tail columns
                        score += 1.5

                    # If the reference line hasn't been compressed narrower than `first_start`, add gentle visual-column tie-breaker
                    if ref_tokens[-1][1] >= first_start:
                        ref_col_start = ref_tokens[cand_off][0]
                        score += 1.0 / (1.0 + abs(ref_col_start - first_start) / 8.0)

                if score > best_score:
                    best_score = score
                    best_offset = cand_off

            col_offset = best_offset

        row_cells = [""] * col_offset + [t[2] for t in tokens]
        while len(row_cells) < total_cols:
            row_cells.append("")
        grid[y] = row_cells

    # Compute column widths and determine which columns are numeric (right-aligned) vs text (left-aligned)
    col_widths = [0] * total_cols
    is_numeric_col = [False] * total_cols

    for c in range(total_cols):
        non_empty = []
        for y in target_lines:
            cells = grid.get(y)
            if cells is not None:
                val = cells[c]
                if len(val) > col_widths[c]:
                    col_widths[c] = len(val)
                if val != "":
                    non_empty.append(val)

        if non_empty:
            if all(RE_NUMERIC_CELL.match(v) for v in non_empty):
                is_numeric_col[c] = True
            elif len(non_empty) >= 3 and (not RE_NUMERIC_CELL.match(non_empty[0])) and all(RE_NUMERIC_CELL.match(v) for v in non_empty[1:]):
                # Headered numeric column (text header on first row, numbers on all data rows below)
                is_numeric_col[c] = True

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()

    aligned_count = 0
    col_gap = "  "

    try:
        for y in target_lines:
            cells = grid.get(y)
            if not cells:
                continue
            eol = row_tokens[y]["eol"]
            padded = [
                (cells[c].rjust(col_widths[c]) if is_numeric_col[c] else cells[c].ljust(col_widths[c]))
                for c in range(total_cols)
            ]
            new_line = base_indent + col_gap.join(padded).rstrip(" ") + eol
            N10X.Editor.SetLine(y, new_line)
            aligned_count += 1
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    return aligned_count


def _perform_alignment(expr, state):
    """Executes either smart whitespace table alignment or explicit delimiter alignment."""
    cx, cy = state["cursor_pos"]
    line_count = N10X.Editor.GetLineCount()
    target_lines = state["target_lines"]

    is_whitespace_mode = (expr.strip() == "")

    if target_lines is None:
        if is_whitespace_mode:
            if not (N10X.Editor.GetLine(cy) or "").strip():
                N10X.Editor.SetStatusBarText("Align: Current line is empty.")
                return
            start_y = cy
            while start_y > 0 and (N10X.Editor.GetLine(start_y - 1) or "").strip():
                start_y -= 1
            end_y = cy
            while end_y < line_count - 1 and (N10X.Editor.GetLine(end_y + 1) or "").strip():
                end_y += 1
            target_lines = list(range(start_y, end_y + 1))
        else:
            if expr not in (N10X.Editor.GetLine(cy) or ""):
                N10X.Editor.SetStatusBarText(f"Align: '{expr}' not found on line {cy + 1}.")
                return
            start_y = cy
            while start_y > 0 and expr in (N10X.Editor.GetLine(start_y - 1) or ""):
                start_y -= 1
            end_y = cy
            while end_y < line_count - 1 and expr in (N10X.Editor.GetLine(end_y + 1) or ""):
                end_y += 1
            target_lines = list(range(start_y, end_y + 1))

    if len(target_lines) < 2:
        N10X.Editor.SetStatusBarText("Align: Requires at least 2 lines.")
        return

    # --- MODE 1: Smart Whitespace Table Alignment ---
    if is_whitespace_mode:
        count = _align_whitespace_columns(target_lines)
        N10X.Editor.ClearSelection()
        N10X.Editor.SetCursorPos((cx, min(cy, max(0, N10X.Editor.GetLineCount() - 1))))
        if count:
            N10X.Editor.SetStatusBarText(f"Smart-aligned {count} lines into table columns.")
        return

    # --- MODE 2: Explicit Delimiter Alignment ---
    parsed_rows = {}
    max_cols = 0

    for y in target_lines:
        line = N10X.Editor.GetLine(y)
        if line is None:
            continue
        line_clean = line.rstrip("\r\n")
        eol = line[len(line_clean):]

        if expr in line_clean:
            raw_parts = line_clean.split(expr)
            cells = [raw_parts[0].rstrip(" \t")] + [p.strip(" \t") for p in raw_parts[1:]]
            parsed_rows[y] = {"has_expr": True, "cells": cells, "eol": eol}
            if len(cells) > max_cols:
                max_cols = len(cells)
        else:
            parsed_rows[y] = {"has_expr": False, "raw": line_clean, "eol": eol}

    if max_cols < 2:
        N10X.Editor.SetStatusBarText(f"Align: '{expr}' not found in selection.")
        return

    col_widths = [0] * (max_cols - 1)
    for y, row in parsed_rows.items():
        if row["has_expr"]:
            cells = row["cells"]
            for i in range(len(cells) - 1):
                if len(cells[i]) > col_widths[i]:
                    col_widths[i] = len(cells[i])

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()

    aligned_count = 0
    sep_before = "" if expr in (",", ";") else " "
    joiner = f"{sep_before}{expr} "

    try:
        for y in target_lines:
            row = parsed_rows.get(y)
            if not row or not row["has_expr"]:
                continue
            cells = row["cells"]
            num_cells = len(cells)
            formatted_parts = [
                cells[i].ljust(col_widths[i]) if i < num_cells - 1 else cells[i]
                for i in range(num_cells)
            ]
            new_line = joiner.join(formatted_parts).rstrip(" \t") + row["eol"]
            N10X.Editor.SetLine(y, new_line)
            aligned_count += 1
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    N10X.Editor.ClearSelection()
    N10X.Editor.SetCursorPos((cx, min(cy, max(0, N10X.Editor.GetLineCount() - 1))))
    N10X.Editor.SetStatusBarText(f"Aligned {aligned_count} lines by '{expr}'.")


def AlignBy(expr=None):
    """
    Aligns the selected lines (or contiguous block around cursor) into clean columns.
    - If `expr` is omitted, opens an inline status-bar prompt:
        * Press Enter immediately (or Space + Enter) for Smart Whitespace Table Alignment.
        * Type a delimiter (e.g. =, ,, //) + Enter for Delimiter Alignment.
    - If `expr` is passed directly (e.g. AlignBy("") or AlignBy("=")), executes immediately.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    state = _capture_align_state()
    if expr is not None:
        _perform_alignment(str(expr), state)
        return

    _open_status_prompt(
        label="Align by",
        hint="Enter = Smart Table, or type delimiter + Enter, Esc = cancel",
        on_submit=lambda typed_expr: _perform_alignment(typed_expr, state),
        allow_empty=True,
        cancel_label="Align",
    )


def NormalizeAndAlign():
    """
    One-shot pipeline: normalizes whitespace across the selected lines (or contiguous
    non-empty block around cursor) and then applies Smart Whitespace Table Alignment
    in a single atomic undo group.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    state = _capture_align_state()
    target_lines = state["target_lines"]
    cx, cy = state["cursor_pos"]
    line_count = N10X.Editor.GetLineCount()

    if target_lines is None:
        if not (N10X.Editor.GetLine(cy) or "").strip():
            N10X.Editor.SetStatusBarText("NormalizeAndAlign: Current line is empty.")
            return
        start_y = cy
        while start_y > 0 and (N10X.Editor.GetLine(start_y - 1) or "").strip():
            start_y -= 1
        end_y = cy
        while end_y < line_count - 1 and (N10X.Editor.GetLine(end_y + 1) or "").strip():
            end_y += 1
        target_lines = list(range(start_y, end_y + 1))

    if not target_lines:
        return

    N10X.Editor.PushUndoGroup()
    try:
        N10X.Editor.BeginTextUpdate()
        try:
            for y in target_lines:
                if not (0 <= y < line_count):
                    continue
                raw_line = N10X.Editor.GetLine(y)
                if not raw_line:
                    continue
                line_clean = raw_line.rstrip("\r\n")
                eol = raw_line[len(line_clean):]
                new_clean, _ = _normalize_line_slice(line_clean, 0, len(line_clean))
                if new_clean != line_clean:
                    N10X.Editor.SetLine(y, new_clean + eol)
        finally:
            N10X.Editor.EndTextUpdate()

        aligned_count = _align_whitespace_columns(target_lines) if len(target_lines) >= 2 else 0
        N10X.Editor.ClearSelection()
        N10X.Editor.SetCursorPos((cx, min(cy, max(0, N10X.Editor.GetLineCount() - 1))))
    finally:
        N10X.Editor.PopUndoGroup()

    if aligned_count:
        N10X.Editor.SetStatusBarText(f"Normalized & smart-aligned {aligned_count} line(s).")
    else:
        N10X.Editor.SetStatusBarText(f"Normalized {len(target_lines)} line(s).")


# ========================================================================
# SELECTION NUMBER TRANSFORMS (MULTIPLY, ROUND & CLOSEST POWER OF TWO)
# ========================================================================
import ast as _num_ast
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

RE_EXACT_NUM   = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$")
RE_SCAN_TOKENS = re.compile(
    r"0[xXbBoO][0-9a-fA-F_]+"
    r"|[A-Za-z_][A-Za-z0-9_]*"
    r"|(?:(?<![A-Za-z0-9_)\].])-)?(?:\d+\.\d+|\d+|(?<![A-Za-z0-9_])\.\d+)(?:[eE][+-]?\d+)?"
)


def _find_number_spans_in_slice(line_clean, col_start, col_end):
    """
    Finds standalone integer/float tokens (including unary negatives) inside
    line_clean[col_start:col_end]. Skips identifier suffixes (e.g. vec3, uint32_t)
    and hex/bin literals (0xFF) when scanning broader selections, while honoring
    an exact number selection even inside a larger token.
    Returns list of (abs_start_col, abs_end_col, token_str).
    """
    col_start = max(0, min(len(line_clean), col_start))
    col_end = max(col_start, min(len(line_clean), col_end))
    if col_start >= col_end:
        return []

    sub = line_clean[col_start:col_end]
    if RE_EXACT_NUM.match(sub):
        return [(col_start, col_end, sub)]

    spans = []
    for m in RE_SCAN_TOKENS.finditer(sub):
        tok = m.group(0)
        if len(tok) >= 2 and tok[:2].lower() in ("0x", "0b", "0o"):
            continue
        if tok[0].isalpha() or tok[0] == "_":
            continue
        abs_s = col_start + m.start()
        abs_e = col_start + m.end()
        if m.start() == 0 and abs_s > 0 and (line_clean[abs_s - 1].isalnum() or line_clean[abs_s - 1] == "_"):
            if tok[0] != "-":
                continue
        spans.append((abs_s, abs_e, tok))
    return spans


def _find_number_at_cursor(line_clean, cx):
    """Finds a number token directly under or adjacent to cursor column cx."""
    if not line_clean:
        return None
    for s_col, e_col, tok in _find_number_spans_in_slice(line_clean, 0, len(line_clean)):
        if s_col <= cx <= e_col:
            return (s_col, e_col, tok)
    for m in RE_NUMBER.finditer(line_clean):
        if m.start() <= cx <= m.end():
            return (m.start(), m.end(), m.group(0))
    return None


def _collect_selection_number_targets():
    """
    Collects all target number occurrences from:
      1. Active Vim Visual / Visual-Line / Visual-Block selection (if Vim.py is in visual mode)
      2. Active 10x single, multi-cursor, or rectangular selection(s)
      3. Fallback: number(s) under active cursor(s) when nothing is selected
    Returns dict {has_selection, restore_single_sel, targets_by_line, total_count}.
    """
    line_count = N10X.Editor.GetLineCount()
    slices_by_line = {}
    restore_single_sel = None
    multi_sel_ranges = []
    cursor_positions = []
    used_vim_visual = False

    vim_mod = _get_vim_mod()
    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        used_vim_visual = True
        s, e = vim_mod._visual_bounds()
        vmode = vim_mod.g_Mode
        dollar = getattr(vim_mod, "g_VisualDollar", False)
        if vmode == vim_mod.Mode.VISUAL_BLOCK:
            for y in range(s[1], e[1] + 1):
                ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                c2 = len(ln) if dollar else min(len(ln), e[0] + 1)
                slices_by_line.setdefault(y, []).append((min(s[0], len(ln)), c2))
        elif vmode == vim_mod.Mode.VISUAL_LINE:
            for y in range(s[1], e[1] + 1):
                ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                slices_by_line.setdefault(y, []).append((0, len(ln)))
        else:
            for y in range(s[1], e[1] + 1):
                ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                c1 = s[0] if y == s[1] else 0
                c2 = min(len(ln), e[0] + 1) if y == e[1] else len(ln)
                slices_by_line.setdefault(y, []).append((c1, c2))
        vim_mod.enter_normal_mode(pop_insert_undo=False)

    if not used_vim_visual:
        rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
        if rect_sel is not None:
            (sx, sy), (ex, ey) = rect_sel
            y1, y2 = min(sy, ey), max(sy, ey)
            x1, x2 = min(sx, ex), max(sx, ex)
            for y in range(y1, y2 + 1):
                if 0 <= y < line_count:
                    ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                    slices_by_line.setdefault(y, []).append((min(x1, len(ln)), min(x2, len(ln))))
        else:
            cursor_cnt = max(1, N10X.Editor.GetCursorCount())
            sel_ranges = []
            for idx in range(cursor_cnt):
                s_pos, e_pos = N10X.Editor.GetCursorSelection(cursor_index=idx)
                if s_pos != e_pos:
                    if (s_pos[1], s_pos[0]) > (e_pos[1], e_pos[0]):
                        s_pos, e_pos = e_pos, s_pos
                    sel_ranges.append((idx, s_pos, e_pos))

            if len(sel_ranges) == 1 and cursor_cnt == 1:
                restore_single_sel = (sel_ranges[0][1], sel_ranges[0][2])
            elif len(sel_ranges) >= 1:
                multi_sel_ranges = sel_ranges

            for _, s_pos, e_pos in sel_ranges:
                sy, ey = s_pos[1], e_pos[1]
                effective_ey = (ey - 1) if (ey > sy and e_pos[0] == 0) else ey
                for y in range(sy, effective_ey + 1):
                    if 0 <= y < line_count:
                        ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                        c1 = s_pos[0] if y == sy else 0
                        c2 = e_pos[0] if (y == ey and not (ey > sy and e_pos[0] == 0)) else len(ln)
                        slices_by_line.setdefault(y, []).append((c1, c2))

    targets_by_line = {}
    has_selection = bool(slices_by_line)

    if has_selection:
        for y, col_ranges in slices_by_line.items():
            ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
            seen = {}
            for c1, c2 in col_ranges:
                for s_col, e_col, tok in _find_number_spans_in_slice(ln, c1, c2):
                    seen[(s_col, e_col)] = (s_col, e_col, tok)
            if seen:
                targets_by_line[y] = sorted(seen.values(), key=lambda item: item[0])
    else:
        cursor_cnt = max(1, N10X.Editor.GetCursorCount())
        for idx in range(cursor_cnt):
            cx, cy = N10X.Editor.GetCursorPos(idx)
            cursor_positions.append((idx, cx, cy))
            if 0 <= cy < line_count:
                ln = (N10X.Editor.GetLine(cy) or "").rstrip("\r\n")
                hit = _find_number_at_cursor(ln, cx)
                if hit:
                    existing = {(t[0], t[1]): t for t in targets_by_line.get(cy, [])}
                    existing[(hit[0], hit[1])] = hit
                    targets_by_line[cy] = sorted(existing.values(), key=lambda item: item[0])

    total_count = sum(len(v) for v in targets_by_line.values())
    return {
        "has_selection": has_selection,
        "used_vim_visual": used_vim_visual,
        "restore_single_sel": restore_single_sel,
        "multi_sel_ranges": multi_sel_ranges,
        "cursor_positions": cursor_positions,
        "targets_by_line": targets_by_line,
        "total_count": total_count,
    }


def _apply_number_transform(captured, transform_fn):
    """Applies transform_fn(token_str) -> new_str across all captured number spans."""
    targets_by_line = captured["targets_by_line"]
    if not targets_by_line:
        return 0

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    changed_count = 0
    end_line_delta = 0
    sel_info = captured["restore_single_sel"]
    sel_end_y = sel_info[1][1] if sel_info else -1
    sel_end_x = sel_info[1][0] if sel_info else -1
    applied_by_line = {}  # y -> list of (orig_s, orig_e, new_len) sorted ascending

    try:
        for y in sorted(targets_by_line.keys()):
            raw_line = N10X.Editor.GetLine(y)
            if raw_line is None:
                continue
            line_clean = raw_line.rstrip("\r\n")
            eol = raw_line[len(line_clean):]
            updated = line_clean
            line_edits = []

            for s_col, e_col, tok in sorted(targets_by_line[y], key=lambda item: item[0], reverse=True):
                new_tok = transform_fn(tok)
                if new_tok is None:
                    continue
                updated = updated[:s_col] + new_tok + updated[e_col:]
                changed_count += 1
                line_edits.append((s_col, e_col, len(new_tok)))
                if y == sel_end_y and e_col <= sel_end_x:
                    end_line_delta += len(new_tok) - (e_col - s_col)

            if line_edits:
                line_edits.sort(key=lambda item: item[0])
                applied_by_line[y] = line_edits

            if updated != line_clean:
                N10X.Editor.SetLine(y, updated + eol)

        vim_mod = _get_vim_mod()
        vim_active = vim_mod is not None and getattr(vim_mod, "g_Opts", None) and vim_mod.g_Opts.vim_enabled
        if sel_info and not captured["used_vim_visual"] and not vim_active:
            s_pos, e_pos = sel_info
            new_ex = max(0, e_pos[0] + end_line_delta) if e_pos[0] > 0 else 0
            N10X.Editor.SetSelection(s_pos, (new_ex, e_pos[1]), cursor_index=0)
        elif captured.get("multi_sel_ranges") and not captured["used_vim_visual"] and not getattr(N10X, "_vim_ex_temp_rect", False):
            # Keep multi-cursor / Alt+Drag box selections tightly wrapped around transformed numbers
            cur_cnt = N10X.Editor.GetCursorCount()
            for idx, s_pos, e_pos in captured["multi_sel_ranges"]:
                if idx >= cur_cnt:
                    continue
                if s_pos[1] == e_pos[1]:
                    y = s_pos[1]
                    edits = applied_by_line.get(y, [])
                    delta_s = sum(nlen - (oe - os_) for os_, oe, nlen in edits if oe <= s_pos[0])
                    delta_e = sum(nlen - (oe - os_) for os_, oe, nlen in edits if oe <= e_pos[0])
                    new_sx = max(0, s_pos[0] + delta_s)
                    new_ex = max(new_sx, e_pos[0] + delta_e)
                    N10X.Editor.SetSelection((new_sx, y), (new_ex, y), cursor_index=idx)
        elif not captured["has_selection"] and captured.get("cursor_positions"):
            # Keep zero-width multi-cursors positioned cleanly inside their transformed numbers
            cur_cnt = N10X.Editor.GetCursorCount()
            for idx, cx, cy in captured["cursor_positions"]:
                if idx >= cur_cnt or cy not in applied_by_line:
                    continue
                shift = 0
                new_cx = cx
                for os_, oe, nlen in applied_by_line[cy]:
                    if oe < cx:
                        shift += nlen - (oe - os_)
                    elif os_ <= cx <= oe:
                        rel = min(cx - os_, nlen)
                        new_cx = os_ + shift + rel
                        break
                    else:
                        new_cx = cx + shift
                        break
                else:
                    new_cx = cx + shift
                ln_now = (N10X.Editor.GetLine(cy) or "").rstrip("\r\n")
                new_cx = max(0, min(len(ln_now), new_cx))
                if new_cx != cx:
                    N10X.Editor.SetCursorPos((new_cx, cy), idx)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    return changed_count


def _parse_multiplier_value(raw_expr):
    """
    Parses an int, float, or simple arithmetic fraction (e.g. '2', '-0.5', '1/2', '3/4')
    into (Decimal_value, exact_rational_flag). Returns None on invalid input.
    """
    if isinstance(raw_expr, (int, Decimal)):
        return Decimal(str(raw_expr)), True
    if isinstance(raw_expr, float):
        return Decimal(str(raw_expr)), True

    text = str(raw_expr).strip()
    if not text:
        return None
    try:
        return Decimal(text), True
    except InvalidOperation:
        pass

    try:
        tree = _num_ast.parse(text, mode="eval")

        def _eval_dec(node):
            if isinstance(node, _num_ast.Expression):
                return _eval_dec(node.body)
            if isinstance(node, _num_ast.Constant) and isinstance(node.value, (int, float)):
                seg = _num_ast.get_source_segment(text, node)
                return Decimal(seg if seg else str(node.value))
            if isinstance(node, _num_ast.UnaryOp) and isinstance(node.op, (_num_ast.UAdd, _num_ast.USub)):
                val = _eval_dec(node.operand)
                return val if isinstance(node.op, _num_ast.UAdd) else -val
            if isinstance(node, _num_ast.BinOp):
                lhs = _eval_dec(node.left)
                rhs = _eval_dec(node.right)
                if isinstance(node.op, _num_ast.Add):
                    return lhs + rhs
                if isinstance(node.op, _num_ast.Sub):
                    return lhs - rhs
                if isinstance(node.op, _num_ast.Mult):
                    return lhs * rhs
                if isinstance(node.op, _num_ast.Div):
                    return lhs / rhs
            raise ValueError("Unsupported multiplier expression")

        with localcontext() as ctx:
            ctx.prec = 28
            res = _eval_dec(tree)
        return res, ("/" not in text)
    except Exception:
        return None


def _format_decimal_clean(val, allow_repeating_round=False):
    """Formats Decimal as integer if exact whole number, otherwise clean float without trailing zeros."""
    if allow_repeating_round:
        val = val.quantize(Decimal("0.000001"))
    if val == 0:
        return "0"
    if val == val.to_integral_value():
        return str(int(val))
    s = f"{val:f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _execute_multiply_on_captured(captured, factor_input):
    parsed = _parse_multiplier_value(factor_input)
    if parsed is None:
        N10X.Editor.SetStatusBarText(f"MultiplySelection: Invalid number '{factor_input}'.")
        return

    factor_dec, is_exact = parsed

    def _mul_one(tok):
        with localcontext() as ctx:
            ctx.prec = 28
            prod = Decimal(tok) * factor_dec
        return _format_decimal_clean(prod, allow_repeating_round=(not is_exact))

    count = _apply_number_transform(captured, _mul_one)
    factor_disp = _format_decimal_clean(factor_dec, allow_repeating_round=(not is_exact))
    N10X.Editor.SetStatusBarText(f"Multiplied {count} number(s) by {factor_disp}.")


def MultiplySelection(factor=None):
    """
    Multiplies all numbers (ints and floats, including negatives) in the active selection
    (or under the cursor if nothing is selected) by `factor`.
    - If `factor` is omitted, opens an inline status-bar prompt ('Multiply by: _').
    - Outputs an integer if the result is a whole number, otherwise a clean float.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    captured = _collect_selection_number_targets()
    if captured["total_count"] == 0:
        N10X.Editor.SetStatusBarText("MultiplySelection: No numbers found in selection or under cursor.")
        return

    if factor is not None and str(factor).strip() != "":
        _execute_multiply_on_captured(captured, factor)
        return

    _open_status_prompt(
        label="Multiply by",
        hint="Enter to apply, Esc to cancel",
        on_submit=lambda expr: _execute_multiply_on_captured(captured, expr),
        allow_empty=False,
        cancel_label="Multiply",
    )


def _nearest_power_of_two_str(tok):
    """
    Approximates a number token to the closest integer power of 2 (1, 2, 4, 8, 16...),
    rounding ties up (e.g. 3 -> 4, 6 -> 8, <= 1 -> 1).
    """
    val = Decimal(tok)
    if val <= 1:
        return "1"
    n_floor = int(val)
    k = n_floor.bit_length() - 1
    p_low = 1 << k
    p_high = 1 << (k + 1)
    if (Decimal(p_high) - val) <= (val - Decimal(p_low)):
        return str(p_high)
    return str(p_low)


def ApproximatePowerOfTwo():
    """
    Replaces all numbers in the active selection (or under the cursor if nothing is selected)
    with the closest integer power of two (1, 2, 4, 8, 16...), rounding ties up.
    """
    captured = _collect_selection_number_targets()
    if captured["total_count"] == 0:
        N10X.Editor.SetStatusBarText("ApproximatePowerOfTwo: No numbers found in selection or under cursor.")
        return

    count = _apply_number_transform(captured, _nearest_power_of_two_str)
    N10X.Editor.SetStatusBarText(f"Approximated {count} number(s) to the closest power of two.")


def _parse_round_spec(raw_spec):
    """
    Parses a rounding precision specification:
      - '' or None -> (0, False)  (nearest integer)
      - '2' or 2   -> (2, False)  (up to 2 decimal places, trailing zeros stripped)
      - '2f'       -> (2, True)   (fixed 2 decimal places, trailing zeros kept)
      - '-1' or -1 -> (-1, False) (nearest 10, -2 -> nearest 100, etc.)
    Returns (decimals_int, fixed_bool) or None on invalid input.
    """
    if raw_spec is None:
        return 0, False
    if isinstance(raw_spec, bool):
        return None
    if isinstance(raw_spec, int):
        return (raw_spec, False) if abs(raw_spec) <= 20 else None

    text = str(raw_spec).strip()
    if text == "":
        return 0, False

    fixed = False
    if text[-1] in ("f", "F"):
        fixed = True
        text = text[:-1].strip()

    if not re.match(r"^[+-]?\d+$", text):
        return None

    decimals = int(text)
    if fixed and decimals < 0:
        return None
    if abs(decimals) > 20:
        return None
    return decimals, fixed


def _round_decimal_str(tok, decimals=0, fixed=False):
    """
    Rounds a numeric token using standard half-away-from-zero (ROUND_HALF_UP).
    Never emits '-0' or '-0.00'.
    """
    with localcontext() as ctx:
        ctx.prec = max(28, len(tok) + abs(decimals) + 6)
        val = Decimal(tok)
        quant = Decimal(1).scaleb(-decimals)
        rounded = val.quantize(quant, rounding=ROUND_HALF_UP)
        if rounded == 0:
            rounded = Decimal(0).quantize(quant) if (fixed and decimals > 0) else Decimal(0)
        if fixed and decimals > 0:
            return f"{rounded:.{decimals}f}"
        if decimals <= 0:
            return str(int(rounded))
        return _format_decimal_clean(rounded, allow_repeating_round=False)


def _execute_round_on_captured(captured, spec_input):
    parsed = _parse_round_spec(spec_input)
    if parsed is None:
        N10X.Editor.SetStatusBarText(f"RoundSelection: Invalid decimal places '{spec_input}'.")
        return

    decimals, fixed = parsed
    count = _apply_number_transform(
        captured,
        lambda tok: _round_decimal_str(tok, decimals=decimals, fixed=fixed),
    )
    if decimals == 0:
        desc = "nearest integer"
    elif decimals > 0:
        suffix = " (fixed)" if fixed else ""
        noun = "decimal" if decimals == 1 else "decimals"
        desc = f"{decimals} {noun}{suffix}"
    else:
        desc = f"nearest {10 ** (-decimals)}"
    N10X.Editor.SetStatusBarText(f"Rounded {count} number(s) to {desc}.")


def RoundSelection(decimals=None):
    """
    Rounds all numbers under the active selection (multi-cursor, block/rectangular,
    standard selection, Vim Visual / Visual-Line / Visual-Block, or under cursors
    when nothing is selected) using standard half-away-from-zero rounding.
    - If `decimals` is omitted, opens an inline status-bar prompt:
        * Press Enter immediately (or '0') to round to nearest integer.
        * Type N (e.g. '2') to round to N decimal places (trailing zeros stripped).
        * Type Nf (e.g. '2f') to round to fixed N decimal places (keep trailing zeros).
        * Type -N (e.g. '-1') to round to nearest 10^N.
    - If `decimals` is passed directly (e.g. RoundSelection(2) or :RoundSelection 2), applies immediately.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    captured = _collect_selection_number_targets()
    if captured["total_count"] == 0:
        N10X.Editor.SetStatusBarText("RoundSelection: No numbers found in selection or under cursor.")
        return

    if decimals is not None:
        _execute_round_on_captured(captured, decimals)
        return

    _open_status_prompt(
        label="Round decimals",
        hint="Enter = 0 (integer), or type digits (e.g. 2, 2f, -1), Esc = cancel",
        on_submit=lambda expr: _execute_round_on_captured(captured, expr),
        allow_empty=True,
        cancel_label="Round",
    )


_MATH_PI_DEC = Decimal("3.141592653589793238462643383")
_MATH_E_DEC  = Decimal("2.718281828459045235360287471")


def _compile_math_expr(raw_expr):
    """
    Compiles a safe Decimal arithmetic expression over variable `x`.
    Supports shorthand operator prefixes: '+50', '-86.35', '*2', '/1000', '//2', '%360', '**2',
    as well as full expressions like 'x * 2 + 10', '(x - 5) / 1000', 'abs(x)', 'sqrt(x)', 'round(x, 2)'.
    Returns (callable(Decimal) -> Decimal, allow_repeating_round_bool, normalized_expr) or None.
    """
    text = str(raw_expr).strip()
    if not text:
        return None

    # Expand shorthand prefix operators (e.g. '+50' -> 'x + 50', '/1000' -> 'x / 1000')
    if re.match(r"^(?:\*\*|//|[+\-*/%])", text):
        # Note: treat bare '-x' as unary negation of x, not 'x - x'
        if not re.match(r"^[+-]\s*[xX]\b", text):
            text = f"x {text}"

    try:
        tree = _num_ast.parse(text, mode="eval")
    except SyntaxError:
        return None

    uses_approx = ("/" in text and "//" not in text) or ("sqrt" in text.lower()) or bool(
        re.search(r"\b(?:pi|e)\b", text, re.IGNORECASE)
    )

    def _eval_node(node, x_val):
        if isinstance(node, _num_ast.Expression):
            return _eval_node(node.body, x_val)
        if isinstance(node, _num_ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            seg = _num_ast.get_source_segment(text, node)
            return Decimal(seg if seg else str(node.value))
        if isinstance(node, _num_ast.Name):
            low = node.id.lower()
            if low == "x":
                return x_val
            if low == "pi":
                return _MATH_PI_DEC
            if low == "e":
                return _MATH_E_DEC
            raise ValueError(f"Unknown identifier: {node.id}")
        if isinstance(node, _num_ast.UnaryOp):
            val = _eval_node(node.operand, x_val)
            if isinstance(node.op, _num_ast.UAdd):
                return val
            if isinstance(node.op, _num_ast.USub):
                return -val
            raise ValueError("Unsupported unary op")
        if isinstance(node, _num_ast.BinOp):
            lhs = _eval_node(node.left, x_val)
            rhs = _eval_node(node.right, x_val)
            if isinstance(node.op, _num_ast.Add):
                return lhs + rhs
            if isinstance(node.op, _num_ast.Sub):
                return lhs - rhs
            if isinstance(node.op, _num_ast.Mult):
                return lhs * rhs
            if isinstance(node.op, _num_ast.Div):
                return lhs / rhs
            if isinstance(node.op, _num_ast.FloorDiv):
                return lhs // rhs
            if isinstance(node.op, _num_ast.Mod):
                return lhs % rhs
            if isinstance(node.op, _num_ast.Pow):
                if rhs == rhs.to_integral_value():
                    return lhs ** int(rhs)
                return Decimal(str(float(lhs) ** float(rhs)))
            raise ValueError("Unsupported binary op")
        if isinstance(node, _num_ast.Call) and isinstance(node.func, _num_ast.Name):
            fname = node.func.id.lower()
            args = [_eval_node(a, x_val) for a in node.args]
            if fname == "abs" and len(args) == 1:
                return abs(args[0])
            if fname == "sqrt" and len(args) == 1:
                return args[0].sqrt()
            if fname == "min" and len(args) >= 2:
                return min(args)
            if fname == "max" and len(args) >= 2:
                return max(args)
            if fname == "round" and len(args) in (1, 2):
                nd = int(args[1]) if len(args) == 2 else 0
                q = Decimal(1).scaleb(-nd)
                return args[0].quantize(q, rounding=ROUND_HALF_UP)
            raise ValueError(f"Unsupported function: {fname}")
        raise ValueError("Unsupported expression")

    # Validate AST on a probe value before touching buffer
    try:
        with localcontext() as ctx:
            ctx.prec = 28
            _eval_node(tree, Decimal("1"))
    except Exception:
        return None

    def _fn(x_val):
        with localcontext() as ctx:
            ctx.prec = 28
            return _eval_node(tree, x_val)

    return _fn, uses_approx, text


def _execute_math_on_captured(captured, raw_expr):
    compiled = _compile_math_expr(raw_expr)
    if compiled is None:
        N10X.Editor.SetStatusBarText(f"MathSelection: Invalid expression '{raw_expr}'.")
        return

    eval_fn, uses_approx, norm_expr = compiled

    def _transform_one(tok):
        try:
            res = eval_fn(Decimal(tok))
        except Exception:
            return None
        return _format_decimal_clean(res, allow_repeating_round=uses_approx)

    count = _apply_number_transform(captured, _transform_one)
    N10X.Editor.SetStatusBarText(f"Applied '{norm_expr}' to {count} number(s).")


def MathSelection(expr=None):
    """
    Applies a math expression or offset across all numbers in the active selection
    (multi-cursor, block/rectangular, standard, Vim Visual) or under active cursors.
    - Shorthand prefixes: '+50', '-86.35', '*2', '/1000', '//2', '%360', '**2'
    - Full expressions: 'x * 2 + 10', '(x - 5) / 1000', 'abs(x)', 'sqrt(x)', 'round(x, 2)'
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    captured = _collect_selection_number_targets()
    if captured["total_count"] == 0:
        N10X.Editor.SetStatusBarText("MathSelection: No numbers found in selection or under cursor.")
        return

    if expr is not None and str(expr).strip() != "":
        _execute_math_on_captured(captured, expr)
        return

    _open_status_prompt(
        label="Math (x)",
        hint="e.g. +50, -86.35, /1000, x*2+5 | Enter to apply, Esc to cancel",
        on_submit=lambda typed: _execute_math_on_captured(captured, typed),
        allow_empty=False,
        cancel_label="Math",
    )


def StatsSelection():
    """
    Computes count, sum, average, min, max, and range (Δ = max - min) across all
    numbers in the active selection (multi-cursor, block, standard, Vim Visual)
    or under active cursors, and displays the summary in the status bar.
    """
    captured = _collect_selection_number_targets()
    if captured["total_count"] == 0:
        N10X.Editor.SetStatusBarText("StatsSelection: No numbers found in selection or under cursor.")
        return

    vals = []
    for y in sorted(captured["targets_by_line"].keys()):
        for _, _, tok in captured["targets_by_line"][y]:
            try:
                vals.append(Decimal(tok))
            except InvalidOperation:
                pass

    if not vals:
        N10X.Editor.SetStatusBarText("StatsSelection: No valid numbers found.")
        return

    with localcontext() as ctx:
        ctx.prec = 28
        cnt = len(vals)
        total = sum(vals, Decimal(0))
        avg = total / Decimal(cnt)
        lo = min(vals)
        hi = max(vals)
        span = hi - lo

    sum_s = _format_decimal_clean(total, allow_repeating_round=False)
    avg_s = _format_decimal_clean(avg, allow_repeating_round=True)
    lo_s  = _format_decimal_clean(lo, allow_repeating_round=False)
    hi_s  = _format_decimal_clean(hi, allow_repeating_round=False)
    sp_s  = _format_decimal_clean(span, allow_repeating_round=False)

    N10X.Editor.SetStatusBarText(
        f"Stats ({cnt}): sum={sum_s} | avg={avg_s} | min={lo_s} | max={hi_s} | Δ={sp_s}"
    )


RE_2IF_SECTION = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)\b(.*)$")
RE_2IF_COMMENT_BANNER = re.compile(r"^[ \t]*#[ \t]*[=\-*]{2,}[ \t]*(.+?)[ \t]*[=\-*]*$")
RE_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")


def _collect_document_sections():
    """
    Scans the current buffer for navigable sections:
      - For .md/.markdown: Markdown headings (# .. ######), skipping fenced code blocks.
      - For .2if/.uflex2f (and other plain-text decks): non-indented keyword headers
        (e.g. GEOM EL_OFIL_1_G CLOSED) plus banner comments (# === Section ===).
    Returns list of (display_label, filename, line_index, char_index).
    """
    filename = N10X.Editor.GetCurrentFilename() or ""
    line_count = N10X.Editor.GetLineCount()
    is_md = filename.lower().endswith((".md", ".markdown"))
    sections = []

    if is_md:
        in_fence = False
        fence_char = ""
        for y in range(line_count):
            line = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
            s = line.lstrip(" \t")
            if s.startswith("```") or s.startswith("~~~"):
                fc = s[0]
                if not in_fence:
                    in_fence = True
                    fence_char = fc
                elif fc == fence_char:
                    in_fence = False
                continue
            if in_fence:
                continue
            m = RE_MD_HEADING.match(line)
            if m:
                hashes, title = m.groups()
                sections.append((f"L{y + 1}: {hashes} {title}", filename, y, 0))
        return sections

    for y in range(line_count):
        raw = N10X.Editor.GetLine(y)
        if not raw:
            continue
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue

        m_banner = RE_2IF_COMMENT_BANNER.match(line)
        if m_banner:
            title = m_banner.group(1).strip()
            if title and not all(ch in "=-*# " for ch in title):
                sections.append((f"L{y + 1}: # {title[:56]}", filename, y, 0))
            continue

        if line[0] in (" ", "\t", "#"):
            continue

        m_sec = RE_2IF_SECTION.match(line)
        if m_sec:
            tokens = RE_NON_WS.findall(line)
            preview = " ".join(tokens[:4])
            if len(preview) > 60:
                preview = preview[:57] + "..."
            sections.append((f"L{y + 1}: {preview}", filename, y, 0))

    return sections


def JumpTo2ifSection():
    """
    Opens 10x's fuzzy Find Symbol panel populated with every top-level section / keyword
    in the current .2if / .uflex2f file (or headings in a Markdown file) for instant jumping.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    all_sections = _collect_document_sections()
    if not all_sections:
        N10X.Editor.SetStatusBarText("JumpTo2ifSection: No sections found in current file.")
        return

    def _on_filter(filter_text):
        terms = [t.lower() for t in (filter_text or "").split() if t]
        if not terms:
            matched = all_sections
        else:
            matched = [s for s in all_sections if all(t in s[0].lower() for t in terms)]
        N10X.Editor.SetFindSymbolPanelSymbols(matched)

    N10X.Editor.ShowFindSymbolPanel(_on_filter)


# Register interactive status-bar prompt interceptors & Vim ':' user-command hooks
N10X.Editor.AddOnInterceptKeyFunction(_on_status_prompt_key)
N10X.Editor.AddOnInterceptCharKeyFunction(_on_status_prompt_char)
N10X.Editor.AddOnFileLosingFocusFunction(_on_status_prompt_focus_lost)

if not hasattr(N10X, "_user_commands"):
    N10X._user_commands = {}
N10X._user_commands["NormalizeWhitespace"] = NormalizeWhitespace
N10X._user_commands["AlignBy"] = AlignBy
N10X._user_commands["NormalizeAndAlign"] = NormalizeAndAlign
N10X._user_commands["MultiplySelection"] = MultiplySelection
N10X._user_commands["ApproximatePowerOfTwo"] = ApproximatePowerOfTwo
N10X._user_commands["RoundSelection"] = RoundSelection
N10X._user_commands["MathSelection"] = MathSelection
N10X._user_commands["StatsSelection"] = StatsSelection
N10X._user_commands["IncrementList"] = IncrementList
N10X._user_commands["ToggleCheckbox"] = ToggleCheckbox
N10X._user_commands["RemoveCheckbox"] = RemoveCheckbox
N10X._user_commands["FormatMarkdownTables"] = FormatMarkdownTables
N10X._user_commands["JumpTo2ifSection"] = JumpTo2ifSection


# ========================================================================
# SMART ALT+DRAG RECT-SELECT FILTER (SKIP EMPTY / BLANK-COLUMN LINES)
# ========================================================================
import ctypes as _rect_ctypes

_smart_rect_select_enabled = True
_rect_drag_active = False
_rect_drag_watcher_registered = False
_rect_drag_anchor = None
_rect_drag_saw_lbutton = False
_rect_test_key_state_override = None  # Optional callable(vk) -> bool for unit tests


def _is_vk_down(vk_code):
    if _rect_test_key_state_override is not None:
        return bool(_rect_test_key_state_override(vk_code))
    if sys.platform == "win32":
        try:
            return bool(_rect_ctypes.windll.user32.GetAsyncKeyState(vk_code) & 0x8000)
        except Exception:
            return False
    return False


def _is_lbutton_down():
    return _is_vk_down(0x01)  # VK_LBUTTON


def _is_alt_down():
    return _is_vk_down(0x12)  # VK_MENU


def _get_tab_width():
    try:
        raw = N10X.Editor.GetSetting("TabWidth")
        if raw and str(raw).strip().isdigit():
            return max(1, int(str(raw).strip()))
    except Exception:
        pass
    return 4


def _char_to_visual_col(line_clean, char_idx, tab_w):
    col = 0
    limit = min(max(0, char_idx), len(line_clean))
    for i in range(limit):
        if line_clean[i] == "\t":
            col += tab_w - (col % tab_w)
        else:
            col += 1
    return col


def _cursor_touches_non_ws(line_clean, cx):
    """Returns True if a caret at column `cx` sits on or immediately after a non-whitespace character."""
    n = len(line_clean)
    if n == 0:
        return False
    if cx < n and not line_clean[cx].isspace():
        return True
    if cx > 0 and cx <= n and not line_clean[cx - 1].isspace():
        return True
    return False


def FilterEmptyCursors(anchor_pos=None, silent_if_single=False):
    """
    Prunes cursors from an active multi-cursor / Alt+Drag column selection when a line
    is empty, too short to reach the chosen column, or has only blank whitespace at
    the chosen column (when the anchor column contains a character).
    """
    cursor_count = N10X.Editor.GetCursorCount()
    if cursor_count <= 1:
        if not silent_if_single:
            N10X.Editor.SetStatusBarText("FilterEmptyCursors: Requires multiple cursors.")
        return 0

    line_count = N10X.Editor.GetLineCount()
    tab_w = _get_tab_width()
    infos = []

    for idx in range(cursor_count):
        cx, cy = N10X.Editor.GetCursorPos(idx)
        sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
        if (sp[1], sp[0]) > (ep[1], ep[0]):
            sp, ep = ep, sp
        line_clean = (N10X.Editor.GetLine(cy) or "").rstrip("\r\n") if 0 <= cy < line_count else ""
        s_x = sp[0] if sp[1] == cy else cx
        e_x = ep[0] if ep[1] == cy else cx
        s_vis = _char_to_visual_col(line_clean, s_x, tab_w)
        e_vis = _char_to_visual_col(line_clean, e_x, tab_w)
        vis_len = _char_to_visual_col(line_clean, len(line_clean), tab_w)
        infos.append({
            "idx": idx,
            "cx": cx,
            "cy": cy,
            "s_x": s_x,
            "e_x": e_x,
            "s_vis": s_vis,
            "e_vis": e_vis,
            "vis_len": vis_len,
            "line": line_clean,
        })

    target_vis_x1 = max(item["s_vis"] for item in infos)
    target_vis_x2 = max(item["e_vis"] for item in infos)
    is_box_select = target_vis_x2 > target_vis_x1

    # Direction-independent check: did ANY line in the dragged column have a visible character there?
    # If yes, skip lines that only have whitespace in that column (e.g. indented continuation lines).
    # If no (deliberate pure-whitespace gutter drag), still skip empty & short lines.
    if is_box_select:
        column_has_text = any(
            item["line"].strip()
            and item["s_vis"] >= target_vis_x1
            and item["line"][item["s_x"] : item["e_x"]].strip() != ""
            for item in infos
        )
    else:
        if target_vis_x1 == 0:
            column_has_text = any(
                item["line"].strip() and not item["line"][0].isspace()
                for item in infos
            )
        else:
            column_has_text = any(
                item["line"].strip()
                and item["s_vis"] >= target_vis_x1
                and _cursor_touches_non_ws(item["line"], item["cx"])
                for item in infos
            )

    to_remove = []
    for item in infos:
        ln = item["line"]
        # 1. Always ignore empty or whitespace-only lines
        if ln.strip() == "":
            to_remove.append(item["idx"])
            continue

        if is_box_select:
            # 2. Line doesn't reach the chosen column start
            if item["vis_len"] <= target_vis_x1 or item["s_vis"] < target_vis_x1:
                to_remove.append(item["idx"])
                continue
            # 3. Chosen box slice contains only blank spaces (e.g. indented continuation lines under col 0)
            if column_has_text and ln[item["s_x"] : item["e_x"]].strip() == "":
                to_remove.append(item["idx"])
                continue
        else:
            # 2. Line doesn't reach the chosen column (cursor was clamped left to EOL)
            if item["vis_len"] < target_vis_x1 or item["s_vis"] < target_vis_x1:
                to_remove.append(item["idx"])
                continue
            # 3. Line reaches the column, but has no non-whitespace character at the chosen position
            if column_has_text:
                if target_vis_x1 == 0:
                    if ln[0].isspace():
                        to_remove.append(item["idx"])
                        continue
                elif not _cursor_touches_non_ws(ln, item["cx"]):
                    to_remove.append(item["idx"])
                    continue

    if not to_remove:
        return 0

    if len(to_remove) >= cursor_count:
        N10X.Editor.ClearMultiCursor()
        N10X.Editor.SetStatusBarText("Rect select: no characters in chosen column.")
        return len(to_remove) - 1

    # Remove in descending index order so lower cursor indices remain valid
    for idx in sorted(to_remove, reverse=True):
        N10X.Editor.RemoveCursor(idx)

    kept = cursor_count - len(to_remove)
    N10X.Editor.SetStatusBarText(f"Rect select: kept {kept} cursor(s) (skipped {len(to_remove)} blank/short line(s)).")
    return len(to_remove)


def _stop_rect_drag_watcher():
    global _rect_drag_watcher_registered
    if _rect_drag_watcher_registered:
        _rect_drag_watcher_registered = False
        try:
            N10X.Editor.RemoveUpdateFunction(_watch_rect_drag_end)
        except Exception:
            pass


def _finalize_rect_drag_cursors(saved_anchor):
    N10X._rect_drag_active = False
    if not _smart_rect_select_enabled:
        return
    if not N10X.Editor.TextEditorHasFocus():
        return
    FilterEmptyCursors(anchor_pos=saved_anchor, silent_if_single=True)


def _schedule_rect_drag_finish():
    global _rect_drag_active, _rect_drag_anchor, _rect_drag_saw_lbutton
    if not _rect_drag_active:
        return
    saved_anchor = _rect_drag_anchor
    _rect_drag_active = False
    _rect_drag_anchor = None
    _rect_drag_saw_lbutton = False
    _stop_rect_drag_watcher()
    N10X.Editor.CallOnMainThread(lambda: _finalize_rect_drag_cursors(saved_anchor))


def _watch_rect_drag_end():
    global _rect_drag_saw_lbutton, _rect_drag_anchor
    if not _rect_drag_active:
        _stop_rect_drag_watcher()
        return
    if _is_lbutton_down():
        _rect_drag_saw_lbutton = True
        if _rect_drag_anchor is None and N10X.Editor.GetCursorCount() >= 1:
            _rect_drag_anchor = N10X.Editor.GetCursorPos(0)
        return
    # Left mouse button is now up -> drag motion has stopped!
    _schedule_rect_drag_finish()


def _begin_rect_drag(anchor_pos=None):
    global _rect_drag_active, _rect_drag_watcher_registered, _rect_drag_anchor, _rect_drag_saw_lbutton
    if not _smart_rect_select_enabled:
        return
    _rect_drag_active = True
    N10X._rect_drag_active = True
    if anchor_pos is not None:
        _rect_drag_anchor = anchor_pos
    _rect_drag_saw_lbutton = _is_lbutton_down()
    if not _rect_drag_watcher_registered:
        _rect_drag_watcher_registered = True
        N10X.Editor.AddUpdateFunction(_watch_rect_drag_end)


def _on_rect_drag_key(key, shift, control, alt):
    if _smart_rect_select_enabled and alt and key == "MouseLeftButton":
        _begin_rect_drag()
    return False


def _on_rect_drag_mouse_started(pos):
    if _smart_rect_select_enabled and (_rect_drag_active or _is_alt_down()):
        _begin_rect_drag(anchor_pos=pos)
    return False


def _on_rect_drag_mouse_finished(pos):
    if _rect_drag_active:
        _schedule_rect_drag_finish()


def ToggleSmartRectSelect():
    """Toggles automatic skipping of empty/short/blank lines after Alt+Drag column selection."""
    global _smart_rect_select_enabled
    _smart_rect_select_enabled = not _smart_rect_select_enabled
    state_str = "ON" if _smart_rect_select_enabled else "OFF"
    N10X.Editor.SetStatusBarText(f"Smart Alt+Drag Rect Select: {state_str}")


N10X.Editor.AddOnInterceptKeyFunction(_on_rect_drag_key)
N10X.Editor.AddMouseSelectStartedFunction(_on_rect_drag_mouse_started)
N10X.Editor.AddMouseSelectFinishedFunction(_on_rect_drag_mouse_finished)

N10X._user_commands["FilterEmptyCursors"] = FilterEmptyCursors
N10X._user_commands["ToggleSmartRectSelect"] = ToggleSmartRectSelect
N10X._user_commands["ToggleUflex2fComment"] = ToggleUflex2fComment
N10X._user_commands["CommentUflex2f"] = CommentUflex2f
N10X._user_commands["UncommentUflex2f"] = UncommentUflex2f
N10X._user_commands["Clean2ifFile"] = Clean2ifFile


# ========================================================================
# INCREMENTAL SCREEN JUMP (SNEAK / FLASH-STYLE JUMP TO ANY CHARACTER)
# ========================================================================
_jump_state = None
_jump_last_query = ""


def _jump_viewport_bounds(origin_y, line_count, whole_file=False):
    if line_count <= 0:
        return 0, -1
    if whole_file:
        return 0, line_count - 1
    try:
        scroll_y = int(N10X.Editor.GetScrollLine())
    except Exception:
        scroll_y = 0
    try:
        vis_cnt = int(N10X.Editor.GetVisibleLineCount())
    except Exception:
        vis_cnt = 60
    if vis_cnt <= 0:
        vis_cnt = 60
    y1 = max(0, scroll_y)
    y2 = min(line_count - 1, scroll_y + vis_cnt - 1)
    if not (y1 <= origin_y <= y2):
        half = max(15, vis_cnt // 2)
        y1 = max(0, origin_y - half)
        y2 = min(line_count - 1, origin_y + half)
    return y1, y2


def _jump_find_matches(query, origin_pos, whole_file=False, reading_order=False):
    """
    Finds all occurrences of `query` in the visible viewport (or whole file).
    Uses smartcase: case-insensitive when `query` is all lowercase, case-sensitive
    when `query` contains any uppercase character.
    """
    if not query:
        return []
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return []

    ox, oy = origin_pos
    y1, y2 = _jump_viewport_bounds(oy, line_count, whole_file=whole_file)
    match_case = any(c.isupper() for c in query)
    needle = query if match_case else query.lower()

    raw_matches = []
    for y in range(y1, y2 + 1):
        raw_line = N10X.Editor.GetLine(y)
        if not raw_line:
            continue
        line_clean = raw_line.rstrip("\r\n")
        hay = line_clean if match_case else line_clean.lower()
        pos = 0
        while True:
            idx = hay.find(needle, pos)
            if idx < 0:
                break
            raw_matches.append((idx, y))
            pos = idx + 1

    if reading_order or len(raw_matches) <= 1:
        return raw_matches

    origin_match = []
    others = []
    for m in raw_matches:
        if m == (ox, oy):
            origin_match.append(m)
        else:
            others.append(m)

    def _dist_key(pt):
        mx, my = pt
        dy = abs(my - oy)
        if dy == 0:
            return (0, 0 if mx > ox else 1, abs(mx - ox))
        return (dy, 0 if my > oy else 1, abs(mx - ox))

    others.sort(key=_dist_key)
    return others + origin_match


def _jump_clear_visuals():
    try:
        N10X.Editor.SetFindText("", False, False, False, False, (-1, -1))
    except Exception:
        pass
    try:
        N10X.Editor.ClearLineColours()
    except Exception:
        pass
    try:
        N10X.Editor.ClearStatusBarColour()
    except Exception:
        pass


def _jump_update_preview():
    st = _jump_state
    if st is None:
        return

    query = st["query"]
    matches = st["matches"]
    vim_mod = _get_vim_mod()
    scope_tag = " [file]" if st["whole_file"] else ""

    if query and matches:
        idx = st["index"] % len(matches)
        st["index"] = idx
        mx, my = matches[idx]
        match_case = any(c.isupper() for c in query)
        try:
            N10X.Editor.SetFindText(query, match_case, False, False, False, (-1, -1))
        except Exception:
            pass
        try:
            N10X.Editor.ClearLineColours()
            N10X.Editor.SetLineColour(my, (42, 72, 108))
        except Exception:
            pass
        try:
            N10X.Editor.SetStatusBarColour((36, 78, 120))
        except Exception:
            pass

        if st["vim_visual"] and vim_mod is not None:
            vim_mod.set_cursor(mx, my, allow_past_eol=(vim_mod.g_Mode == vim_mod.Mode.VISUAL_BLOCK))
            vim_mod.update_visual_selection()
        else:
            N10X.Editor.SetCursorPos((mx, my))
            N10X.Editor.ScrollCursorIntoView()
            N10X.Editor.SetSelection((mx + len(query), my), (mx, my), cursor_index=0)

        N10X.Editor.SetStatusBarText(
            f"Jump{scope_tag}: {query}_   "
            f"[{idx + 1}/{len(matches)}  L{my + 1}:C{mx + 1} | "
            f"Tab/S-Tab: cycle | Enter: jump | S-Enter: end | Esc: cancel]"
        )
    else:
        try:
            N10X.Editor.SetFindText("", False, False, False, False, (-1, -1))
        except Exception:
            pass
        try:
            N10X.Editor.ClearLineColours()
        except Exception:
            pass

        ox, oy = st["origin_pos"]
        if st["vim_visual"] and vim_mod is not None:
            vim_mod.set_cursor(ox, oy, allow_past_eol=(vim_mod.g_Mode == vim_mod.Mode.VISUAL_BLOCK))
            vim_mod.update_visual_selection()
        else:
            N10X.Editor.ClearSelection()
            N10X.Editor.SetCursorPos((ox, oy))

        if not query:
            try:
                N10X.Editor.SetStatusBarColour((36, 78, 120))
            except Exception:
                pass
            if _jump_last_query:
                N10X.Editor.SetStatusBarText(
                    f"Jump{scope_tag}: _   "
                    f"[type chars | Tab: repeat '{_jump_last_query}' | Ctrl+A: file | Esc: cancel]"
                )
            else:
                N10X.Editor.SetStatusBarText(
                    f"Jump{scope_tag}: _   "
                    f"[type 1-2+ chars | Tab/S-Tab: next/prev | Ctrl+A: file | Esc: cancel]"
                )
        else:
            try:
                N10X.Editor.SetStatusBarColour((125, 50, 50))
            except Exception:
                pass
            if not st["whole_file"]:
                N10X.Editor.SetStatusBarText(
                    f"Jump: {query}_   [0 matches on screen | Ctrl+A: search whole file | Backspace | Esc]"
                )
            else:
                N10X.Editor.SetStatusBarText(
                    f"Jump [file]: {query}_   [0 matches in file | Backspace | Esc]"
                )


def _jump_recompute_and_preview():
    st = _jump_state
    if st is None:
        return
    st["matches"] = _jump_find_matches(st["query"], st["origin_pos"], whole_file=st["whole_file"])
    st["index"] = 0
    _jump_update_preview()


def _jump_apply_target(origin_pos, target_pos, query, vim_active, vim_visual, vim_operator, land_at_end=False):
    vim_mod = _get_vim_mod() if vim_active else None
    mx, my = target_pos
    qlen = len(query)

    if land_at_end:
        if vim_mod is not None and vim_mod.g_Mode != vim_mod.Mode.INSERT:
            target_x = mx + max(0, qlen - 1)
        else:
            target_x = mx + qlen
    else:
        target_x = mx

    if vim_mod is not None and vim_operator:
        N10X.Editor.ClearSelection()
        vim_mod.set_cursor(origin_pos[0], origin_pos[1], update_curswant=False, scroll_into_view=False)
        vim_mod._apply_motion_result(
            vim_mod.MotionResult((target_x, my), inclusive=land_at_end, is_jump=True)
        )
        vim_mod.update_cursor_and_status()
        return

    if vim_mod is not None and vim_visual:
        vim_mod.set_cursor(target_x, my, allow_past_eol=(vim_mod.g_Mode == vim_mod.Mode.VISUAL_BLOCK))
        vim_mod.update_visual_selection()
        vim_mod.update_cursor_and_status()
        return

    N10X.Editor.ClearSelection()
    if vim_mod is not None and vim_mod.g_Mode == vim_mod.Mode.NORMAL:
        vim_mod.g_Marks.record_jump(origin_pos)
        vim_mod.set_cursor(target_x, my)
        vim_mod.update_cursor_and_status()
    else:
        N10X.Editor.SetCursorPos((target_x, my))
        N10X.Editor.ScrollCursorIntoView()
        if vim_mod is not None:
            vim_mod.update_cursor_and_status()
        else:
            N10X.Editor.SetStatusBarText(f"Jumped to '{query}' (L{my + 1}:C{target_x + 1})")


def _jump_finish(confirm=True, land_at_end=False):
    global _jump_state, _jump_last_query
    st = _jump_state
    if st is None:
        return
    _jump_state = None
    N10X._modal_input_active = False
    _jump_clear_visuals()

    vim_mod = _get_vim_mod() if st["vim_active"] else None
    ox, oy = st["origin_pos"]

    if not confirm or not st["matches"]:
        if st["vim_visual"] and vim_mod is not None:
            vim_mod.set_cursor(ox, oy, allow_past_eol=(vim_mod.g_Mode == vim_mod.Mode.VISUAL_BLOCK))
            vim_mod.update_visual_selection()
        else:
            N10X.Editor.ClearSelection()
            N10X.Editor.SetCursorPos((ox, oy))
            if vim_mod is not None and st["vim_operator"]:
                vim_mod.g_Pending.reset()
                vim_mod.g_CurrentCmdEvents.clear()
        try:
            N10X.Editor.SetScrollLine(st["origin_scroll"])
        except Exception:
            pass
        if vim_mod is not None:
            vim_mod.update_cursor_and_status()
        else:
            msg = "Jump cancelled." if not confirm else f"Jump: '{st['query']}' not found."
            N10X.Editor.SetStatusBarText(msg)
        return

    _jump_last_query = st["query"]
    target = st["matches"][st["index"] % len(st["matches"])]
    _jump_apply_target(
        origin_pos=st["origin_pos"],
        target_pos=target,
        query=st["query"],
        vim_active=st["vim_active"],
        vim_visual=st["vim_visual"],
        vim_operator=st["vim_operator"],
        land_at_end=land_at_end,
    )


def _jump_detect_vim_context():
    vim_mod = _get_vim_mod()
    vim_active = bool(
        vim_mod is not None
        and getattr(vim_mod, "g_Opts", None)
        and vim_mod.g_Opts.vim_enabled
        and getattr(vim_mod, "g_Mode", None) != getattr(getattr(vim_mod, "Mode", None), "SUSPENDED", -1)
    )
    vim_visual = bool(vim_active and getattr(vim_mod, "in_visual_mode", lambda: False)())
    vim_operator = bool(
        vim_active
        and not vim_visual
        and getattr(vim_mod, "g_Mode", None) == getattr(getattr(vim_mod, "Mode", None), "NORMAL", -1)
        and getattr(getattr(vim_mod, "g_Pending", None), "operator", None) is not None
    )
    return vim_active, vim_visual, vim_operator


def JumpToChar(query=None):
    """
    Incremental Screen Jump (Sneak / Flash-style):
    - Trigger via Alt+J, 10x Command Panel (JumpToChar), or Vim ':JumpToChar [query]'.
    - Type 1, 2, or more characters to highlight all visible matches and preview the nearest one live.
    - Smartcase: lowercase matches case-insensitively; any uppercase matches case-sensitively.
    - Keys while active:
        * Tab / Down / Ctrl+N / Alt+J : next match (wraps around)
        * Shift+Tab / Up / Ctrl+P     : previous match
        * Enter                       : jump to start of active match
        * Shift+Enter                 : jump to end of active match
        * Ctrl+A                      : toggle viewport-only vs whole-file scope
        * Backspace / Ctrl+U          : edit / clear query
        * Esc / Ctrl+C                : cancel and restore original cursor
    - Integrates with Vim Normal (records jumplist for <C-o>), Visual, and Operator-pending (d/c/y + Alt+J).
    """
    global _jump_state, _jump_last_query
    if not N10X.Editor.TextEditorHasFocus() and query is None:
        return

    if _status_prompt_state is not None:
        _close_status_prompt()

    origin_pos = N10X.Editor.GetCursorPos()
    try:
        origin_scroll = int(N10X.Editor.GetScrollLine())
    except Exception:
        origin_scroll = 0

    vim_active, vim_visual, vim_operator = _jump_detect_vim_context()

    # Direct non-interactive call, e.g. JumpToChar("co") or :JumpToChar co
    if query is not None and str(query) != "":
        q = str(query)
        matches = _jump_find_matches(q, origin_pos, whole_file=False)
        if not matches:
            matches = _jump_find_matches(q, origin_pos, whole_file=True)
        if not matches:
            N10X.Editor.SetStatusBarText(f"JumpToChar: '{q}' not found.")
            return
        _jump_last_query = q
        _jump_apply_target(
            origin_pos=origin_pos,
            target_pos=matches[0],
            query=q,
            vim_active=vim_active,
            vim_visual=vim_visual,
            vim_operator=vim_operator,
            land_at_end=False,
        )
        return

    _jump_state = {
        "query": "",
        "matches": [],
        "index": 0,
        "whole_file": False,
        "origin_pos": origin_pos,
        "origin_scroll": origin_scroll,
        "vim_active": vim_active,
        "vim_visual": vim_visual,
        "vim_operator": vim_operator,
    }
    N10X._modal_input_active = True
    _jump_update_preview()


def _jump_step_last(forward=True):
    if not _jump_last_query:
        N10X.Editor.SetStatusBarText("JumpToChar: No previous jump query.")
        return
    if not N10X.Editor.TextEditorHasFocus():
        return

    origin_pos = N10X.Editor.GetCursorPos()
    ox, oy = origin_pos
    matches = _jump_find_matches(_jump_last_query, origin_pos, whole_file=False, reading_order=True)
    if len(matches) <= 1:
        matches = _jump_find_matches(_jump_last_query, origin_pos, whole_file=True, reading_order=True)
    if not matches:
        N10X.Editor.SetStatusBarText(f"JumpToChar: '{_jump_last_query}' not found.")
        return

    target = None
    if forward:
        for mx, my in matches:
            if (my, mx) > (oy, ox):
                target = (mx, my)
                break
        if target is None:
            target = matches[0]
    else:
        for mx, my in reversed(matches):
            if (my, mx) < (oy, ox):
                target = (mx, my)
                break
        if target is None:
            target = matches[-1]

    vim_active, vim_visual, vim_operator = _jump_detect_vim_context()
    _jump_apply_target(
        origin_pos=origin_pos,
        target_pos=target,
        query=_jump_last_query,
        vim_active=vim_active,
        vim_visual=vim_visual,
        vim_operator=vim_operator,
        land_at_end=False,
    )


def JumpToCharNext():
    """Jumps forward to the next occurrence of the last JumpToChar query."""
    _jump_step_last(forward=True)


def JumpToCharPrev():
    """Jumps backward to the previous occurrence of the last JumpToChar query."""
    _jump_step_last(forward=False)


def _on_jump_key(key, shift, control, alt):
    st = _jump_state
    if st is None:
        if (
            alt
            and not control
            and not shift
            and key.upper() == "J"
            and not getattr(N10X, "_modal_input_active", False)
            and N10X.Editor.TextEditorHasFocus()
        ):
            JumpToChar()
            return True
        return False

    if key in ("Shift", "Control", "Alt"):
        return False

    if key == "Escape" or (control and key.upper() in ("C", "OPENBRACKET")):
        _jump_finish(confirm=False)
        return True

    if key in ("Enter", "Return"):
        if not st["query"] and _jump_last_query:
            st["query"] = _jump_last_query
            _jump_recompute_and_preview()
        _jump_finish(confirm=True, land_at_end=bool(shift))
        return True

    if (
        key == "Tab"
        or key in ("Down", "Up")
        or (control and key.upper() in ("N", "P"))
        or (alt and not control and key.upper() == "J")
    ):
        go_prev = (
            (key == "Tab" and shift)
            or key == "Up"
            or (control and key.upper() == "P")
            or (alt and shift and key.upper() == "J")
        )
        if not st["query"] and _jump_last_query:
            st["query"] = _jump_last_query
            _jump_recompute_and_preview()
            return True
        if st["matches"]:
            step = -1 if go_prev else 1
            st["index"] = (st["index"] + step) % len(st["matches"])
            _jump_update_preview()
        return True

    if control and key.upper() == "A":
        st["whole_file"] = not st["whole_file"]
        _jump_recompute_and_preview()
        return True

    if key == "Backspace" or (control and key.upper() == "H"):
        if st["query"]:
            st["query"] = st["query"][:-1]
            _jump_recompute_and_preview()
        return True

    if control and key.upper() == "U":
        st["query"] = ""
        _jump_recompute_and_preview()
        return True

    # Suppress all other keydown events so 10x keybindings don't fire while Jump Mode is active;
    # printable characters still arrive via _on_jump_char (WM_CHAR).
    return True


def _on_jump_char(ch):
    st = _jump_state
    if st is None:
        return False
    if ch and len(ch) == 1 and ord(ch) >= 32 and ord(ch) != 127:
        st["query"] += ch
        _jump_recompute_and_preview()
    return True


def _on_jump_focus_lost():
    if _jump_state is not None:
        _jump_finish(confirm=False)


N10X.Editor.AddOnInterceptKeyFunction(_on_jump_key)
N10X.Editor.AddOnInterceptCharKeyFunction(_on_jump_char)
N10X.Editor.AddOnFileLosingFocusFunction(_on_jump_focus_lost)

N10X._user_commands["JumpToChar"] = JumpToChar
N10X._user_commands["JumpToCharNext"] = JumpToCharNext
N10X._user_commands["JumpToCharPrev"] = JumpToCharPrev


# ========================================================================
# EMACS TEXT MANIPULATION SUITE (DATA, TABLES & LINE FILTERING)
# ========================================================================
import math as _cu_math


def _emacs_sync_vim_cursor(x, y):
    vim_mod = _get_vim_mod()
    if (
        vim_mod is not None
        and getattr(vim_mod, "g_Opts", None)
        and vim_mod.g_Opts.vim_enabled
        and hasattr(vim_mod, "set_cursor")
    ):
        vim_mod.set_cursor(x, y)
    else:
        N10X.Editor.SetCursorPos((x, y))


def _emacs_replace_line_range(y1, y2, new_clean_lines):
    """
    Replaces lines [y1..y2] (inclusive) with `new_clean_lines` inside an active
    undo group. Works around 10x's SetTextRange trailing-LF stripping so trailing
    empty lines are preserved, and cleanly deletes the range if `new_clean_lines` is empty.
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return
    lo = max(0, min(line_count - 1, y1))
    hi = max(lo, min(line_count - 1, y2))

    if new_clean_lines:
        payload = "\n".join(new_clean_lines)
        if len(new_clean_lines) >= 2 and new_clean_lines[-1] == "":
            payload += "\n"
        N10X.Editor.SetTextRange(lo, hi, payload)
        return

    max_line = line_count - 1
    if lo == 0 and hi >= max_line:
        last_len = len((N10X.Editor.GetLine(max_line) or "").rstrip("\r\n"))
        N10X.Editor.SetSelection((0, 0), (last_len, max_line), cursor_index=0)
        N10X.Editor.ExecuteCommand("Delete")
        N10X.Editor.SetLine(0, "")
        N10X.Editor.ClearSelection()
    elif hi < max_line:
        N10X.Editor.SetSelection((0, lo), (0, hi + 1), cursor_index=0)
        N10X.Editor.ExecuteCommand("Delete")
        N10X.Editor.ClearSelection()
    else:
        prev_len = len((N10X.Editor.GetLine(lo - 1) or "").rstrip("\r\n"))
        hi_len = len((N10X.Editor.GetLine(hi) or "").rstrip("\r\n"))
        N10X.Editor.SetSelection((prev_len, lo - 1), (hi_len, hi), cursor_index=0)
        N10X.Editor.ExecuteCommand("Delete")
        N10X.Editor.ClearSelection()


def _emacs_capture_line_scope(whole_file_if_no_sel=True):
    """
    Captures (y1, y2, in_selection) from Vim Visual, rectangular selection,
    10x selection, or falls back to whole file (or contiguous non-empty block).
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return 0, -1, False

    vim_mod = _get_vim_mod()
    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        s, e = vim_mod._visual_bounds()
        y1 = max(0, min(s[1], e[1]))
        y2 = min(line_count - 1, max(s[1], e[1]))
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        return y1, y2, True

    rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
    if rect_sel is not None:
        (_, sy), (_, ey) = rect_sel
        return max(0, min(sy, ey)), min(line_count - 1, max(sy, ey)), True

    cursor_cnt = max(1, N10X.Editor.GetCursorCount())
    sel_ys = []
    for idx in range(cursor_cnt):
        sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
        if sp != ep:
            if (sp[1], sp[0]) > (ep[1], ep[0]):
                sp, ep = ep, sp
            sy, ey = sp[1], ep[1]
            if ey > sy and ep[0] == 0:
                ey -= 1
            sel_ys.extend([max(0, sy), min(line_count - 1, ey)])
    if sel_ys:
        return min(sel_ys), max(sel_ys), True

    if whole_file_if_no_sel:
        return 0, line_count - 1, False

    _, cy = N10X.Editor.GetCursorPos()
    if not (N10X.Editor.GetLine(cy) or "").strip():
        return cy, cy, False
    sy = cy
    while sy > 0 and (N10X.Editor.GetLine(sy - 1) or "").strip():
        sy -= 1
    ey = cy
    while ey < line_count - 1 and (N10X.Editor.GetLine(ey + 1) or "").strip():
        ey += 1
    return sy, ey, False


# --- 1. SortByColumn (Emacs sort-columns / sort-numeric-fields) ---
def _capture_sort_column_state():
    """
    Detects either a horizontal column box (Vim <C-v>, SetCursorRectSelect, or
    multi-cursor box with width > 0) or a line range (selection / contiguous block).
    """
    line_count = N10X.Editor.GetLineCount()
    vim_mod = _get_vim_mod()

    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        s, e = vim_mod._visual_bounds()
        vmode = vim_mod.g_Mode
        dollar = getattr(vim_mod, "g_VisualDollar", False)
        y1, y2 = max(0, min(s[1], e[1])), min(line_count - 1, max(s[1], e[1]))
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        if vmode == vim_mod.Mode.VISUAL_BLOCK:
            x1 = min(s[0], e[0])
            x2 = None if dollar else (max(s[0], e[0]) + 1)
            return {"y1": y1, "y2": y2, "col_slice": (x1, x2)}
        return {"y1": y1, "y2": y2, "col_slice": None}

    rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
    if rect_sel is not None:
        (sx, sy), (ex, ey) = rect_sel
        y1, y2 = max(0, min(sy, ey)), min(line_count - 1, max(sy, ey))
        x1, x2 = min(sx, ex), max(sx, ex)
        col_slice = (x1, x2) if x2 > x1 else None
        return {"y1": y1, "y2": y2, "col_slice": col_slice}

    cursor_cnt = max(1, N10X.Editor.GetCursorCount())
    if cursor_cnt > 1:
        box_ranges = []
        all_cursor_ys = []
        for idx in range(cursor_cnt):
            cy_i = N10X.Editor.GetCursorPos(idx)[1]
            if 0 <= cy_i < line_count:
                all_cursor_ys.append(cy_i)
            sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
            if sp != ep and sp[1] == ep[1]:
                box_ranges.append((sp[1], min(sp[0], ep[0]), max(sp[0], ep[0])))
        if box_ranges and len(all_cursor_ys) >= 2:
            x1 = min(r[1] for r in box_ranges)
            x2 = max(r[2] for r in box_ranges)
            return {"y1": min(all_cursor_ys), "y2": max(all_cursor_ys), "col_slice": (x1, x2)}

    y1, y2, _ = _emacs_capture_line_scope(whole_file_if_no_sel=False)
    return {"y1": y1, "y2": y2, "col_slice": None}


def _parse_sort_spec(raw_spec, has_col_slice):
    """
    Parses sort spec like '', 'desc', 'r', '2', '2 desc', '-1 r', '3 asc'.
    Returns (field_index_1based_or_None, reverse_bool) or None on invalid input.
    """
    text = str(raw_spec or "").strip()
    if not text:
        return (None if has_col_slice else 1), False

    tokens = text.split()
    reverse = False
    field_idx = None

    for tok in tokens:
        low = tok.lower()
        if low in ("r", "rev", "reverse", "desc", "d", "-"):
            reverse = True
        elif low in ("asc", "a", "+"):
            reverse = False
        elif re.match(r"^[+-]?\d+$", tok):
            val = int(tok)
            if val == 0:
                return None
            field_idx = val
        else:
            return None

    if field_idx is None and not has_col_slice:
        field_idx = 1
    return field_idx, reverse


def _execute_sort_by_column(state, raw_spec):
    y1, y2 = state["y1"], state["y2"]
    col_slice = state["col_slice"]
    if y2 <= y1:
        N10X.Editor.SetStatusBarText("SortByColumn: Requires at least 2 lines.")
        return

    parsed = _parse_sort_spec(raw_spec, has_col_slice=(col_slice is not None))
    if parsed is None:
        N10X.Editor.SetStatusBarText(f"SortByColumn: Invalid sort spec '{raw_spec}'.")
        return
    field_idx, reverse = parsed

    rows = []
    for y in range(y1, y2 + 1):
        raw = N10X.Editor.GetLine(y) or ""
        line_clean = raw.rstrip("\r\n")
        eol = raw[len(line_clean):]
        if field_idx is not None:
            toks = RE_NON_WS.findall(line_clean)
            if field_idx > 0:
                key_str = toks[field_idx - 1] if (field_idx - 1) < len(toks) else ""
            else:
                key_str = toks[field_idx] if (-field_idx) <= len(toks) else ""
        else:
            x1, x2 = col_slice
            key_str = line_clean[x1:] if x2 is None else line_clean[x1:x2]
            key_str = key_str.strip()
        rows.append((line_clean, eol, key_str))

    # Auto-detect numeric column if all non-empty keys parse as numbers
    non_empty_keys = [r[2] for r in rows if r[2] != ""]
    is_numeric = bool(non_empty_keys)
    parsed_nums = []
    if is_numeric:
        for _, _, ks in rows:
            if ks == "":
                parsed_nums.append(None)
                continue
            m_num = re.match(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$", ks)
            if m_num:
                try:
                    parsed_nums.append(Decimal(m_num.group(0)))
                except InvalidOperation:
                    is_numeric = False
                    break
            else:
                is_numeric = False
                break

    indexed = list(enumerate(rows))
    if is_numeric:
        non_empty_items = [it for it in indexed if parsed_nums[it[0]] is not None]
        empty_items = [it for it in indexed if parsed_nums[it[0]] is None]
        non_empty_items.sort(key=lambda it: (parsed_nums[it[0]], it[1][2].lower()), reverse=reverse)
        ordered = non_empty_items + empty_items
    else:
        non_empty_items = [it for it in indexed if it[1][2] != ""]
        empty_items = [it for it in indexed if it[1][2] == ""]
        non_empty_items.sort(key=lambda it: it[1][2].lower(), reverse=reverse)
        ordered = non_empty_items + empty_items

    orig_eols = [r[1] for r in rows]
    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for offset, (_, (sorted_clean, _, _)) in enumerate(ordered):
            y = y1 + offset
            N10X.Editor.SetLine(y, sorted_clean + orig_eols[offset])
        N10X.Editor.ClearMultiCursors()
        N10X.Editor.ClearSelection()
        _emacs_sync_vim_cursor(0, y1)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    mode_str = "numeric" if is_numeric else "text"
    dir_str = "desc" if reverse else "asc"
    col_str = f"col {field_idx}" if field_idx is not None else "selected block"
    N10X.Editor.SetStatusBarText(f"Sorted {len(rows)} lines by {col_str} ({mode_str}, {dir_str}).")


def SortByColumn(spec=None):
    """
    Emacs sort-columns / sort-numeric-fields:
    Sorts entire rows by either:
      - The active column block (Vim <C-v>, Alt+Drag box, or SetCursorRectSelect), OR
      - A 1-based column/field index (negative indices count from right, e.g. -1 = last col).
    Auto-detects numeric vs text sorting. Append 'desc' or 'r' for descending order.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    state = _capture_sort_column_state()
    if state["y2"] <= state["y1"]:
        N10X.Editor.SetStatusBarText("SortByColumn: Requires at least 2 lines.")
        return

    if spec is not None:
        _execute_sort_by_column(state, spec)
        return

    if state["col_slice"] is not None:
        _execute_sort_by_column(state, "")
        return

    _open_status_prompt(
        label="Sort by col",
        hint="1-based col # (e.g. 2, -1, 3 desc) | Enter = col 1 | Esc = cancel",
        on_submit=lambda typed: _execute_sort_by_column(state, typed),
        allow_empty=True,
        cancel_label="SortByColumn",
    )


# --- 2. RectangleNumberLines (Emacs C-x r N) ---
def _capture_rect_number_targets():
    """
    Captures per-line insertion positions [(y, col), ...] sorted top-to-bottom.
    Matches Emacs C-x r N semantics: always inserts at the left edge of the rectangle/cursor
    without overwriting characters on the line.
    """
    line_count = N10X.Editor.GetLineCount()
    vim_mod = _get_vim_mod()

    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        s, e = vim_mod._visual_bounds()
        vmode = vim_mod.g_Mode
        y1, y2 = max(0, min(s[1], e[1])), min(line_count - 1, max(s[1], e[1]))
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        col = min(s[0], e[0]) if vmode == vim_mod.Mode.VISUAL_BLOCK else 0
        return [(y, col) for y in range(y1, y2 + 1)]

    rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
    if rect_sel is not None:
        (sx, sy), (ex, ey) = rect_sel
        y1, y2 = max(0, min(sy, ey)), min(line_count - 1, max(sy, ey))
        col = min(sx, ex)
        return [(y, col) for y in range(y1, y2 + 1)]

    cursor_cnt = max(1, N10X.Editor.GetCursorCount())
    if cursor_cnt > 1:
        targets = []
        for idx in range(cursor_cnt):
            sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
            if sp != ep and sp[1] == ep[1]:
                targets.append((sp[1], min(sp[0], ep[0])))
            else:
                cx, cy = N10X.Editor.GetCursorPos(idx)
                targets.append((cy, cx))
        targets.sort(key=lambda t: (t[0], t[1]))
        return targets

    sp, ep = N10X.Editor.GetCursorSelection(cursor_index=0)
    if sp != ep:
        if (sp[1], sp[0]) > (ep[1], ep[0]):
            sp, ep = ep, sp
        sy, ey = sp[1], ep[1]
        if ey > sy and ep[0] == 0:
            ey -= 1
        return [(y, 0) for y in range(max(0, sy), min(line_count - 1, ey) + 1)]

    y1, y2, _ = _emacs_capture_line_scope(whole_file_if_no_sel=False)
    cx, _ = N10X.Editor.GetCursorPos()
    return [(y, cx) for y in range(y1, y2 + 1)]


def _parse_rect_number_spec(raw_spec):
    """
    Parses RectangleNumberLines spec:
      - ''               -> (start=1, step=1, fmt=None)
      - '10'             -> (10, 1, None)
      - '10 5'           -> (10, 5, None)
      - 'EL_%03d '       -> (1, 1, 'EL_%03d ')
      - '10 2 NODE_%02d' -> (10, 2, 'NODE_%02d')
      - '0 0.5 %.2f '    -> (Decimal('0'), Decimal('0.5'), '%.2f ')
    Returns (start_num, step_num, fmt_or_None) or None on invalid input.
    """
    text = str(raw_spec or "")
    stripped = text.strip()
    if not stripped:
        return 1, 1, None

    num_pat = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
    pct_idx = text.find("%")
    if pct_idx >= 0:
        m = re.match(rf"^\s*({num_pat})?(?:\s+({num_pat}))?(?:\s+(.*))?$", text)
        if m and m.group(1) is not None and m.group(3) and "%" in m.group(3):
            s_raw, st_raw, fmt = m.group(1), m.group(2), m.group(3)
            is_flt = "." in s_raw or (st_raw is not None and "." in st_raw)
            start = Decimal(s_raw) if is_flt else int(s_raw)
            step = (Decimal(st_raw) if is_flt else int(st_raw)) if st_raw is not None else (Decimal(1) if is_flt else 1)
        else:
            start, step, fmt = 1, 1, text.lstrip()
        try:
            _ = fmt % (float(start) if isinstance(start, Decimal) else start)
        except Exception:
            return None
        return start, step, fmt

    parts = re.split(r"[\s,]+", stripped)
    if len(parts) > 2:
        return None
    try:
        if any("." in p for p in parts):
            start = Decimal(parts[0])
            step = Decimal(parts[1]) if len(parts) == 2 else Decimal(1)
        else:
            start = int(parts[0])
            step = int(parts[1]) if len(parts) == 2 else 1
    except (ValueError, InvalidOperation):
        return None
    return start, step, None


def _execute_rect_number(targets, raw_spec):
    parsed = _parse_rect_number_spec(raw_spec)
    if parsed is None:
        N10X.Editor.SetStatusBarText(f"RectangleNumberLines: Invalid format '{raw_spec}'.")
        return
    start, step, fmt = parsed
    n = len(targets)
    if n == 0:
        return

    values = [start + i * step for i in range(n)]
    if fmt is not None:
        use_int_fmt = bool(re.search(r"%[^%]*[diouxX]", fmt))
        try:
            labels = [
                fmt % (int(v) if use_int_fmt else (float(v) if isinstance(v, Decimal) else v))
                for v in values
            ]
        except (TypeError, ValueError):
            N10X.Editor.SetStatusBarText(f"RectangleNumberLines: Invalid printf format '{fmt}'.")
            return
    else:
        if isinstance(start, Decimal):
            dec_places = max(0, -start.as_tuple().exponent, -step.as_tuple().exponent)
            str_vals = [f"{Decimal(0) if v == 0 else v:.{dec_places}f}" for v in values]
        else:
            str_vals = [str(v) for v in values]
        width = max(len(sv) for sv in str_vals)
        labels = [sv.rjust(width) + " " for sv in str_vals]

    by_line = {}
    for (y, col), lbl in zip(targets, labels):
        by_line.setdefault(y, []).append((col, lbl))

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for y in sorted(by_line.keys()):
            raw = N10X.Editor.GetLine(y)
            if raw is None:
                continue
            line_clean = raw.rstrip("\r\n")
            eol = raw[len(line_clean):]
            updated = line_clean
            for col, lbl in sorted(by_line[y], key=lambda it: it[0], reverse=True):
                if col > len(updated):
                    updated = updated + (" " * (col - len(updated)))
                updated = updated[:col] + lbl + updated[col:]
            N10X.Editor.SetLine(y, updated + eol)
        N10X.Editor.ClearMultiCursors()
        N10X.Editor.ClearSelection()
        _emacs_sync_vim_cursor(targets[0][1], targets[0][0])
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    st_disp = _format_decimal_clean(start) if isinstance(start, Decimal) else start
    sp_disp = _format_decimal_clean(step) if isinstance(step, Decimal) else step
    N10X.Editor.SetStatusBarText(f"Numbered {n} line(s) starting at {st_disp} (step {sp_disp}).")


def RectangleNumberLines(spec=None):
    """
    Emacs C-x r N (rectangle-number-lines):
    Inserts (or replaces inside a box) a sequential numbered column across a
    rectangular / multi-cursor / Visual-Block / line selection.
    Prompt syntax: Enter = 1..N | '10 5' = start 10, step 5 | '1 1 EL_%03d ' = printf format.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    targets = _capture_rect_number_targets()
    if not targets:
        return

    if spec is not None:
        _execute_rect_number(targets, spec)
        return

    _open_status_prompt(
        label="Number lines",
        hint="Enter = 1..N | start [step] [fmt] e.g. '10 5' or 'EL_%03d ' | Esc",
        on_submit=lambda typed: _execute_rect_number(targets, typed),
        allow_empty=True,
        cancel_label="RectangleNumberLines",
    )


# --- 3. InlineCalc (Emacs Calc C-x * e) ---
def _eval_inline_calc_expr(raw_expr):
    """
    Safely evaluates an inline mathematical expression using high-precision Decimal
    plus standard trig/log/2-arg functions (sin, cos, tan, asin, acos, atan, atan2,
    hypot, pow, rad, deg, sqrt, log, log10, exp, abs, round, min, max, pi, e) and
    `^` or `**` exponentiation. Returns formatted result string or None if invalid.
    """
    text = str(raw_expr or "").strip()
    if not text:
        return None
    if "^" in text and "**" not in text:
        text = text.replace("^", "**")
    try:
        tree = _num_ast.parse(text, mode="eval")
    except SyntaxError:
        return None

    uses_approx = ("/" in text and "//" not in text) or bool(
        re.search(
            r"\b(?:sin|cos|tan|asin|acos|atan|atan2|hypot|pow|rad|deg|sqrt|log|log10|exp|pi|e)\b",
            text,
            re.IGNORECASE,
        )
    )

    def _eval(node):
        if isinstance(node, _num_ast.Expression):
            return _eval(node.body)
        if isinstance(node, _num_ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            seg = _num_ast.get_source_segment(text, node)
            return Decimal(seg if seg else str(node.value))
        if isinstance(node, _num_ast.Name):
            low = node.id.lower()
            if low == "pi":
                return _MATH_PI_DEC
            if low == "e":
                return _MATH_E_DEC
            raise ValueError(f"Unknown constant: {node.id}")
        if isinstance(node, _num_ast.UnaryOp):
            v = _eval(node.operand)
            if isinstance(node.op, _num_ast.UAdd):
                return v
            if isinstance(node.op, _num_ast.USub):
                return -v
            raise ValueError("Unsupported unary op")
        if isinstance(node, _num_ast.BinOp):
            lhs, rhs = _eval(node.left), _eval(node.right)
            if isinstance(node.op, _num_ast.Add):
                return lhs + rhs
            if isinstance(node.op, _num_ast.Sub):
                return lhs - rhs
            if isinstance(node.op, _num_ast.Mult):
                return lhs * rhs
            if isinstance(node.op, _num_ast.Div):
                return lhs / rhs
            if isinstance(node.op, _num_ast.FloorDiv):
                return lhs // rhs
            if isinstance(node.op, _num_ast.Mod):
                return lhs % rhs
            if isinstance(node.op, _num_ast.Pow):
                if rhs == rhs.to_integral_value():
                    return lhs ** int(rhs)
                return Decimal(f"{float(lhs) ** float(rhs):.12g}")
            raise ValueError("Unsupported binary op")
        if isinstance(node, _num_ast.Call) and isinstance(node.func, _num_ast.Name):
            fn = node.func.id.lower()
            args = [_eval(a) for a in node.args]
            if fn == "abs" and len(args) == 1:
                return abs(args[0])
            if fn == "sqrt" and len(args) == 1:
                return args[0].sqrt()
            if fn == "min" and len(args) >= 2:
                return min(args)
            if fn == "max" and len(args) >= 2:
                return max(args)
            if fn == "round" and len(args) in (1, 2):
                nd = int(args[1]) if len(args) == 2 else 0
                return args[0].quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP)
            if fn == "pow" and len(args) == 2:
                if args[1] == args[1].to_integral_value():
                    return args[0] ** int(args[1])
                return Decimal(f"{float(args[0]) ** float(args[1]):.12g}")
            if fn == "atan2" and len(args) == 2:
                return Decimal(f"{_cu_math.atan2(float(args[0]), float(args[1])):.12g}")
            if fn == "hypot" and len(args) >= 2:
                return Decimal(f"{_cu_math.hypot(*(float(a) for a in args)):.12g}")
            f_map = {
                "sin": _cu_math.sin,
                "cos": _cu_math.cos,
                "tan": _cu_math.tan,
                "asin": _cu_math.asin,
                "acos": _cu_math.acos,
                "atan": _cu_math.atan,
                "rad": _cu_math.radians,
                "deg": _cu_math.degrees,
                "log": _cu_math.log,
                "log10": _cu_math.log10,
                "exp": _cu_math.exp,
            }
            if fn in f_map and len(args) == 1:
                return Decimal(f"{f_map[fn](float(args[0])):.12g}")
            raise ValueError(f"Unsupported function: {fn}")
        raise ValueError("Unsupported expression")

    try:
        with localcontext() as ctx:
            ctx.prec = 28
            res = _eval(tree)
        return _format_decimal_clean(res, allow_repeating_round=uses_approx)
    except Exception:
        return None


def _find_line_calc_span(ln):
    """
    Finds the expression span (c1, c2) on an unselected line `ln`, preserving
    trailing `# ...` / `// ...` comments and trailing `;` / `,` delimiters.
    """
    # Strip trailing '#' comment first ('#' is never part of a valid arithmetic expression,
    # even though ast.parse would otherwise accept and discard it!)
    hash_idx = ln.find("#")
    code_part = ln[:hash_idx] if hash_idx >= 0 else ln

    def _span_from_code(sub_code):
        trimmed_end = len(sub_code.rstrip(" \t;,"))
        core = sub_code[:trimmed_end]
        if not core.strip():
            return None
        eq_idx = core.rfind("=")
        if eq_idx >= 0 and core[eq_idx + 1 :].strip():
            rhs_slice = core[eq_idx + 1 :]
            rhs_start = eq_idx + 1 + (len(rhs_slice) - len(rhs_slice.lstrip(" \t")))
            return (rhs_start, trimmed_end)
        lead = len(core) - len(core.lstrip(" \t"))
        return (lead, trimmed_end)

    cand = _span_from_code(code_part)
    if cand is None:
        return None

    # Check if `code_part` has a trailing C/C++/JS `//` comment (distinguished from Python `//` floor div)
    if "//" in code_part:
        chunk_test = ln[cand[0] : cand[1]].strip()
        expr_test = chunk_test[:-1].strip() if chunk_test.endswith("=") else chunk_test
        if _eval_inline_calc_expr(expr_test) is None:
            slash_idx = code_part.rfind("//")
            alt = _span_from_code(code_part[:slash_idx])
            if alt is not None:
                return alt
    return cand


def InlineCalc():
    """
    Emacs Calc (C-x * e):
    Evaluates mathematical expression(s) under the active selection (single, multi-cursor,
    rectangular, or Vim Visual) or on the current line (RHS after '=' if present).
    - Replaces the expression with its exact result.
    - If the selection ends with '=' (e.g. '2 * pi * 5 ='), keeps the expression and appends the result!
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return

    spans_by_line = {}  # y -> list of (c1, c2)
    vim_mod = _get_vim_mod()

    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        s, e = vim_mod._visual_bounds()
        vmode = vim_mod.g_Mode
        dollar = getattr(vim_mod, "g_VisualDollar", False)
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        for y in range(max(0, s[1]), min(line_count - 1, e[1]) + 1):
            ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
            if vmode == vim_mod.Mode.VISUAL_BLOCK:
                c1 = min(s[0], len(ln))
                c2 = len(ln) if dollar else min(len(ln), e[0] + 1)
            elif vmode == vim_mod.Mode.VISUAL_LINE:
                c1, c2 = 0, len(ln)
            else:
                c1 = s[0] if y == s[1] else 0
                c2 = min(len(ln), e[0] + 1) if y == e[1] else len(ln)
            if c2 > c1:
                spans_by_line.setdefault(y, []).append((c1, c2))
    else:
        rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
        if rect_sel is not None:
            (sx, sy), (ex, ey) = rect_sel
            x1, x2 = min(sx, ex), max(sx, ex)
            for y in range(max(0, min(sy, ey)), min(line_count - 1, max(sy, ey)) + 1):
                ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                c1, c2 = min(x1, len(ln)), min(x2, len(ln))
                if c2 > c1:
                    spans_by_line.setdefault(y, []).append((c1, c2))
        else:
            cursor_cnt = max(1, N10X.Editor.GetCursorCount())
            for idx in range(cursor_cnt):
                sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
                if sp != ep:
                    if (sp[1], sp[0]) > (ep[1], ep[0]):
                        sp, ep = ep, sp
                    sy, ey = sp[1], ep[1]
                    if ey > sy and ep[0] == 0:
                        ey -= 1
                    for y in range(max(0, sy), min(line_count - 1, ey) + 1):
                        ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                        c1 = sp[0] if y == sy else 0
                        c2 = ep[0] if (y == ey and not (ep[1] > sy and ep[0] == 0)) else len(ln)
                        if c2 > c1:
                            spans_by_line.setdefault(y, []).append((c1, c2))

            if not spans_by_line:
                # Fallback: evaluate current line(s) (RHS after '=' if present, else whole trimmed line)
                for y in _get_unique_cursor_lines():
                    ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                    span = _find_line_calc_span(ln)
                    if span is not None and span[1] > span[0]:
                        spans_by_line.setdefault(y, []).append(span)

    edits_by_line = {}
    last_result = ""
    evaluated_count = 0

    for y, spans in spans_by_line.items():
        ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
        for c1, c2 in spans:
            chunk = ln[c1:c2]
            trimmed = chunk.strip()
            append_eq = trimmed.endswith("=")
            expr_str = trimmed[:-1].strip() if append_eq else trimmed
            res = _eval_inline_calc_expr(expr_str)
            if res is None:
                continue
            if append_eq:
                trail_ws = chunk[len(chunk.rstrip(" \t")) :]
                core_chunk = chunk[: len(chunk) - len(trail_ws)]
                sep = "" if core_chunk.endswith(" ") else " "
                replacement = core_chunk + sep + res + trail_ws
            else:
                lead_ws = chunk[: len(chunk) - len(chunk.lstrip(" \t"))]
                trail_ws = chunk[len(chunk.rstrip(" \t")) :]
                replacement = lead_ws + res + trail_ws
            edits_by_line.setdefault(y, []).append((c1, c2, replacement))
            last_result = res
            evaluated_count += 1

    if not edits_by_line:
        N10X.Editor.SetStatusBarText("InlineCalc: No valid math expression found.")
        return

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for y in sorted(edits_by_line.keys()):
            raw = N10X.Editor.GetLine(y)
            line_clean = raw.rstrip("\r\n")
            eol = raw[len(line_clean):]
            updated = line_clean
            for c1, c2, repl in sorted(edits_by_line[y], key=lambda it: it[0], reverse=True):
                updated = updated[:c1] + repl + updated[c2:]
            N10X.Editor.SetLine(y, updated + eol)
        N10X.Editor.ClearSelection()
        if N10X.Editor.GetCursorCount() == 1:
            cx, cy = N10X.Editor.GetCursorPos()
            ln_len = len((N10X.Editor.GetLine(cy) or "").rstrip("\r\n"))
            _emacs_sync_vim_cursor(min(cx, max(0, ln_len)), cy)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    if evaluated_count == 1:
        N10X.Editor.SetStatusBarText(f"InlineCalc: = {last_result}")
    else:
        N10X.Editor.SetStatusBarText(f"InlineCalc: evaluated {evaluated_count} expressions.")


# --- 4. KeepLines & FlushLines (Emacs M-x keep-lines / flush-lines) ---
def _compile_smartcase_regex(pattern):
    flags = 0 if any(c.isupper() for c in pattern) else re.IGNORECASE
    try:
        return re.compile(pattern, flags)
    except re.error:
        return None


def _execute_line_filter(scope, pattern, keep=True):
    y1, y2, in_sel = scope
    rx = _compile_smartcase_regex(pattern)
    if rx is None:
        N10X.Editor.SetStatusBarText(f"{'KeepLines' if keep else 'FlushLines'}: Invalid regex '{pattern}'.")
        return

    kept = []
    removed = 0
    for y in range(y1, y2 + 1):
        line_clean = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
        matched = bool(rx.search(line_clean))
        if (matched and keep) or (not matched and not keep):
            kept.append(line_clean)
        else:
            removed += 1

    if removed == 0:
        N10X.Editor.SetStatusBarText(
            f"{'KeepLines' if keep else 'FlushLines'}: 0 lines removed."
        )
        return

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        _emacs_replace_line_range(y1, y2, kept)
        new_max = max(0, N10X.Editor.GetLineCount() - 1)
        N10X.Editor.ClearSelection()
        _emacs_sync_vim_cursor(0, min(y1, new_max))
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    scope_str = " (selection)" if in_sel else ""
    verb = "Kept" if keep else "Flushed"
    cnt = len(kept) if keep else removed
    N10X.Editor.SetStatusBarText(
        f"{'KeepLines' if keep else 'FlushLines'}: {verb} {cnt} line(s), removed {removed}{scope_str}."
    )


def _start_line_filter(pattern, keep=True):
    if N10X.Editor.GetLineCount() <= 0:
        return
    scope = _emacs_capture_line_scope(whole_file_if_no_sel=True)
    y1, y2, in_sel = scope
    if y2 < y1:
        return

    if pattern is not None and str(pattern) != "":
        _execute_line_filter(scope, str(pattern), keep=keep)
        return

    snapshot = [(N10X.Editor.GetLine(y) or "").rstrip("\r\n") for y in range(y1, y2 + 1)]
    total = len(snapshot)
    scope_lbl = "selection" if in_sel else "file"

    def _live_hint(txt):
        if not txt:
            return f"regex over {total} lines in {scope_lbl} | Enter: apply | Esc: cancel"
        rx = _compile_smartcase_regex(txt)
        if rx is None:
            return "invalid regex..."
        hits = sum(1 for ln in snapshot if rx.search(ln))
        return f"{hits}/{total} lines match | Enter: {'keep only these' if keep else 'delete these'} | Esc"

    _open_status_prompt(
        label="Keep lines" if keep else "Flush lines",
        hint="Enter regex, Esc to cancel",
        on_submit=lambda pat: _execute_line_filter(scope, pat, keep=keep),
        allow_empty=False,
        cancel_label="KeepLines" if keep else "FlushLines",
        hint_fn=_live_hint,
    )


def KeepLines(pattern=None):
    """Emacs M-x keep-lines: keeps only lines matching smartcase regex (in selection or whole file)."""
    _start_line_filter(pattern, keep=True)


def FlushLines(pattern=None):
    """Emacs M-x flush-lines: deletes all lines matching smartcase regex (in selection or whole file)."""
    _start_line_filter(pattern, keep=False)


# --- 5. DeleteDuplicateLines (Emacs M-x delete-duplicate-lines) ---
def DeleteDuplicateLines():
    """
    Emacs M-x delete-duplicate-lines:
    Removes duplicate non-empty lines in the active selection (or whole file) while
    strictly preserving original line order and paragraph blank-line separators.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    y1, y2, in_sel = _emacs_capture_line_scope(whole_file_if_no_sel=True)
    if y2 < y1:
        return

    seen = set()
    kept = []
    removed = 0
    for y in range(y1, y2 + 1):
        line_clean = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
        if line_clean.strip() == "":
            kept.append(line_clean)
            continue
        if line_clean in seen:
            removed += 1
        else:
            seen.add(line_clean)
            kept.append(line_clean)

    if removed == 0:
        N10X.Editor.SetStatusBarText("DeleteDuplicateLines: No duplicate lines found.")
        return

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        _emacs_replace_line_range(y1, y2, kept)
        new_max = max(0, N10X.Editor.GetLineCount() - 1)
        N10X.Editor.ClearSelection()
        _emacs_sync_vim_cursor(0, min(y1, new_max))
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    scope_str = " (selection)" if in_sel else ""
    N10X.Editor.SetStatusBarText(f"Deleted {removed} duplicate line(s){scope_str}.")


# ========================================================================
# EMACS EVERYDAY EDITING MAGIC (EXPAND REGION, SWAP, BLANK LINES, CASE, OCCUR)
# ========================================================================

# --- 6. ExpandRegion & ContractRegion (Emacs expand-region) ---
_expand_region_state = {"file": "", "stack": []}


def _pos_le(a, b):
    return (a[1], a[0]) <= (b[1], b[0])


def _pos_ge(a, b):
    return (a[1], a[0]) >= (b[1], b[0])


def _expand_get_current_span():
    """Returns (start_pos, end_pos_excl, cursor_pos, is_vim_mode)."""
    vim_mod = _get_vim_mod()
    vim_active = bool(
        vim_mod is not None
        and getattr(vim_mod, "g_Opts", None)
        and vim_mod.g_Opts.vim_enabled
        and getattr(vim_mod, "g_Mode", None) not in (
            getattr(getattr(vim_mod, "Mode", None), "SUSPENDED", -1),
            getattr(getattr(vim_mod, "Mode", None), "INSERT", -1),
        )
    )
    if vim_active and vim_mod.in_visual_mode():
        s, e = vim_mod._visual_bounds()
        vmode = vim_mod.g_Mode
        if vmode == vim_mod.Mode.VISUAL_LINE:
            ln_end = len((N10X.Editor.GetLine(e[1]) or "").rstrip("\r\n"))
            return (0, s[1]), (ln_end, e[1]), N10X.Editor.GetCursorPos(), True
        ln_end = len((N10X.Editor.GetLine(e[1]) or "").rstrip("\r\n"))
        return s, (min(ln_end, e[0] + 1), e[1]), N10X.Editor.GetCursorPos(), True

    sp, ep = N10X.Editor.GetCursorSelection(cursor_index=0)
    if sp != ep:
        if (sp[1], sp[0]) > (ep[1], ep[0]):
            sp, ep = ep, sp
        return sp, ep, N10X.Editor.GetCursorPos(), vim_active

    cur = N10X.Editor.GetCursorPos()
    return cur, cur, cur, vim_active


def _expand_apply_span(span_s, span_e, use_vim_visual, label=""):
    vim_mod = _get_vim_mod()
    if use_vim_visual and vim_mod is not None:
        if span_s == span_e:
            if vim_mod.in_visual_mode():
                vim_mod.enter_normal_mode(pop_insert_undo=False)
            N10X.Editor.ClearSelection()
            vim_mod.set_cursor(span_s[0], span_s[1])
            vim_mod.update_cursor_and_status()
            return span_s, span_e
        ex, ey = span_e
        if ex > 0:
            end_incl = (ex - 1, ey)
        elif ey > span_s[1]:
            ty = ey - 1
            while ty > span_s[1] and len((N10X.Editor.GetLine(ty) or "").rstrip("\r\n")) == 0:
                ty -= 1
            prev_len = len((N10X.Editor.GetLine(ty) or "").rstrip("\r\n"))
            end_incl = (max(0, prev_len - 1), ty)
        else:
            end_incl = span_s

        end_ln_len = len((N10X.Editor.GetLine(end_incl[1]) or "").rstrip("\r\n"))
        is_full_lines = (
            span_s[0] == 0
            and end_ln_len > 0
            and (end_incl[0] + 1) >= end_ln_len
            and (
                end_incl[1] > span_s[1]
                or label
                in (
                    "Expand: line",
                    "Expand: card / record",
                    "Expand: continuation rows",
                    "Expand: comment block",
                    "Expand: section",
                    "Expand: block",
                    "Expand: file",
                )
            )
        )

        N10X.Editor.ClearSelection()
        vim_mod.g_Mode = vim_mod.Mode.VISUAL_LINE if is_full_lines else vim_mod.Mode.VISUAL
        vim_mod.g_VisualAnchor = span_s
        vim_mod.g_VisualDollar = False
        vim_mod.g_Pending.reset()
        vim_mod.set_cursor(end_incl[0], end_incl[1])
        vim_mod.update_visual_selection()
        vim_mod.update_cursor_and_status()
        if label:
            mode_tag = "VISUAL LINE" if is_full_lines else "VISUAL"
            N10X.Editor.SetStatusBarText(f"-- {mode_tag} --  [{label}]")
        if is_full_lines:
            return (0, span_s[1]), (end_ln_len, end_incl[1])
        return span_s, (min(end_ln_len, end_incl[0] + 1), end_incl[1])
    else:
        if span_s == span_e:
            N10X.Editor.ClearSelection()
            N10X.Editor.SetCursorPos(span_s)
        else:
            N10X.Editor.SetSelection(span_s, span_e, cursor_index=0)
        if label:
            N10X.Editor.SetStatusBarText(label)
        return span_s, span_e


def _is_2if_comment_or_blank(line_clean):
    s = line_clean.lstrip(" \t")
    return s == "" or s.startswith("#")


def _expand_collect_candidates(anchor_pos, cur_s, cur_e):
    """Collects all enclosing semantic spans as (start_pos, end_pos, label) around anchor_pos / (cur_s, cur_e)."""
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return []

    cx, cy = anchor_pos
    cy = max(0, min(line_count - 1, cy))
    ln = (N10X.Editor.GetLine(cy) or "").rstrip("\r\n")
    ln_len = len(ln)
    cands = []

    def _add(s, e, label):
        if (e[1], e[0]) > (s[1], s[0]):
            cands.append((s, e, label))

    # 1. Number under cursor (select full float/negative cleanly without splitting around '.';
    #    do NOT steal cursor when standing on an adjacent delimiter like '(' or '"')
    num_hit = _find_number_at_cursor(ln, min(cx, ln_len))
    if num_hit and (cx >= ln_len or num_hit[0] <= cx < num_hit[1]):
        _add((num_hit[0], cy), (num_hit[1], cy), "Expand: number")
    else:
        num_hit = None

    # 2. Sub-word, identifier, and dotted/dashed token on current line
    for rx, lbl in (
        (r"[A-Za-z0-9]+", "Expand: word"),
        (r"[A-Za-z0-9_]+", "Expand: identifier"),
        (r"[A-Za-z0-9_.\-]+", "Expand: token"),
    ):
        for m in re.finditer(rx, ln):
            if m.start() <= cx < m.end() or (cx >= ln_len and m.end() == ln_len):
                if num_hit and m.start() >= num_hit[0] and m.end() <= num_hit[1] and (m.start(), m.end()) != (num_hit[0], num_hit[1]):
                    break
                _add((m.start(), cy), (m.end(), cy), lbl)
                break

    # 3. Enclosing quotes on current line (inner & outer)
    for qch in ('"', "'", "`"):
        positions = [i for i, ch in enumerate(ln) if ch == qch and (i == 0 or ln[i - 1] != "\\")]
        for i in range(0, len(positions) - 1, 2):
            q1, q2 = positions[i], positions[i + 1]
            if q1 <= cx <= q2:
                if q2 > q1 + 1:
                    _add((q1 + 1, cy), (q2, cy), f"Expand: inside {qch}...{qch}")
                _add((q1, cy), (q2 + 1, cy), f"Expand: {qch}...{qch}")
                break

    # 4. All enclosing balanced bracket/paren/brace levels (inner & outer)
    open_to_close = {"(": ")", "[": "]", "{": "}"}
    close_to_open = {v: k for k, v in open_to_close.items()}
    search_top = max(0, cy - 200)
    search_bot = min(line_count - 1, cy + 200)

    unmatched_opens = []
    close_counts = {")": 0, "]": 0, "}": 0}
    sx, sy = cur_s
    for y in range(sy, search_top - 1, -1):
        line_y = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
        x_end = min(len(line_y) - 1, sx - 1) if y == sy else len(line_y) - 1
        if y == sy and sx < len(line_y) and line_y[sx] in open_to_close and cur_s == cur_e:
            unmatched_opens.append((sx, y, line_y[sx]))
        for x in range(x_end, -1, -1):
            ch = line_y[x]
            if ch in close_to_open:
                close_counts[ch] += 1
            elif ch in open_to_close:
                cc = open_to_close[ch]
                if close_counts[cc] > 0:
                    close_counts[cc] -= 1
                else:
                    unmatched_opens.append((x, y, ch))

    for ox, oy, och in unmatched_opens:
        cch = open_to_close[och]
        depth = 1
        found_close = None
        for y in range(oy, search_bot + 1):
            line_y = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
            x_start = ox + 1 if y == oy else 0
            for x in range(x_start, len(line_y)):
                ch = line_y[x]
                if ch == och:
                    depth += 1
                elif ch == cch:
                    depth -= 1
                    if depth == 0:
                        found_close = (x, y)
                        break
            if found_close is not None:
                break
        if found_close is not None:
            fx, fy = found_close
            _add((ox + 1, oy), (fx, fy), f"Expand: inside {och}...{cch}")
            _add((ox, oy), (fx + 1, fy), f"Expand: {och}...{cch}")

    # 5. Trimmed current line & full current line
    if ln.strip():
        lead = len(ln) - len(ln.lstrip(" \t"))
        trail = len(ln.rstrip(" \t"))
        _add((lead, cy), (trail, cy), "Expand: line content")
    if ln_len > 0:
        _add((0, cy), (ln_len, cy), "Expand: line")

    # 6. .2if / Indented-Record Card (unindented keyword header + indented continuation rows)
    if not _is_2if_comment_or_blank(ln):
        hdr_y = cy
        while hdr_y > 0:
            cur_hdr_ln = (N10X.Editor.GetLine(hdr_y) or "").rstrip("\r\n")
            if cur_hdr_ln and cur_hdr_ln[0] in (" ", "\t"):
                above_ln = (N10X.Editor.GetLine(hdr_y - 1) or "").rstrip("\r\n")
                if _is_2if_comment_or_blank(above_ln):
                    break
                hdr_y -= 1
            else:
                break

        hdr_ln = (N10X.Editor.GetLine(hdr_y) or "").rstrip("\r\n")
        if hdr_ln and hdr_ln[0] not in (" ", "\t", "#"):
            card_end_y = hdr_y
            while card_end_y + 1 < line_count:
                nxt_ln = (N10X.Editor.GetLine(card_end_y + 1) or "").rstrip("\r\n")
                if not _is_2if_comment_or_blank(nxt_ln) and nxt_ln[0] in (" ", "\t"):
                    card_end_y += 1
                else:
                    break
            if card_end_y > hdr_y:
                end_card_len = len((N10X.Editor.GetLine(card_end_y) or "").rstrip("\r\n"))
                if cy > hdr_y and card_end_y > hdr_y + 1:
                    _add((0, hdr_y + 1), (end_card_len, card_end_y), "Expand: continuation rows")
                _add((0, hdr_y), (end_card_len, card_end_y), "Expand: card / record")

        # 7. Section bounded by blank lines OR '#' comment/separator lines
        s1 = cy
        while s1 > 0 and not _is_2if_comment_or_blank((N10X.Editor.GetLine(s1 - 1) or "").rstrip("\r\n")):
            s1 -= 1
        s2 = cy
        while s2 < line_count - 1 and not _is_2if_comment_or_blank((N10X.Editor.GetLine(s2 + 1) or "").rstrip("\r\n")):
            s2 += 1
        s2_len = len((N10X.Editor.GetLine(s2) or "").rstrip("\r\n"))
        _add((0, s1), (s2_len, s2), "Expand: section")
    elif ln.lstrip(" \t").startswith("#"):
        # Contiguous '#' comment block (e.g. commented-out .2if card or header banner)
        c1 = cy
        while c1 > 0 and (N10X.Editor.GetLine(c1 - 1) or "").rstrip("\r\n").lstrip(" \t").startswith("#"):
            c1 -= 1
        c2 = cy
        while c2 < line_count - 1 and (N10X.Editor.GetLine(c2 + 1) or "").rstrip("\r\n").lstrip(" \t").startswith("#"):
            c2 += 1
        if c2 > c1:
            c2_len = len((N10X.Editor.GetLine(c2) or "").rstrip("\r\n"))
            _add((0, c1), (c2_len, c2), "Expand: comment block")

    # 8. Contiguous non-empty block / paragraph (bounded only by empty lines)
    if ln.strip():
        p1 = cy
        while p1 > 0 and (N10X.Editor.GetLine(p1 - 1) or "").strip():
            p1 -= 1
        p2 = cy
        while p2 < line_count - 1 and (N10X.Editor.GetLine(p2 + 1) or "").strip():
            p2 += 1
        p2_len = len((N10X.Editor.GetLine(p2) or "").rstrip("\r\n"))
        _add((0, p1), (p2_len, p2), "Expand: block")

    # 9. Entire file
    last_y = line_count - 1
    while last_y > 0 and len((N10X.Editor.GetLine(last_y) or "").rstrip("\r\n")) == 0:
        last_y -= 1
    last_len = len((N10X.Editor.GetLine(last_y) or "").rstrip("\r\n"))
    _add((0, 0), (last_len, last_y), "Expand: file")

    return cands


def _span_size_key(item):
    s, e = item[0], item[1]
    dy = e[1] - s[1]
    if dy == 0:
        return (0, e[0] - s[0])
    total = 0
    for y in range(s[1], e[1] + 1):
        ln_len = len((N10X.Editor.GetLine(y) or "").rstrip("\r\n"))
        c1 = s[0] if y == s[1] else 0
        c2 = e[0] if y == e[1] else ln_len
        total += max(0, c2 - c1) + 1
    return (dy, total)


def ExpandSelection():
    """
    Emacs expand-region (named ExpandSelection to avoid colliding with 10x's built-in
    C++ ExpandRegion code-folding command; ExpandRegion is also intercepted & aliased):
    Progressively expands the selection semantically:
    number/word -> identifier -> inside quotes/brackets -> including delimiters ->
    row content -> full row -> .2if card/record -> section -> block -> entire file.
    Use ContractSelection() / ContractRegion() to shrink back one step.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    cur_s, cur_e, cursor_pos, use_vim = _expand_get_current_span()
    cur_file = N10X.Editor.GetCurrentFilename() or ""

    stack = _expand_region_state["stack"]
    if _expand_region_state["file"] != cur_file or not stack or stack[-1] != (cur_s, cur_e):
        _expand_region_state["file"] = cur_file
        _expand_region_state["stack"] = [(cur_s, cur_e)]
        anchor = cursor_pos if cur_s == cur_e else cur_s
    else:
        anchor = stack[0][0]

    cands = _expand_collect_candidates(anchor, cur_s, cur_e)
    enclosing = []
    seen_spans = set()
    for cs, ce, lbl in cands:
        if (cs, ce) in seen_spans:
            continue
        if _pos_le(cs, cur_s) and _pos_ge(ce, cur_e) and (cs, ce) != (cur_s, cur_e):
            seen_spans.add((cs, ce))
            enclosing.append((cs, ce, lbl))

    if not enclosing:
        N10X.Editor.SetStatusBarText("ExpandSelection: Already at full file.")
        return

    enclosing.sort(key=_span_size_key)
    nxt_s, nxt_e, nxt_lbl = enclosing[0]
    actual_s, actual_e = _expand_apply_span(nxt_s, nxt_e, use_vim, label=nxt_lbl)
    _expand_region_state["stack"].append((actual_s, actual_e))


def ContractSelection():
    """Shrinks the selection back one step in ExpandSelection / ExpandRegion history."""
    if N10X.Editor.GetLineCount() <= 0:
        return

    cur_s, cur_e, _, use_vim = _expand_get_current_span()
    cur_file = N10X.Editor.GetCurrentFilename() or ""
    stack = _expand_region_state["stack"]

    if _expand_region_state["file"] != cur_file or len(stack) < 2 or stack[-1] != (cur_s, cur_e):
        N10X.Editor.SetStatusBarText("ContractSelection: Nothing to contract.")
        return

    stack.pop()
    prev = stack[-1]
    lbl = "" if prev[0] == prev[1] else "Contract selection"
    _expand_apply_span(prev[0], prev[1], use_vim, label=lbl)


def ExpandRegion():
    ExpandSelection()


def ContractRegion():
    ContractSelection()


# --- 7. SwapSelections & RotateSelections (Emacs transpose-regions) ---
def _token_span_at_col(ln, cx):
    """Finds a number, identifier/token, or non-whitespace chunk at column `cx` on `ln`."""
    ln_len = len(ln)
    hit = _find_number_at_cursor(ln, cx)
    if hit and (cx >= ln_len or hit[0] <= cx < hit[1]):
        return (hit[0], hit[1])
    for rx in (r"[A-Za-z0-9_.\-]+", r"\S+"):
        for m in re.finditer(rx, ln):
            if m.start() <= cx < m.end():
                return (m.start(), m.end())
        for m in re.finditer(rx, ln):
            if m.start() <= cx <= m.end():
                return (m.start(), m.end())
    if hit:
        return (hit[0], hit[1])
    return None


def _collect_multi_regions_for_swap():
    """
    Collects >= 2 non-overlapping regions across active multi-cursors, Vim Visual-Block
    (`<C-v>`), or native 10x rectangular selection.
    If a cursor has no selection, grabs the number, identifier, or non-space token under it.
    Returns list of (cursor_idx, start_pos, end_pos, text, is_single_line) sorted in reading order.
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return []

    vim_mod = _get_vim_mod()
    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        if vim_mod.g_Mode == vim_mod.Mode.VISUAL_BLOCK:
            s, e = vim_mod._visual_bounds()
            dollar = getattr(vim_mod, "g_VisualDollar", False)
            vim_mod.enter_normal_mode(pop_insert_undo=False)
            N10X.Editor.ClearSelection()
            block_regions = []
            for y in range(max(0, s[1]), min(line_count - 1, e[1]) + 1):
                ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                c1 = min(s[0], len(ln))
                c2 = len(ln) if dollar else min(len(ln), e[0] + 1)
                if c2 > c1:
                    block_regions.append((-1, (c1, y), (c2, y), ln[c1:c2], True))
            return block_regions if len(block_regions) >= 2 else []
        return []

    rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
    if rect_sel is not None and N10X.Editor.GetCursorCount() < 2:
        (sx, sy), (ex, ey) = rect_sel
        x1, x2 = min(sx, ex), max(sx, ex)
        rect_regions = []
        for y in range(max(0, min(sy, ey)), min(line_count - 1, max(sy, ey)) + 1):
            ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
            c1, c2 = min(x1, len(ln)), min(x2, len(ln))
            if c2 > c1:
                rect_regions.append((-1, (c1, y), (c2, y), ln[c1:c2], True))
        return rect_regions if len(rect_regions) >= 2 else []

    cursor_cnt = N10X.Editor.GetCursorCount()
    if cursor_cnt < 2:
        return []

    raw_regions = []
    for idx in range(cursor_cnt):
        sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
        if sp != ep:
            if (sp[1], sp[0]) > (ep[1], ep[0]):
                sp, ep = ep, sp
            raw_regions.append((idx, sp, ep))
        else:
            cx, cy = N10X.Editor.GetCursorPos(idx)
            if not (0 <= cy < line_count):
                continue
            ln = (N10X.Editor.GetLine(cy) or "").rstrip("\r\n")
            tspan = _token_span_at_col(ln, cx)
            if tspan is not None:
                raw_regions.append((idx, (tspan[0], cy), (tspan[1], cy)))

    if len(raw_regions) < 2:
        return []

    raw_regions.sort(key=lambda r: (r[1][1], r[1][0]))

    # Ensure strictly non-overlapping
    for i in range(len(raw_regions) - 1):
        if (raw_regions[i][2][1], raw_regions[i][2][0]) > (raw_regions[i + 1][1][1], raw_regions[i + 1][1][0]):
            return []

    # Extract text for each region
    results = []
    for idx, sp, ep in raw_regions:
        if sp[1] == ep[1]:
            ln = (N10X.Editor.GetLine(sp[1]) or "").rstrip("\r\n")
            txt = ln[sp[0] : ep[0]]
            results.append((idx, sp, ep, txt, True))
        else:
            parts = []
            for y in range(sp[1], ep[1] + 1):
                ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                c1 = sp[0] if y == sp[1] else 0
                c2 = ep[0] if y == ep[1] else len(ln)
                parts.append(ln[c1:c2])
            results.append((idx, sp, ep, "\n".join(parts), False))
    return results


def _apply_region_permutation(regions, new_texts, label):
    all_single = all(r[4] for r in regions) and all("\n" not in t for t in new_texts)

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        if all_single:
            by_line = {}
            for (cidx, sp, ep, _, _), ntxt in zip(regions, new_texts):
                by_line.setdefault(sp[1], []).append((cidx, sp[0], ep[0], ntxt))

            updated_sels = []
            for y in sorted(by_line.keys()):
                raw = N10X.Editor.GetLine(y)
                line_clean = raw.rstrip("\r\n")
                eol = raw[len(line_clean):]
                items = sorted(by_line[y], key=lambda it: it[1])
                # Compute new selection bounds left-to-right
                shift = 0
                for cidx, s_col, e_col, ntxt in items:
                    ns = s_col + shift
                    ne = ns + len(ntxt)
                    updated_sels.append((cidx, (ns, y), (ne, y)))
                    shift += len(ntxt) - (e_col - s_col)
                # Apply edits right-to-left
                updated = line_clean
                for _, s_col, e_col, ntxt in reversed(items):
                    updated = updated[:s_col] + ntxt + updated[e_col:]
                N10X.Editor.SetLine(y, updated + eol)

            if all(r[0] < 0 for r in regions):
                N10X.Editor.ClearSelection()
                _emacs_sync_vim_cursor(regions[0][1][0], regions[0][1][1])
            else:
                cur_cnt = N10X.Editor.GetCursorCount()
                for cidx, ns, ne in updated_sels:
                    if 0 <= cidx < cur_cnt:
                        N10X.Editor.SetSelection(ns, ne, cursor_index=cidx)
        else:
            # Multi-line regions: compute flat offsets in '\n'-joined buffer text
            line_count = N10X.Editor.GetLineCount()
            lines = [(N10X.Editor.GetLine(y) or "").rstrip("\r\n") for y in range(line_count)]
            line_offsets = []
            off = 0
            for ln in lines:
                line_offsets.append(off)
                off += len(ln) + 1
            full_txt = "\n".join(lines)

            repls = []
            for (_, sp, ep, _, _), ntxt in zip(regions, new_texts):
                a = line_offsets[sp[1]] + sp[0]
                b = line_offsets[ep[1]] + ep[0]
                repls.append((a, b, ntxt))

            for a, b, ntxt in sorted(repls, key=lambda it: it[0], reverse=True):
                full_txt = full_txt[:a] + ntxt + full_txt[b:]

            _emacs_replace_line_range(0, line_count - 1, full_txt.split("\n"))
            N10X.Editor.ClearSelection()
            new_max = max(0, N10X.Editor.GetLineCount() - 1)
            _emacs_sync_vim_cursor(regions[0][1][0], min(regions[0][1][1], new_max))
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    N10X.Editor.SetStatusBarText(f"{label} {len(regions)} selections.")


def SwapSelections():
    """
    Emacs transpose-regions:
    Swaps 2 multi-cursor selections (or reverses 3+ selections). If cursors have no
    selection, automatically swaps the numbers/identifiers under each cursor.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return
    regions = _collect_multi_regions_for_swap()
    if len(regions) < 2:
        N10X.Editor.SetStatusBarText("SwapSelections: Place 2+ cursors or selections first.")
        return
    texts = [r[3] for r in regions]
    _apply_region_permutation(regions, list(reversed(texts)), "Swapped")


def RotateSelections():
    """
    Cyclically rotates 2+ multi-cursor selections (A, B, C -> C, A, B).
    """
    if N10X.Editor.GetLineCount() <= 0:
        return
    regions = _collect_multi_regions_for_swap()
    if len(regions) < 2:
        N10X.Editor.SetStatusBarText("RotateSelections: Place 2+ cursors or selections first.")
        return
    texts = [r[3] for r in regions]
    rotated = [texts[-1]] + texts[:-1]
    _apply_region_permutation(regions, rotated, "Rotated")


# --- 8. DeleteBlankLines (Emacs C-x C-o) ---
def DeleteBlankLines():
    """
    Emacs C-x C-o (delete-blank-lines):
    - On a run of 2+ blank lines: collapses them to 1 single empty line.
    - On an isolated single blank line: deletes that blank line.
    - On a non-blank line: deletes all blank lines immediately following it.
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return

    vim_mod = _get_vim_mod()
    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        N10X.Editor.ClearSelection()

    cx, cy = N10X.Editor.GetCursorPos()
    cy = max(0, min(line_count - 1, cy))

    def _is_blank(y):
        return (N10X.Editor.GetLine(y) or "").strip() == ""

    # Check no-op conditions BEFORE opening an undo group
    if not _is_blank(cy) and (cy + 1 >= line_count or not _is_blank(cy + 1)):
        N10X.Editor.SetStatusBarText("DeleteBlankLines: No blank lines to delete.")
        return
    if line_count == 1 and (N10X.Editor.GetLine(0) or "").rstrip("\r\n") == "":
        N10X.Editor.SetStatusBarText("DeleteBlankLines: No blank lines to delete.")
        return

    status_msg = ""
    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        if _is_blank(cy):
            b1 = cy
            while b1 > 0 and _is_blank(b1 - 1):
                b1 -= 1
            b2 = cy
            while b2 < line_count - 1 and _is_blank(b2 + 1):
                b2 += 1
            if b2 > b1:
                _emacs_replace_line_range(b1, b2, [""])
                _emacs_sync_vim_cursor(0, b1)
                status_msg = f"DeleteBlankLines: Collapsed {b2 - b1 + 1} blank lines to 1."
            else:
                _emacs_replace_line_range(b1, b1, [])
                _emacs_sync_vim_cursor(0, min(b1, max(0, N10X.Editor.GetLineCount() - 1)))
                status_msg = "DeleteBlankLines: Deleted isolated blank line."
        else:
            b1 = cy + 1
            b2 = b1
            while b2 < line_count - 1 and _is_blank(b2 + 1):
                b2 += 1
            _emacs_replace_line_range(b1, b2, [])
            _emacs_sync_vim_cursor(cx, min(cy, max(0, N10X.Editor.GetLineCount() - 1)))
            status_msg = f"DeleteBlankLines: Deleted {b2 - b1 + 1} following blank line(s)."
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    if status_msg:
        N10X.Editor.SetStatusBarText(status_msg)


# --- 9. CycleCase (Emacs string-inflection) ---
RE_CASE_TOKEN = re.compile(r"_*[A-Za-z][A-Za-z0-9_\-]*")


def _split_identifier_words(tok):
    """Splits snake_case, camelCase, PascalCase, SCREAMING_SNAKE, kebab-case into words."""
    chunks = [c for c in re.split(r"[_\-]+", tok) if c]
    words = []
    for ch in chunks:
        # Split camelCase / acronym boundaries: 'HTTPServer2' -> ['HTTP', 'Server', '2']
        sub = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+", ch)
        if sub:
            words.extend(sub)
        else:
            words.append(ch)
    return words


def _cycle_identifier_case(tok):
    lead_u = len(tok) - len(tok.lstrip("_"))
    trail_u = len(tok) - len(tok.rstrip("_"))
    prefix = "_" * lead_u
    suffix = "_" * trail_u if trail_u < len(tok) else ""
    core = tok[lead_u : len(tok) - trail_u] if trail_u > 0 else tok[lead_u:]
    if not core:
        return tok

    words = _split_identifier_words(core)
    if not words:
        return tok

    if len(words) == 1:
        w = words[0]
        if w.islower():
            cycled = w.capitalize()
        elif w.isupper():
            cycled = w.lower()
        else:
            cycled = w.upper()
        return prefix + cycled + suffix

    low_words = [w.lower() for w in words]
    snake = "_".join(low_words)
    camel = low_words[0] + "".join(w.capitalize() for w in low_words[1:])
    pascal = "".join(w.capitalize() for w in low_words)
    scream = "_".join(w.upper() for w in low_words)
    kebab = "-".join(low_words)

    ring = [snake, camel, pascal, scream, kebab]
    if core in ring:
        return prefix + ring[(ring.index(core) + 1) % len(ring)] + suffix

    # Best-guess current style for mixed/irregular input
    if "_" in core and core.isupper():
        cycled = kebab
    elif "-" in core:
        cycled = snake
    elif "_" in core:
        cycled = camel
    elif core[0].islower() and any(c.isupper() for c in core):
        cycled = pascal
    elif core[0].isupper() and any(c.islower() for c in core):
        cycled = scream
    else:
        cycled = snake
    return prefix + cycled + suffix


def _map_col_after_case_edits(col, line_mappings, clamp_inside=False):
    """
    Maps an original column `col` through `line_mappings` = [(s_col, e_col, new_s, new_e), ...]
    sorted left-to-right. When `clamp_inside=True`, keeps a 0-width cursor inside its shrunk token.
    """
    delta = 0
    for s_col, e_col, new_s, new_e in line_mappings:
        if col < s_col:
            return max(0, col + delta)
        if s_col <= col <= e_col:
            if clamp_inside:
                last_char = max(new_s, new_e - 1)
                return min(new_s + (col - s_col), last_char)
            if col == s_col:
                return new_s
            if col == e_col:
                return new_e
            return min(new_e, new_s + (col - s_col))
        delta += (new_e - new_s) - (e_col - s_col)
    return max(0, col + delta)


def CycleCase():
    """
    Emacs string-inflection:
    Cycles identifiers under selection (or under active cursor(s)) through:
    snake_case -> camelCase -> PascalCase -> SCREAMING_SNAKE -> kebab-case
    (Single words cycle lower -> Title -> UPPER -> lower; leading/trailing `_` are preserved.)
    """
    line_count = N10X.Editor.GetLineCount()
    if line_count <= 0:
        return

    targets_by_line = {}  # y -> dict[(s_col, e_col)] = (s_col, e_col, tok)
    sel_ranges_with_idx = []
    zero_cursors = []
    used_vim_visual = False
    used_rect = False
    vim_mod = _get_vim_mod()

    def _scan_slice(y, c1, c2):
        ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
        c1 = max(0, min(len(ln), c1))
        c2 = max(c1, min(len(ln), c2))
        if c2 <= c1:
            return
        sub = ln[c1:c2]
        if RE_CASE_TOKEN.fullmatch(sub):
            targets_by_line.setdefault(y, {})[(c1, c2)] = (c1, c2, sub)
            return
        for m in RE_CASE_TOKEN.finditer(sub):
            targets_by_line.setdefault(y, {})[(c1 + m.start(), c1 + m.end())] = (
                c1 + m.start(),
                c1 + m.end(),
                m.group(0),
            )

    if vim_mod is not None and getattr(vim_mod, "in_visual_mode", lambda: False)():
        used_vim_visual = True
        s, e = vim_mod._visual_bounds()
        vmode = vim_mod.g_Mode
        dollar = getattr(vim_mod, "g_VisualDollar", False)
        vim_mod.enter_normal_mode(pop_insert_undo=False)
        for y in range(max(0, s[1]), min(line_count - 1, e[1]) + 1):
            ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
            if vmode == vim_mod.Mode.VISUAL_BLOCK:
                c1, c2 = min(s[0], len(ln)), (len(ln) if dollar else min(len(ln), e[0] + 1))
            elif vmode == vim_mod.Mode.VISUAL_LINE:
                c1, c2 = 0, len(ln)
            else:
                c1 = s[0] if y == s[1] else 0
                c2 = min(len(ln), e[0] + 1) if y == e[1] else len(ln)
            _scan_slice(y, c1, c2)
    else:
        rect_sel = getattr(getattr(N10X.Editor, "buf", None), "rect_select", None)
        if rect_sel is not None:
            used_rect = True
            (sx, sy), (ex, ey) = rect_sel
            x1, x2 = min(sx, ex), max(sx, ex)
            for y in range(max(0, min(sy, ey)), min(line_count - 1, max(sy, ey)) + 1):
                _scan_slice(y, x1, x2)
        else:
            cursor_cnt = max(1, N10X.Editor.GetCursorCount())
            for idx in range(cursor_cnt):
                sp, ep = N10X.Editor.GetCursorSelection(cursor_index=idx)
                if sp != ep:
                    if (sp[1], sp[0]) > (ep[1], ep[0]):
                        sp, ep = ep, sp
                    sel_ranges_with_idx.append((idx, sp, ep))
            if sel_ranges_with_idx:
                for _, sp, ep in sel_ranges_with_idx:
                    sy, ey = sp[1], ep[1]
                    eff_ey = (ey - 1) if (ey > sy and ep[0] == 0) else ey
                    for y in range(max(0, sy), min(line_count - 1, eff_ey) + 1):
                        ln = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
                        c1 = sp[0] if y == sy else 0
                        c2 = ep[0] if (y == ey and not (ey > sy and ep[0] == 0)) else len(ln)
                        _scan_slice(y, c1, c2)
            else:
                for idx in range(cursor_cnt):
                    cx, cy = N10X.Editor.GetCursorPos(idx)
                    zero_cursors.append((idx, cx, cy))
                    if not (0 <= cy < line_count):
                        continue
                    ln = (N10X.Editor.GetLine(cy) or "").rstrip("\r\n")
                    matched = None
                    for m in RE_CASE_TOKEN.finditer(ln):
                        if m.start() <= cx < m.end():
                            matched = m
                            break
                    if matched is None:
                        for m in RE_CASE_TOKEN.finditer(ln):
                            if m.start() <= cx <= m.end():
                                matched = m
                                break
                    if matched is not None:
                        targets_by_line.setdefault(cy, {})[(matched.start(), matched.end())] = (
                            matched.start(),
                            matched.end(),
                            matched.group(0),
                        )

    if not targets_by_line:
        N10X.Editor.SetStatusBarText("CycleCase: No identifier found under cursor or selection.")
        return

    changed = 0
    mappings_by_line = {}  # y -> [(s_col, e_col, new_s, new_e), ...]

    N10X.Editor.PushUndoGroup()
    N10X.Editor.BeginTextUpdate()
    try:
        for y in sorted(targets_by_line.keys()):
            raw = N10X.Editor.GetLine(y)
            line_clean = raw.rstrip("\r\n")
            eol = raw[len(line_clean):]
            items = sorted(targets_by_line[y].values(), key=lambda it: it[0])

            line_map = []
            shift = 0
            new_tokens = []
            for s_col, e_col, tok in items:
                new_tok = _cycle_identifier_case(tok)
                new_s = s_col + shift
                new_e = new_s + len(new_tok)
                line_map.append((s_col, e_col, new_s, new_e))
                new_tokens.append((s_col, e_col, tok, new_tok))
                shift += len(new_tok) - (e_col - s_col)
            mappings_by_line[y] = line_map

            updated = line_clean
            for s_col, e_col, tok, new_tok in reversed(new_tokens):
                if new_tok != tok:
                    updated = updated[:s_col] + new_tok + updated[e_col:]
                    changed += 1
            if updated != line_clean:
                N10X.Editor.SetLine(y, updated + eol)

        if not used_vim_visual and not used_rect and not getattr(N10X, "_vim_ex_temp_rect", False):
            cur_cnt = N10X.Editor.GetCursorCount()
            if sel_ranges_with_idx:
                for idx, sp, ep in sel_ranges_with_idx:
                    if idx >= cur_cnt:
                        continue
                    ns_x = _map_col_after_case_edits(sp[0], mappings_by_line.get(sp[1], []), clamp_inside=False)
                    ne_x = (
                        _map_col_after_case_edits(ep[0], mappings_by_line.get(ep[1], []), clamp_inside=False)
                        if not (ep[1] > sp[1] and ep[0] == 0)
                        else 0
                    )
                    N10X.Editor.SetSelection((ns_x, sp[1]), (ne_x, ep[1]), cursor_index=idx)
            elif zero_cursors:
                if len(zero_cursors) == 1:
                    _, cx, cy = zero_cursors[0]
                    new_cx = _map_col_after_case_edits(cx, mappings_by_line.get(cy, []), clamp_inside=True)
                    _emacs_sync_vim_cursor(new_cx, cy)
                else:
                    for idx, cx, cy in zero_cursors:
                        if idx < cur_cnt:
                            new_cx = _map_col_after_case_edits(cx, mappings_by_line.get(cy, []), clamp_inside=True)
                            N10X.Editor.SetSelection((new_cx, cy), (new_cx, cy), cursor_index=idx)
        elif used_vim_visual:
            cx, cy = N10X.Editor.GetCursorPos()
            ln_len = len((N10X.Editor.GetLine(cy) or "").rstrip("\r\n"))
            _emacs_sync_vim_cursor(min(cx, max(0, ln_len - 1)), cy)
    finally:
        N10X.Editor.EndTextUpdate()
        N10X.Editor.PopUndoGroup()

    N10X.Editor.SetStatusBarText(f"CycleCase: transformed {changed} identifier(s).")


# --- 10. Occur (Emacs M-x occur) ---
def _occur_match_line(rx, pattern, line_clean):
    if line_clean == "" and "$" not in pattern:
        return None
    return rx.search(line_clean)


def _execute_occur(pattern):
    rx = _compile_smartcase_regex(pattern)
    if rx is None:
        N10X.Editor.SetStatusBarText(f"Occur: Invalid regex '{pattern}'.")
        return

    filename = N10X.Editor.GetCurrentFilename() or ""
    line_count = N10X.Editor.GetLineCount()
    matches = []

    for y in range(line_count):
        line_clean = (N10X.Editor.GetLine(y) or "").rstrip("\r\n")
        m = _occur_match_line(rx, pattern, line_clean)
        if m:
            preview = line_clean.strip()
            if len(preview) > 72:
                preview = preview[:69] + "..."
            matches.append((f"L{y + 1}: {preview}", filename, y, m.start()))

    if not matches:
        N10X.Editor.SetStatusBarText(f"Occur: 0 matches for '{pattern}'.")
        return

    def _on_filter(filter_text):
        terms = [t.lower() for t in (filter_text or "").split() if t]
        if not terms:
            filtered = matches
        else:
            filtered = [item for item in matches if all(t in item[0].lower() for t in terms)]
        N10X.Editor.SetFindSymbolPanelSymbols(filtered)

    N10X.Editor.ShowFindSymbolPanel(_on_filter)
    N10X.Editor.SetStatusBarText(f"Occur: {len(matches)} matching line(s) for '{pattern}'.")


def Occur(pattern=None):
    """
    Emacs M-x occur:
    Prompts for a smartcase regex (with live match count) and opens 10x's fuzzy
    jump panel listing every matching line in the current file in context.
    """
    if N10X.Editor.GetLineCount() <= 0:
        return

    if pattern is not None and str(pattern) != "":
        _execute_occur(str(pattern))
        return

    line_count = N10X.Editor.GetLineCount()
    snapshot = [(N10X.Editor.GetLine(y) or "").rstrip("\r\n") for y in range(line_count)]

    def _live_hint(txt):
        if not txt:
            return f"regex over {line_count} lines | Enter: open jump list | Esc"
        rx = _compile_smartcase_regex(txt)
        if rx is None:
            return "invalid regex..."
        hits = sum(1 for ln in snapshot if _occur_match_line(rx, txt, ln))
        return f"{hits}/{line_count} lines match | Enter: show list | Esc"

    _open_status_prompt(
        label="Occur",
        hint="Enter regex, Esc to cancel",
        on_submit=_execute_occur,
        allow_empty=False,
        cancel_label="Occur",
        hint_fn=_live_hint,
    )


N10X._user_commands["SortByColumn"] = SortByColumn
N10X._user_commands["RectangleNumberLines"] = RectangleNumberLines
N10X._user_commands["InlineCalc"] = InlineCalc
N10X._user_commands["KeepLines"] = KeepLines
N10X._user_commands["FlushLines"] = FlushLines
N10X._user_commands["DeleteDuplicateLines"] = DeleteDuplicateLines
N10X._user_commands["ExpandSelection"] = ExpandSelection
N10X._user_commands["ContractSelection"] = ContractSelection
N10X._user_commands["ExpandRegion"] = ExpandRegion
N10X._user_commands["ContractRegion"] = ContractRegion
N10X._user_commands["SwapSelections"] = SwapSelections
N10X._user_commands["RotateSelections"] = RotateSelections
N10X._user_commands["DeleteBlankLines"] = DeleteBlankLines
N10X._user_commands["CycleCase"] = CycleCase
N10X._user_commands["Occur"] = Occur