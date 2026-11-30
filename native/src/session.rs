//! One terminal: a real PTY (ConPTY on Windows) with a program in it, and an emulator
//! (alacritty_terminal) that keeps the screen exactly as a terminal would show it.

use std::io::{Read, Write};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use alacritty_terminal::event::{Event, EventListener, WindowSize};
use alacritty_terminal::grid::Dimensions;
use alacritty_terminal::term::{Config, Term, TermMode};
use alacritty_terminal::vte::ansi::{Processor, Rgb};
use portable_pty::{native_pty_system, ChildKiller, CommandBuilder, MasterPty, PtySize};
use serde::Serialize;
use serde_json::Value;
use tokio::sync::{broadcast, Notify};

use crate::screen;

pub const SNAPSHOT_HISTORY: usize = 1000;

pub fn now_ms() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis() as u64).unwrap_or(0)
}

/// What WebSocket viewers receive.
#[derive(Clone, Debug)]
pub enum Out {
    Output(Vec<u8>),
    /// The size changed: redraw from scratch at this size.
    Snapshot { cols: u16, rows: u16, data: String },
    Title(String),
    Exit(Option<i32>),
}

pub struct TermSize {
    pub cols: usize,
    pub rows: usize,
}

impl Dimensions for TermSize {
    fn total_lines(&self) -> usize { self.rows }
    fn screen_lines(&self) -> usize { self.rows }
    fn columns(&self) -> usize { self.cols }
}

type Writer = Arc<Mutex<Box<dyn Write + Send>>>;

/// Answers the terminal's own queries (cursor position, colors, size) back into the PTY;
/// programs like vim and Claude Code wait for these.
pub struct Listener {
    writer: Writer,
    title: Arc<Mutex<String>>,
    size: Arc<Mutex<(u16, u16)>>,
    tx: broadcast::Sender<Out>,
}

fn default_color(index: usize) -> Rgb {
    const BASE: [(u8, u8, u8); 16] = [
        (0, 0, 0), (205, 49, 49), (13, 188, 121), (229, 229, 16),
        (36, 114, 200), (188, 63, 188), (17, 168, 205), (229, 229, 229),
        (102, 102, 102), (241, 76, 76), (35, 209, 139), (245, 245, 67),
        (59, 142, 234), (214, 112, 214), (41, 184, 219), (255, 255, 255),
    ];
    let (r, g, b) = match index {
        0..=15 => BASE[index],
        16..=231 => {
            let i = index - 16;
            let step = |v: usize| if v == 0 { 0 } else { (55 + v * 40) as u8 };
            (step(i / 36), step((i / 6) % 6), step(i % 6))
        }
        232..=255 => {
            let v = (8 + (index - 232) * 10) as u8;
            (v, v, v)
        }
        257 => (30, 30, 30),       // background
        _ => (229, 229, 229),      // foreground, cursor, the rest
    };
    Rgb { r, g, b }
}

impl Listener {
    fn reply(&self, text: &str) {
        if let Ok(mut writer) = self.writer.lock() {
            let _ = writer.write_all(text.as_bytes());
            let _ = writer.flush();
        }
    }
}

impl EventListener for Listener {
    fn send_event(&self, event: Event) {
        match event {
            Event::PtyWrite(text) => self.reply(&text),
            Event::Title(title) => {
                *self.title.lock().unwrap() = title.clone();
                let _ = self.tx.send(Out::Title(title));
            }
            Event::ResetTitle => {
                self.title.lock().unwrap().clear();
                let _ = self.tx.send(Out::Title(String::new()));
            }
            Event::ColorRequest(index, format) => self.reply(&format(default_color(index))),
            Event::TextAreaSizeRequest(format) => {
                let (cols, rows) = *self.size.lock().unwrap();
                self.reply(&format(WindowSize { num_lines: rows, num_cols: cols, cell_width: 8, cell_height: 16 }));
            }
            Event::ClipboardLoad(_, format) => self.reply(&format("")),
            _ => {}
        }
    }
}

pub struct Emu {
    pub term: Term<Listener>,
    parser: Processor,
    pub cols: u16,
    pub rows: u16,
    fingerprint: u64,
    /// Last time the visible screen (text or cursor) actually changed.
    pub changed_at: Instant,
    pub changed_at_ms: u64,
    pub output_at_ms: u64,
    pub output_bytes: u64,
    /// Per screen row: text hash, when it last changed, how many times it changed.
    row_hash: Vec<u64>,
    pub row_changed: Vec<Instant>,
    pub row_changes: Vec<u32>,
    /// Shell integration (OSC 133): commands the shell reported finished, and the last exit code.
    pub commands_done: u64,
    pub last_exit: Option<i32>,
    pub mark_at: Instant,
    osc: Option<Vec<u8>>,
    prev_esc: bool,
}

impl Emu {
    fn after_change(&mut self) {
        let rows = screen::row_hashes(&self.term);
        let now = Instant::now();
        if rows.len() != self.row_hash.len() {
            self.row_hash = vec![0; rows.len()];
            self.row_changed = vec![now; rows.len()];
            self.row_changes = vec![0; rows.len()];
        }
        for (index, hash) in rows.iter().enumerate() {
            if self.row_hash[index] != *hash {
                self.row_hash[index] = *hash;
                self.row_changed[index] = now;
                self.row_changes[index] = self.row_changes[index].saturating_add(1);
            }
        }
        let print = screen::fingerprint(&self.term);
        if print != self.fingerprint {
            self.fingerprint = print;
            self.changed_at = now;
            self.changed_at_ms = now_ms();
        }
    }

    /// Watches the raw output for OSC 133 marks (``ESC ] 133 ; D ; <exit> BEL``): the shell
    /// says a command finished. The emulator itself ignores these sequences.
    fn scan_marks(&mut self, bytes: &[u8]) {
        for &b in bytes {
            match self.osc.as_mut() {
                Some(buf) => {
                    let st = b == b'\\' && buf.last() == Some(&0x1b);
                    if b == 0x07 || st {
                        let mut content = self.osc.take().unwrap_or_default();
                        if st {
                            content.pop();
                        }
                        self.handle_osc(&content);
                    } else if buf.len() < 128 {
                        buf.push(b);
                    } else {
                        self.osc = None;
                    }
                }
                None => {
                    if self.prev_esc && b == b']' {
                        self.osc = Some(Vec::new());
                    }
                }
            }
            self.prev_esc = b == 0x1b;
        }
    }

    fn handle_osc(&mut self, content: &[u8]) {
        let Ok(text) = std::str::from_utf8(content) else { return };
        if let Some(rest) = text.strip_prefix("133;D") {
            self.commands_done += 1;
            self.mark_at = Instant::now();
            self.last_exit = rest.trim_start_matches(';').split(';').next().and_then(|v| v.trim().parse().ok());
        }
    }
}

#[derive(Clone, Copy, Serialize)]
pub struct ExitInfo {
    pub code: Option<i32>,
    pub at_ms: u64,
}

pub struct Session {
    pub id: String,
    pub argv: Vec<String>,
    pub cwd: String,
    pub pid: Option<u32>,
    pub created_at_ms: u64,
    pub idle_close_secs: u64,
    pub meta: Mutex<Value>,
    pub emu: Mutex<Emu>,
    pub title: Arc<Mutex<String>>,
    pub exit: Mutex<Option<ExitInfo>>,
    pub last_input_ms: Mutex<u64>,
    pub tx: broadcast::Sender<Out>,
    pub notify: Notify,
    writer: Writer,
    master: Mutex<Option<Box<dyn MasterPty + Send>>>,
    killer: Mutex<Box<dyn ChildKiller + Send + Sync>>,
    size: Arc<Mutex<(u16, u16)>>,
}

pub struct Spawn {
    pub id: String,
    pub argv: Vec<String>,
    pub cwd: Option<String>,
    pub env: Vec<(String, String)>,
    pub cols: u16,
    pub rows: u16,
    pub scrollback: usize,
    pub idle_close_secs: u64,
    pub meta: Value,
}

impl Session {
    pub fn spawn(spec: Spawn) -> Result<Arc<Session>, String> {
        if spec.argv.is_empty() {
            return Err("没有要运行的程序".into());
        }
        let cols = spec.cols.clamp(20, 500);
        let rows = spec.rows.clamp(5, 200);
        let pair = native_pty_system()
            .openpty(PtySize { rows, cols, pixel_width: 0, pixel_height: 0 })
            .map_err(|e| format!("无法创建伪终端: {e}"))?;
        let mut cmd = CommandBuilder::new(&spec.argv[0]);
        cmd.args(&spec.argv[1..]);
        if let Some(cwd) = spec.cwd.as_ref().filter(|c| !c.is_empty()) {
            cmd.cwd(cwd);
        }
        cmd.env("TERM", "xterm-256color");
        cmd.env("COLORTERM", "truecolor");
        for (key, value) in &spec.env {
            cmd.env(key, value);
        }
        let mut child = pair.slave.spawn_command(cmd).map_err(|e| format!("无法启动 {}: {e}", spec.argv[0]))?;
        drop(pair.slave);
        let pid = child.process_id();
        let killer = child.clone_killer();
        let mut reader = pair.master.try_clone_reader().map_err(|e| format!("读不到伪终端: {e}"))?;
        let writer: Writer = Arc::new(Mutex::new(pair.master.take_writer().map_err(|e| format!("写不了伪终端: {e}"))?));

        let (tx, _) = broadcast::channel(2048);
        let title = Arc::new(Mutex::new(String::new()));
        let size = Arc::new(Mutex::new((cols, rows)));
        let listener = Listener { writer: writer.clone(), title: title.clone(), size: size.clone(), tx: tx.clone() };
        let config = Config { scrolling_history: spec.scrollback.clamp(100, 100_000), ..Config::default() };
        let term = Term::new(config, &TermSize { cols: cols as usize, rows: rows as usize }, listener);
        let now = now_ms();
        let emu = Emu {
            term,
            parser: Processor::new(),
            cols,
            rows,
            fingerprint: 0,
            changed_at: Instant::now(),
            changed_at_ms: now,
            output_at_ms: 0,
            output_bytes: 0,
            row_hash: Vec::new(),
            row_changed: Vec::new(),
            row_changes: Vec::new(),
            commands_done: 0,
            last_exit: None,
            mark_at: Instant::now(),
            osc: None,
            prev_esc: false,
        };
        let session = Arc::new(Session {
            id: spec.id,
            argv: spec.argv,
            cwd: spec.cwd.unwrap_or_default(),
            pid,
            created_at_ms: now,
            idle_close_secs: spec.idle_close_secs,
            meta: Mutex::new(spec.meta),
            emu: Mutex::new(emu),
            title,
            exit: Mutex::new(None),
            last_input_ms: Mutex::new(now),
            tx,
            notify: Notify::new(),
            writer,
            master: Mutex::new(Some(pair.master)),
            killer: Mutex::new(killer),
            size,
        });

        let reading = session.clone();
        std::thread::Builder::new()
            .name(format!("pty-read-{}", reading.id))
            .spawn(move || {
                let mut buf = vec![0u8; 64 * 1024];
                loop {
                    match reader.read(&mut buf) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => reading.feed(&buf[..n]),
                    }
                }
                reading.notify.notify_waiters();
            })
            .map_err(|e| e.to_string())?;

        let waiting = session.clone();
        std::thread::Builder::new()
            .name(format!("pty-wait-{}", waiting.id))
            .spawn(move || {
                let code = child.wait().ok().map(|status| status.exit_code() as i32);
                // Let the reader drain what the program printed last, then close the PTY so a
                // ConPTY reader (which never sees EOF on its own) returns too.
                std::thread::sleep(Duration::from_millis(300));
                *waiting.exit.lock().unwrap() = Some(ExitInfo { code, at_ms: now_ms() });
                waiting.master.lock().unwrap().take();
                let _ = waiting.tx.send(Out::Exit(code));
                waiting.notify.notify_waiters();
            })
            .map_err(|e| e.to_string())?;
        Ok(session)
    }

    fn feed(&self, bytes: &[u8]) {
        {
            let mut emu = self.emu.lock().unwrap();
            let Emu { term, parser, .. } = &mut *emu;
            parser.advance(term, bytes);
            emu.scan_marks(bytes);
            emu.output_bytes += bytes.len() as u64;
            emu.output_at_ms = now_ms();
            emu.after_change();
            // Sent under the lock so a viewer that snapshots under it never misses or repeats bytes
            let _ = self.tx.send(Out::Output(bytes.to_vec()));
        }
        self.notify.notify_waiters();
    }

    /// Ends a synchronized update (DEC 2026) the program never closed.
    pub fn flush_sync_timeout(&self) {
        let mut emu = self.emu.lock().unwrap();
        let expired = emu.parser.sync_timeout().sync_timeout().is_some_and(|at| Instant::now() >= at);
        if expired {
            let Emu { term, parser, .. } = &mut *emu;
            parser.stop_sync(term);
            emu.after_change();
            drop(emu);
            self.notify.notify_waiters();
        }
    }

    pub fn exited(&self) -> Option<ExitInfo> {
        *self.exit.lock().unwrap()
    }

    pub fn app_cursor(&self) -> bool {
        self.emu.lock().unwrap().term.mode().contains(TermMode::APP_CURSOR)
    }

    pub fn bracketed_paste(&self) -> bool {
        self.emu.lock().unwrap().term.mode().contains(TermMode::BRACKETED_PASTE)
    }

    pub fn touch_input(&self) {
        *self.last_input_ms.lock().unwrap() = now_ms();
    }

    /// Blocking write (call from a blocking thread).
    pub fn write_blocking(&self, bytes: &[u8]) -> Result<(), String> {
        if self.exited().is_some() {
            return Err("程序已经退出".into());
        }
        // Small chunks, lock released in between: the reader thread also writes here (answers
        // to terminal queries) and must not wait behind a large paste the program is slow to read.
        for chunk in bytes.chunks(1024) {
            let mut writer = self.writer.lock().unwrap();
            writer.write_all(chunk).map_err(|e| format!("写入失败: {e}"))?;
            writer.flush().map_err(|e| format!("写入失败: {e}"))?;
        }
        Ok(())
    }

    pub fn resize(&self, cols: u16, rows: u16) -> Result<(), String> {
        let cols = cols.clamp(20, 500);
        let rows = rows.clamp(5, 200);
        let mut emu = self.emu.lock().unwrap();
        if emu.cols == cols && emu.rows == rows {
            return Ok(());
        }
        if let Some(master) = self.master.lock().unwrap().as_ref() {
            master
                .resize(PtySize { rows, cols, pixel_width: 0, pixel_height: 0 })
                .map_err(|e| format!("调整大小失败: {e}"))?;
        }
        emu.term.resize(TermSize { cols: cols as usize, rows: rows as usize });
        emu.cols = cols;
        emu.rows = rows;
        *self.size.lock().unwrap() = (cols, rows);
        emu.after_change();
        let data = screen::snapshot(&emu.term, SNAPSHOT_HISTORY);
        let _ = self.tx.send(Out::Snapshot { cols, rows, data });
        drop(emu);
        self.notify.notify_waiters();
        Ok(())
    }

    pub fn kill(&self) {
        if self.exited().is_none() {
            let _ = self.killer.lock().unwrap().kill();
        }
    }

    /// A receiver plus the snapshot it continues from, taken atomically.
    pub fn subscribe(&self) -> (broadcast::Receiver<Out>, u16, u16, String) {
        let emu = self.emu.lock().unwrap();
        let rx = self.tx.subscribe();
        (rx, emu.cols, emu.rows, screen::snapshot(&emu.term, SNAPSHOT_HISTORY))
    }

    /// Fresh snapshot for a viewer that fell behind, with a receiver starting right after it.
    pub fn resync(&self, rx: &broadcast::Receiver<Out>) -> (broadcast::Receiver<Out>, u16, u16, String) {
        let emu = self.emu.lock().unwrap();
        let fresh = rx.resubscribe();
        (fresh, emu.cols, emu.rows, screen::snapshot(&emu.term, SNAPSHOT_HISTORY))
    }

    pub fn last_activity_ms(&self) -> u64 {
        let output = self.emu.lock().unwrap().output_at_ms;
        output.max(*self.last_input_ms.lock().unwrap()).max(self.created_at_ms)
    }
}
