//! Reading the emulated screen: plain text for the agent, and an ANSI snapshot that
//! rebuilds the same picture (colors, cursor, modes) in a freshly opened xterm.js.

use alacritty_terminal::grid::Dimensions;
use alacritty_terminal::index::{Column, Line};
use alacritty_terminal::term::cell::{Cell, Flags};
use alacritty_terminal::term::{Term, TermMode};
use alacritty_terminal::vte::ansi::{Color, NamedColor};
use alacritty_terminal::event::EventListener;

/// Text of one grid line, wide-char spacers skipped, trailing blanks trimmed.
fn line_text<T: EventListener>(term: &Term<T>, line: i32) -> String {
    line_text_keeping(term, line, 0)
}

/// Like [`line_text`], but blanks before column ``keep`` stay (the cursor's line: a prompt ends
/// in "$ " and the cursor sits after the space).
fn line_text_keeping<T: EventListener>(term: &Term<T>, line: i32, keep: usize) -> String {
    let grid = term.grid();
    let row = &grid[Line(line)];
    let mut out = String::with_capacity(grid.columns());
    let mut kept = 0;
    for col in 0..grid.columns() {
        if col == keep {
            kept = out.len();
        }
        let cell = &row[Column(col)];
        if cell.flags.intersects(Flags::WIDE_CHAR_SPACER | Flags::LEADING_WIDE_CHAR_SPACER) {
            continue;
        }
        out.push(if cell.flags.contains(Flags::HIDDEN) { ' ' } else { cell.c });
        if let Some(extra) = cell.zerowidth() {
            out.extend(extra.iter());
        }
    }
    if keep >= grid.columns() {
        kept = out.len();
    }
    let trimmed = out.trim_end().len().max(kept);
    out.truncate(trimmed);
    out
}

pub fn visible_lines<T: EventListener>(term: &Term<T>) -> Vec<String> {
    let rows = term.grid().screen_lines() as i32;
    (0..rows).map(|line| line_text(term, line)).collect()
}

/// [`visible_lines`] with the cursor's line kept up to the cursor: what a pattern is matched
/// against, so "[$#] $" finds a prompt that ends in a space.
pub fn visible_lines_to_cursor<T: EventListener>(term: &Term<T>) -> Vec<String> {
    let rows = term.grid().screen_lines() as i32;
    let point = term.grid().cursor.point;
    (0..rows)
        .map(|line| if line == point.line.0 { line_text_keeping(term, line, point.column.0) } else { line_text(term, line) })
        .collect()
}

/// Up to ``count`` scrollback lines just above the screen, oldest first.
pub fn history_lines<T: EventListener>(term: &Term<T>, count: usize) -> Vec<String> {
    let available = term.grid().history_size();
    let take = count.min(available) as i32;
    (1..=take).rev().map(|back| line_text(term, -back)).collect()
}

pub fn cursor<T: EventListener>(term: &Term<T>) -> (usize, usize, bool) {
    let point = term.grid().cursor.point;
    let visible = term.mode().contains(TermMode::SHOW_CURSOR);
    (point.line.0.max(0) as usize, point.column.0, visible)
}

/// Hash of each screen row's text.
pub fn row_hashes<T: EventListener>(term: &Term<T>) -> Vec<u64> {
    use std::hash::{Hash, Hasher};
    let grid = term.grid();
    (0..grid.screen_lines() as i32)
        .map(|line| {
            let mut hasher = std::collections::hash_map::DefaultHasher::new();
            let row = &grid[Line(line)];
            for col in 0..grid.columns() {
                row[Column(col)].c.hash(&mut hasher);
            }
            hasher.finish()
        })
        .collect()
}

/// Text of one screen row (for reporting which rows keep moving).
pub fn row_text<T: EventListener>(term: &Term<T>, row: usize) -> String {
    line_text(term, row as i32)
}

/// Cheap fingerprint of what is on screen (text + cursor), to tell a redraw that changed
/// nothing apart from real change.
pub fn fingerprint<T: EventListener>(term: &Term<T>) -> u64 {
    use std::hash::{Hash, Hasher};
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    let grid = term.grid();
    for line in 0..grid.screen_lines() as i32 {
        let row = &grid[Line(line)];
        for col in 0..grid.columns() {
            row[Column(col)].c.hash(&mut hasher);
        }
    }
    grid.cursor.point.line.0.hash(&mut hasher);
    grid.cursor.point.column.0.hash(&mut hasher);
    hasher.finish()
}

// --- ANSI snapshot ---------------------------------------------------------------

fn color_sgr(color: Color, foreground: bool, out: &mut String) {
    let base = if foreground { 30 } else { 40 };
    match color {
        Color::Named(named) => {
            let index = named as usize;
            match named {
                NamedColor::Foreground | NamedColor::BrightForeground | NamedColor::DimForeground
                | NamedColor::Background | NamedColor::Cursor => {
                    out.push_str(if foreground { ";39" } else { ";49" });
                }
                _ if index < 8 => out.push_str(&format!(";{}", base + index)),
                _ if index < 16 => out.push_str(&format!(";{}", base + 60 + index - 8)),
                // DimBlack.. DimWhite follow Cursor in the enum
                _ => {
                    let dim = index.saturating_sub(NamedColor::DimBlack as usize).min(7);
                    out.push_str(&format!(";{}", base + dim));
                }
            }
        }
        Color::Indexed(index) => out.push_str(&format!(";{};5;{}", base + 8, index)),
        Color::Spec(rgb) => out.push_str(&format!(";{};2;{};{};{}", base + 8, rgb.r, rgb.g, rgb.b)),
    }
}

fn cell_sgr(cell: &Cell) -> String {
    let mut sgr = String::from("\x1b[0");
    let flags = cell.flags;
    if flags.contains(Flags::BOLD) { sgr.push_str(";1"); }
    if flags.contains(Flags::DIM) { sgr.push_str(";2"); }
    if flags.contains(Flags::ITALIC) { sgr.push_str(";3"); }
    if flags.contains(Flags::DOUBLE_UNDERLINE) {
        sgr.push_str(";21");
    } else if flags.intersects(Flags::ALL_UNDERLINES) {
        sgr.push_str(";4");
    }
    if flags.contains(Flags::INVERSE) { sgr.push_str(";7"); }
    if flags.contains(Flags::HIDDEN) { sgr.push_str(";8"); }
    if flags.contains(Flags::STRIKEOUT) { sgr.push_str(";9"); }
    color_sgr(cell.fg, true, &mut sgr);
    color_sgr(cell.bg, false, &mut sgr);
    sgr.push('m');
    sgr
}

fn render_line<T: EventListener>(term: &Term<T>, line: i32, out: &mut String, last_sgr: &mut String) {
    let grid = term.grid();
    let row = &grid[Line(line)];
    let columns = grid.columns();
    // Trailing default blanks need not be written (keeps snapshots small)
    let mut end = columns;
    while end > 0 {
        let cell = &row[Column(end - 1)];
        let blank = cell.c == ' ' && cell.bg == Color::Named(NamedColor::Background)
            && !cell.flags.intersects(Flags::INVERSE | Flags::ALL_UNDERLINES | Flags::STRIKEOUT);
        if !blank { break; }
        end -= 1;
    }
    for col in 0..end {
        let cell = &row[Column(col)];
        if cell.flags.intersects(Flags::WIDE_CHAR_SPACER | Flags::LEADING_WIDE_CHAR_SPACER) {
            continue;
        }
        let sgr = cell_sgr(cell);
        if sgr != *last_sgr {
            out.push_str(&sgr);
            *last_sgr = sgr;
        }
        out.push(cell.c);
        if let Some(extra) = cell.zerowidth() {
            out.extend(extra.iter());
        }
    }
}

/// Escape sequences that redraw the current state in a reset terminal of the same size.
pub fn snapshot<T: EventListener>(term: &Term<T>, history: usize) -> String {
    let grid = term.grid();
    let mode = *term.mode();
    let rows = grid.screen_lines() as i32;
    let mut out = String::with_capacity(16 * 1024);
    let mut last_sgr = String::new();
    out.push_str("\x1b[0m");

    if mode.contains(TermMode::ALT_SCREEN) {
        out.push_str("\x1b[?1049h\x1b[H\x1b[2J");
        for line in 0..rows {
            out.push_str(&format!("\x1b[{};1H", line + 1));
            render_line(term, line, &mut out, &mut last_sgr);
        }
    } else {
        let take = history.min(grid.history_size()) as i32;
        let mut first = true;
        for line in (-take)..rows {
            if !first {
                out.push_str("\x1b[0m\r\n");
                last_sgr.clear();
            }
            first = false;
            render_line(term, line, &mut out, &mut last_sgr);
        }
    }
    out.push_str("\x1b[0m");
    let point = grid.cursor.point;
    out.push_str(&format!("\x1b[{};{}H", point.line.0.max(0) + 1, point.column.0 + 1));

    // Modes that change what the browser terminal sends back (arrow keys, paste, mouse)
    if mode.contains(TermMode::APP_CURSOR) { out.push_str("\x1b[?1h"); }
    if mode.contains(TermMode::APP_KEYPAD) { out.push_str("\x1b="); }
    if mode.contains(TermMode::BRACKETED_PASTE) { out.push_str("\x1b[?2004h"); }
    if mode.contains(TermMode::FOCUS_IN_OUT) { out.push_str("\x1b[?1004h"); }
    if mode.contains(TermMode::MOUSE_REPORT_CLICK) { out.push_str("\x1b[?1000h"); }
    if mode.contains(TermMode::MOUSE_DRAG) { out.push_str("\x1b[?1002h"); }
    if mode.contains(TermMode::MOUSE_MOTION) { out.push_str("\x1b[?1003h"); }
    if mode.contains(TermMode::SGR_MOUSE) { out.push_str("\x1b[?1006h"); }
    if !mode.contains(TermMode::LINE_WRAP) { out.push_str("\x1b[?7l"); }
    out.push_str(if mode.contains(TermMode::SHOW_CURSOR) { "\x1b[?25h" } else { "\x1b[?25l" });
    out
}
