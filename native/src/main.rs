//! foxterm: terminals for Foxran. Real PTYs (ConPTY on Windows, openpty elsewhere) with a
//! full terminal emulator, so full-screen programs (vim, htop, Claude Code) read back exactly
//! as they look. Listens on 127.0.0.1 only; requests carry the token from FOXTERM_TOKEN.
//!
//!   GET    /health
//!   GET    /sessions                     list
//!   POST   /sessions                     open {argv, cwd, env, cols, rows, scrollback, idle_close_secs, meta}
//!   GET    /sessions/{id}                summary
//!   GET    /sessions/{id}/screen?history=N
//!   PATCH  /sessions/{id}/meta           merge keys (null removes)
//!   POST   /sessions/{id}/input          {items: [{text, paste} | {key} | {sleep_ms}]}
//!   POST   /sessions/{id}/resize         {cols, rows}
//!   POST   /sessions/{id}/wait           {idle_ms, pattern, timeout_ms}
//!   DELETE /sessions/{id}                kill and forget
//!   GET    /sessions/{id}/ws             live view: binary output, JSON control messages

mod keys;
mod screen;
mod session;

use std::collections::HashMap;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use axum::extract::ws::{Message, WebSocket, WebSocketUpgrade};
use axum::extract::{Path, Query, Request, State};
use axum::http::StatusCode;
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use tokio::sync::broadcast::error::RecvError;

use session::{now_ms, Out, Session, Spawn};

const KEEP_EXITED_MS: u64 = 3600 * 1000;

struct App {
    sessions: Mutex<HashMap<String, Arc<Session>>>,
    token: String,
    max_sessions: usize,
}

type Shared = Arc<App>;

fn error(status: StatusCode, message: impl Into<String>) -> Response {
    (status, Json(json!({ "error": message.into() }))).into_response()
}

fn new_id() -> String {
    let mut bytes = [0u8; 3];
    let _ = getrandom::getrandom(&mut bytes);
    format!("t{:02x}{:02x}{:02x}", bytes[0], bytes[1], bytes[2])
}

fn find(app: &App, id: &str) -> Result<Arc<Session>, Response> {
    app.sessions
        .lock()
        .unwrap()
        .get(id)
        .cloned()
        .ok_or_else(|| error(StatusCode::NOT_FOUND, format!("没有终端 {id}（可能已关闭）")))
}

fn summary(s: &Session) -> Value {
    let emu = s.emu.lock().unwrap();
    let mode = *emu.term.mode();
    let exit = s.exited();
    json!({
        "id": s.id,
        "argv": s.argv,
        "cwd": s.cwd,
        "pid": s.pid,
        "cols": emu.cols,
        "rows": emu.rows,
        "title": s.title.lock().unwrap().clone(),
        "created_at": s.created_at_ms,
        "last_output_at": emu.output_at_ms,
        "last_change_at": emu.changed_at_ms,
        "last_input_at": *s.last_input_ms.lock().unwrap(),
        "output_bytes": emu.output_bytes,
        "alt_screen": mode.contains(alacritty_terminal::term::TermMode::ALT_SCREEN),
        "exited": exit.is_some(),
        "exit_code": exit.and_then(|e| e.code),
        "idle_close_secs": s.idle_close_secs,
        "meta": s.meta.lock().unwrap().clone(),
    })
}

fn screen_json(s: &Session, history: usize) -> Value {
    let emu = s.emu.lock().unwrap();
    let term = &emu.term;
    let (row, col, visible) = screen::cursor(term);
    let mode = *term.mode();
    let exit = s.exited();
    json!({
        "id": s.id,
        "cols": emu.cols,
        "rows": emu.rows,
        "title": s.title.lock().unwrap().clone(),
        "cursor": { "row": row, "col": col, "visible": visible },
        "alt_screen": mode.contains(alacritty_terminal::term::TermMode::ALT_SCREEN),
        "app_cursor": mode.contains(alacritty_terminal::term::TermMode::APP_CURSOR),
        "lines": screen::visible_lines(term),
        "history": if history > 0 { screen::history_lines(term, history) } else { Vec::new() },
        "history_size": alacritty_terminal::grid::Dimensions::history_size(term.grid()),
        "unchanged_ms": emu.changed_at.elapsed().as_millis() as u64,
        "output_bytes": emu.output_bytes,
        "exited": exit.is_some(),
        "exit_code": exit.and_then(|e| e.code),
    })
}

// --- handlers --------------------------------------------------------------------

async fn auth(State(app): State<Shared>, request: Request, next: Next) -> Response {
    if !app.token.is_empty() {
        let given = request.headers().get("x-foxterm-token").and_then(|v| v.to_str().ok()).unwrap_or("");
        if given != app.token {
            return error(StatusCode::UNAUTHORIZED, "token 不对");
        }
    }
    next.run(request).await
}

async fn list(State(app): State<Shared>) -> Response {
    let sessions: Vec<Arc<Session>> = app.sessions.lock().unwrap().values().cloned().collect();
    let mut items: Vec<Value> = sessions.iter().map(|s| summary(s)).collect();
    items.sort_by_key(|v| v["created_at"].as_u64().unwrap_or(0));
    Json(json!({ "sessions": items })).into_response()
}

#[derive(Deserialize)]
struct OpenBody {
    argv: Vec<String>,
    #[serde(default)]
    cwd: Option<String>,
    #[serde(default)]
    env: HashMap<String, String>,
    #[serde(default = "default_cols")]
    cols: u16,
    #[serde(default = "default_rows")]
    rows: u16,
    #[serde(default = "default_scrollback")]
    scrollback: usize,
    #[serde(default)]
    idle_close_secs: u64,
    #[serde(default)]
    meta: Value,
}

fn default_cols() -> u16 { 120 }
fn default_rows() -> u16 { 36 }
fn default_scrollback() -> usize { 5000 }

async fn open(State(app): State<Shared>, Json(body): Json<OpenBody>) -> Response {
    {
        let sessions = app.sessions.lock().unwrap();
        let live = sessions.values().filter(|s| s.exited().is_none()).count();
        if live >= app.max_sessions {
            return error(StatusCode::TOO_MANY_REQUESTS, format!("已经开了 {live} 个终端，先关掉不用的"));
        }
    }
    let spec = Spawn {
        id: new_id(),
        argv: body.argv,
        cwd: body.cwd,
        env: body.env.into_iter().collect(),
        cols: body.cols,
        rows: body.rows,
        scrollback: body.scrollback,
        idle_close_secs: body.idle_close_secs,
        meta: if body.meta.is_object() { body.meta } else { json!({}) },
    };
    let spawned = tokio::task::spawn_blocking(move || Session::spawn(spec)).await;
    match spawned {
        Ok(Ok(session)) => {
            let info = summary(&session);
            app.sessions.lock().unwrap().insert(session.id.clone(), session);
            Json(info).into_response()
        }
        Ok(Err(message)) => error(StatusCode::BAD_REQUEST, message),
        Err(e) => error(StatusCode::INTERNAL_SERVER_ERROR, e.to_string()),
    }
}

async fn show(State(app): State<Shared>, Path(id): Path<String>) -> Response {
    match find(&app, &id) {
        Ok(s) => Json(summary(&s)).into_response(),
        Err(r) => r,
    }
}

#[derive(Deserialize)]
struct ScreenQuery {
    #[serde(default)]
    history: usize,
}

async fn read_screen(State(app): State<Shared>, Path(id): Path<String>, Query(q): Query<ScreenQuery>) -> Response {
    match find(&app, &id) {
        Ok(s) => Json(screen_json(&s, q.history.min(10_000))).into_response(),
        Err(r) => r,
    }
}

async fn update_meta(State(app): State<Shared>, Path(id): Path<String>, Json(patch): Json<Map<String, Value>>) -> Response {
    let s = match find(&app, &id) {
        Ok(s) => s,
        Err(r) => return r,
    };
    {
        let mut meta = s.meta.lock().unwrap();
        if !meta.is_object() {
            *meta = json!({});
        }
        let object = meta.as_object_mut().unwrap();
        for (key, value) in patch {
            if value.is_null() {
                object.remove(&key);
            } else {
                object.insert(key, value);
            }
        }
    }
    Json(summary(&s)).into_response()
}

#[derive(Deserialize)]
struct InputItem {
    #[serde(default)]
    text: Option<String>,
    #[serde(default)]
    paste: bool,
    #[serde(default)]
    key: Option<String>,
    #[serde(default)]
    sleep_ms: Option<u64>,
}

#[derive(Deserialize)]
struct InputBody {
    items: Vec<InputItem>,
    /// Wait after sending; the pattern baseline is taken before anything is sent, so the
    /// echoed command line itself never counts as a match.
    #[serde(default)]
    wait: Option<WaitBody>,
}

async fn input(State(app): State<Shared>, Path(id): Path<String>, Json(body): Json<InputBody>) -> Response {
    let s = match find(&app, &id) {
        Ok(s) => s,
        Err(r) => return r,
    };
    // Resolve every key first: a typo must not leave half the input sent
    enum Step { Bytes(Vec<u8>), Sleep(u64) }
    let mut steps = Vec::new();
    for item in &body.items {
        if let Some(ms) = item.sleep_ms {
            steps.push(Step::Sleep(ms.min(10_000)));
        } else if let Some(name) = &item.key {
            match keys::encode(name, s.app_cursor()) {
                Ok(bytes) => steps.push(Step::Bytes(bytes)),
                Err(message) => return error(StatusCode::BAD_REQUEST, message),
            }
        } else if let Some(text) = &item.text {
            if item.paste && s.bracketed_paste() {
                steps.push(Step::Bytes(format!("\x1b[200~{text}\x1b[201~").into_bytes()));
            } else {
                // Typed text: a line break is the Enter key
                let typed = text.replace("\r\n", "\r").replace('\n', "\r");
                steps.push(Step::Bytes(typed.into_bytes()));
            }
        }
    }
    let waiter = match body.wait {
        Some(spec) => match Waiter::new(&s, spec, true) {
            Ok(w) => Some(w),
            Err(r) => return r,
        },
        None => None,
    };
    s.touch_input();
    for step in steps {
        match step {
            Step::Sleep(ms) => tokio::time::sleep(Duration::from_millis(ms)).await,
            Step::Bytes(bytes) => {
                let target = s.clone();
                let written = tokio::task::spawn_blocking(move || target.write_blocking(&bytes)).await;
                match written {
                    Ok(Ok(())) => {}
                    Ok(Err(message)) => return error(StatusCode::CONFLICT, message),
                    Err(e) => return error(StatusCode::INTERNAL_SERVER_ERROR, e.to_string()),
                }
            }
        }
    }
    match waiter {
        Some(w) => Json(w.run(&s).await).into_response(),
        None => Json(json!({ "ok": true })).into_response(),
    }
}

#[derive(Deserialize)]
struct ResizeBody {
    cols: u16,
    rows: u16,
}

async fn resize(State(app): State<Shared>, Path(id): Path<String>, Json(body): Json<ResizeBody>) -> Response {
    let s = match find(&app, &id) {
        Ok(s) => s,
        Err(r) => return r,
    };
    match s.resize(body.cols, body.rows) {
        Ok(()) => Json(summary(&s)).into_response(),
        Err(message) => error(StatusCode::BAD_REQUEST, message),
    }
}

#[derive(Deserialize)]
struct WaitBody {
    #[serde(default = "default_idle")]
    idle_ms: u64,
    #[serde(default)]
    pattern: Option<String>,
    #[serde(default = "default_timeout")]
    timeout_ms: u64,
    #[serde(default)]
    history: usize,
    /// Wait for the shell command(s) just sent to finish: OSC 133 "command done" marks from the
    /// shell's prompt hook, or (without them) the prompt reappearing on a new line.
    #[serde(default)]
    until_command: bool,
    /// How many commands must finish (lines submitted at once).
    #[serde(default = "default_commands")]
    commands: u64,
    /// Regex for the shell prompt line (fallback when the marks do not come through).
    #[serde(default)]
    prompt: Option<String>,
    /// In command mode: give up waiting when nothing changed this long (the command may be
    /// waiting for input).
    #[serde(default = "default_command_idle")]
    command_idle_ms: u64,
}

fn default_idle() -> u64 { 1500 }
fn default_timeout() -> u64 { 30_000 }
fn default_commands() -> u64 { 1 }
fn default_command_idle() -> u64 { 8000 }

/// Absolute line number (history counted) of the cursor, and whether the alternate screen is on.
fn cursor_anchor(s: &Session) -> (i64, bool) {
    let emu = s.emu.lock().unwrap();
    let history = alacritty_terminal::grid::Dimensions::history_size(emu.term.grid()) as i64;
    let alt = emu.term.mode().contains(alacritty_terminal::term::TermMode::ALT_SCREEN);
    (history + emu.term.grid().cursor.point.line.0 as i64, alt)
}

/// Text a pattern is searched in. With ``after`` (absolute line), only lines below it: what the
/// program printed after the input was sent, not the echoed command line. Without it the recent
/// scrollback plus the screen.
fn searchable(s: &Session, after: Option<i64>) -> String {
    let emu = s.emu.lock().unwrap();
    let history = alacritty_terminal::grid::Dimensions::history_size(emu.term.grid()) as i64;
    let mut lines = screen::history_lines(&emu.term, 300);
    let first_abs = history - lines.len() as i64;
    lines.extend(screen::visible_lines_to_cursor(&emu.term));
    match after {
        Some(anchor) => {
            let skip = (anchor + 1 - first_abs).max(0) as usize;
            lines.into_iter().skip(skip).collect::<Vec<_>>().join("\n")
        }
        None => lines.join("\n"),
    }
}

/// Waits for one of: the program exits; the pattern shows up (more times than when the wait
/// began); the shell command finishes (``until_command``); the screen settles. "Settles" means
/// no change for ``idle_ms``, or only one or two rows still moving (a spinner, a progress bar, a
/// clock), or, for a full-screen program that keeps redrawing, a pause after a redraw.
struct Waiter {
    pattern: Option<regex::Regex>,
    /// Main screen: search below this line. Alternate screen (full-screen program): None. A match
    /// means the pattern now occurs more often than ``baseline`` (what was there when waiting began).
    after: Option<i64>,
    anchor: i64,
    baseline: usize,
    idle: Duration,
    started: Instant,
    deadline: Instant,
    history: usize,
    until_command: bool,
    commands_base: u64,
    commands: u64,
    prompt: Option<regex::Regex>,
    command_idle: Duration,
    changes_base: Vec<u32>,
}

/// Rows that changed in the last ``window`` (and since the wait began), with how often they changed.
/// Rows that keep changing: changed more than once since the wait began and again within the
/// last half window. A row redrawn a couple of times and then left alone (a fresh shell drawing
/// its prompt) is not moving: the screen is just about to settle.
fn moving_rows(emu: &session::Emu, since: Instant, window: Duration, base: &[u32]) -> Vec<(usize, u32)> {
    let now = Instant::now();
    let from = since.max(now.checked_sub(window / 2).unwrap_or(since));
    emu.row_changed
        .iter()
        .enumerate()
        .filter(|(_, at)| **at > from)
        .map(|(row, _)| (row, emu.row_changes[row].saturating_sub(base.get(row).copied().unwrap_or(0))))
        .collect()
}

impl Waiter {
    /// ``typing``: the wait follows input just sent, whose echo lands on the cursor's line, so only
    /// lines below it count. A plain wait counts the cursor's line too (a command started earlier
    /// prints there next), against what it already shows.
    fn new(s: &Session, body: WaitBody, typing: bool) -> Result<Waiter, Response> {
        let compile = |p: &str, what: &str| -> Result<regex::Regex, Response> {
            // Multi-line: ^ and $ mean the start and end of a screen line
            regex::Regex::new(&format!("(?m){p}"))
                .map_err(|e| error(StatusCode::BAD_REQUEST, format!("{what} 不是合法的正则: {e}")))
        };
        let pattern = match body.pattern.as_deref().filter(|p| !p.is_empty()) {
            Some(p) => Some(compile(p, "pattern")?),
            None => None,
        };
        let prompt = match body.prompt.as_deref().filter(|p| !p.is_empty()) {
            Some(p) => Some(compile(p, "prompt")?),
            None => None,
        };
        let (anchor, alt) = cursor_anchor(s);
        let after = match (alt, typing) {
            (true, _) => None,
            (false, true) => Some(anchor),
            (false, false) => Some(anchor - 1),
        };
        let baseline = match (&pattern, alt, typing) {
            (Some(_), false, true) | (None, _, _) => 0,
            (Some(re), _, _) => re.find_iter(&searchable(s, after)).count(),
        };
        let (commands_base, changes_base) = {
            let emu = s.emu.lock().unwrap();
            (emu.commands_done, emu.row_changes.clone())
        };
        let started = Instant::now();
        Ok(Waiter {
            pattern,
            after,
            anchor,
            baseline,
            idle: Duration::from_millis(body.idle_ms.clamp(100, 600_000)),
            started,
            deadline: started + Duration::from_millis(body.timeout_ms.clamp(100, 3_600_000)),
            history: body.history.min(10_000),
            until_command: body.until_command,
            commands_base,
            commands: body.commands.max(1),
            prompt,
            command_idle: Duration::from_millis(body.command_idle_ms.clamp(500, 3_600_000)),
            changes_base,
        })
    }

    /// The finished command's exit code, when the shell reported one; Some(None) = finished
    /// (prompt is back) without a code.
    fn command_finished(&self, s: &Session) -> Option<Option<i32>> {
        let emu = s.emu.lock().unwrap();
        if emu.commands_done >= self.commands_base + self.commands {
            return Some(emu.last_exit);
        }
        let re = self.prompt.as_ref()?;
        if emu.term.mode().contains(alacritty_terminal::term::TermMode::ALT_SCREEN) {
            return None;
        }
        let history = alacritty_terminal::grid::Dimensions::history_size(emu.term.grid()) as i64;
        let row = emu.term.grid().cursor.point.line.0;
        let quiet = emu.changed_at.elapsed() >= Duration::from_millis(250);
        if history + row as i64 > self.anchor && quiet && re.is_match(&screen::row_text(&emu.term, row.max(0) as usize)) {
            return Some(None);
        }
        None
    }

    async fn run(self, s: &Session) -> Value {
        let mut last_check = Instant::now() - Duration::from_secs(1);
        let mut exit_code: Option<i32> = None;
        let poll = Duration::from_millis(100);
        let reason = loop {
            let notified = s.notify.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();

            if s.exited().is_some() {
                break "exit";
            }
            let now = Instant::now();
            if let Some(re) = &self.pattern {
                if now.duration_since(last_check) >= Duration::from_millis(80) {
                    last_check = now;
                    if re.find_iter(&searchable(s, self.after)).count() > self.baseline {
                        break "match";
                    }
                }
            } else if self.until_command && !s.emu.lock().unwrap().term.mode().contains(alacritty_terminal::term::TermMode::ALT_SCREEN) {
                // (a command that opened a full-screen program falls through to the screen rules below)
                if let Some(code) = self.command_finished(s) {
                    exit_code = code;
                    break "command_done";
                }
                let changed_at = s.emu.lock().unwrap().changed_at.max(self.started);
                if now.duration_since(changed_at) >= self.command_idle {
                    break "command_idle";
                }
            } else {
                let emu = s.emu.lock().unwrap();
                let changed_at = emu.changed_at.max(self.started);
                let alt = emu.term.mode().contains(alacritty_terminal::term::TermMode::ALT_SCREEN);
                if now.duration_since(changed_at) >= self.idle {
                    break "idle";
                }
                if now.duration_since(self.started) >= self.idle {
                    let moving = moving_rows(&emu, self.started, self.idle, &self.changes_base);
                    // A row that keeps changing (spinner, progress bar, clock) while the rest stays put
                    if !moving.is_empty() && moving.len() <= 2 && moving.iter().all(|(_, n)| *n >= 2) {
                        break "partial";
                    }
                    // A full-screen program redrawing on a timer: return in a pause between redraws
                    if alt && now.duration_since(self.started) >= self.idle * 2
                        && now.duration_since(emu.changed_at) >= Duration::from_millis(250)
                    {
                        break "refreshing";
                    }
                }
            }
            if now >= self.deadline {
                break "timeout";
            }
            tokio::select! {
                _ = &mut notified => {}
                _ = tokio::time::sleep_until((now + poll).min(self.deadline).into()) => {}
            }
        };
        if reason == "command_done" {
            // The mark comes just before the shell draws its prompt: wait for that redraw to land
            let until = Instant::now() + Duration::from_millis(600);
            while Instant::now() < until {
                {
                    let emu = s.emu.lock().unwrap();
                    if emu.changed_at > emu.mark_at && emu.changed_at.elapsed() >= Duration::from_millis(100) {
                        break;
                    }
                }
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
        }
        let mut result = screen_json(s, self.history);
        result["reason"] = json!(reason);
        result["waited_ms"] = json!(self.started.elapsed().as_millis() as u64);
        if reason == "command_done" {
            result["command_exit"] = json!(exit_code);
        }
        if matches!(reason, "partial" | "refreshing" | "timeout" | "command_idle") {
            let emu = s.emu.lock().unwrap();
            let window = self.idle.max(Duration::from_millis(1500));
            let mut moving = moving_rows(&emu, self.started, window, &self.changes_base);
            // Rows that keep changing say more than ones written once (the echoed command)
            if moving.iter().any(|(_, n)| *n >= 2) {
                moving.retain(|(_, n)| *n >= 2);
            }
            let total = moving.len();
            moving.truncate(6);
            result["moving_rows_total"] = json!(total);
            result["moving_rows"] = json!(moving
                .iter()
                .map(|(row, n)| json!({ "row": row, "changes": n, "text": screen::row_text(&emu.term, *row) }))
                .collect::<Vec<_>>());
        }
        result
    }
}

async fn wait(State(app): State<Shared>, Path(id): Path<String>, Json(body): Json<WaitBody>) -> Response {
    let s = match find(&app, &id) {
        Ok(s) => s,
        Err(r) => return r,
    };
    match Waiter::new(&s, body, false) {
        Ok(w) => Json(w.run(&s).await).into_response(),
        Err(r) => r,
    }
}

async fn close(State(app): State<Shared>, Path(id): Path<String>) -> Response {
    let removed = app.sessions.lock().unwrap().remove(&id);
    match removed {
        Some(s) => {
            s.kill();
            let _ = s.tx.send(Out::Exit(s.exited().and_then(|e| e.code)));
            Json(json!({ "ok": true, "id": id })).into_response()
        }
        None => error(StatusCode::NOT_FOUND, format!("没有终端 {id}")),
    }
}

// --- live view ------------------------------------------------------------------------

async fn ws(State(app): State<Shared>, Path(id): Path<String>, upgrade: WebSocketUpgrade) -> Response {
    match find(&app, &id) {
        Ok(s) => upgrade.on_upgrade(move |socket| viewer(socket, s)),
        Err(r) => r,
    }
}

#[derive(Deserialize)]
struct ClientMessage {
    #[serde(rename = "type")]
    kind: String,
    #[serde(default)]
    data: String,
    #[serde(default)]
    cols: u16,
    #[serde(default)]
    rows: u16,
}

async fn viewer(socket: WebSocket, s: Arc<Session>) {
    let (mut sink, mut stream) = socket.split();
    let (mut rx, cols, rows, data) = s.subscribe();
    let title = s.title.lock().unwrap().clone();
    let exit = s.exited();
    let hello = json!({ "type": "init", "cols": cols, "rows": rows, "title": title,
                        "exited": exit.is_some(), "exit_code": exit.and_then(|e| e.code) });
    if sink.send(Message::Text(hello.to_string().into())).await.is_err()
        || sink.send(Message::Binary(data.into_bytes().into())).await.is_err()
    {
        return;
    }
    loop {
        tokio::select! {
            event = rx.recv() => {
                let messages: Vec<Message> = match event {
                    Ok(Out::Output(bytes)) => vec![Message::Binary(bytes.into())],
                    Ok(Out::Snapshot { cols, rows, data }) => vec![
                        Message::Text(json!({ "type": "reset", "cols": cols, "rows": rows }).to_string().into()),
                        Message::Binary(data.into_bytes().into()),
                    ],
                    Ok(Out::Title(title)) => vec![Message::Text(json!({ "type": "title", "title": title }).to_string().into())],
                    Ok(Out::Exit(code)) => vec![Message::Text(json!({ "type": "exit", "exit_code": code }).to_string().into())],
                    Err(RecvError::Lagged(_)) => {
                        let (fresh, cols, rows, data) = s.resync(&rx);
                        rx = fresh;
                        vec![
                            Message::Text(json!({ "type": "reset", "cols": cols, "rows": rows }).to_string().into()),
                            Message::Binary(data.into_bytes().into()),
                        ]
                    }
                    Err(RecvError::Closed) => break,
                };
                for message in messages {
                    if sink.send(message).await.is_err() {
                        return;
                    }
                }
            }
            incoming = stream.next() => {
                let Some(Ok(message)) = incoming else { break };
                let text = match message {
                    Message::Text(text) => text.to_string(),
                    Message::Close(_) => break,
                    _ => continue,
                };
                let Ok(msg) = serde_json::from_str::<ClientMessage>(&text) else { continue };
                match msg.kind.as_str() {
                    "input" if !msg.data.is_empty() => {
                        s.touch_input();
                        let target = s.clone();
                        let bytes = msg.data.into_bytes();
                        let _ = tokio::task::spawn_blocking(move || target.write_blocking(&bytes)).await;
                    }
                    "resize" if msg.cols > 0 && msg.rows > 0 => {
                        let _ = s.resize(msg.cols, msg.rows);
                    }
                    _ => {}
                }
            }
        }
    }
}

// --- housekeeping ----------------------------------------------------------------------

async fn housekeeping(app: Shared) {
    let mut tick = tokio::time::interval(Duration::from_millis(50));
    let mut last_sweep = Instant::now();
    loop {
        tick.tick().await;
        let sessions: Vec<Arc<Session>> = app.sessions.lock().unwrap().values().cloned().collect();
        for s in &sessions {
            s.flush_sync_timeout();
        }
        if last_sweep.elapsed() < Duration::from_secs(15) {
            continue;
        }
        last_sweep = Instant::now();
        let now = now_ms();
        for s in sessions {
            let expired = match s.exited() {
                Some(exit) => now.saturating_sub(exit.at_ms) > KEEP_EXITED_MS,
                None => s.idle_close_secs > 0 && now.saturating_sub(s.last_activity_ms()) > s.idle_close_secs * 1000,
            };
            if expired {
                eprintln!("关闭终端 {}（{}）", s.id, if s.exited().is_some() { "已退出" } else { "空闲太久" });
                s.kill();
                app.sessions.lock().unwrap().remove(&s.id);
                let _ = s.tx.send(Out::Exit(s.exited().and_then(|e| e.code)));
            }
        }
    }
}

fn arg_value(args: &[String], name: &str) -> Option<String> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1).cloned())
}

/// On Windows a process started with CREATE_NEW_PROCESS_GROUP (as the host starts its services)
/// ignores Ctrl+C, and its children inherit that: the shells and programs in our terminals would
/// never stop on Ctrl+C. Turn normal Ctrl+C handling back on before starting any of them.
#[cfg(windows)]
fn allow_ctrl_c_for_children() {
    #[link(name = "kernel32")]
    extern "system" {
        fn SetConsoleCtrlHandler(handler: Option<unsafe extern "system" fn(u32) -> i32>, add: i32) -> i32;
    }
    unsafe {
        SetConsoleCtrlHandler(None, 0);
    }
}

#[cfg(not(windows))]
fn allow_ctrl_c_for_children() {}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--version") {
        println!("foxterm {}", env!("CARGO_PKG_VERSION"));
        return;
    }
    allow_ctrl_c_for_children();
    let port: u16 = arg_value(&args, "--port").and_then(|p| p.parse().ok()).unwrap_or(7681);
    let max_sessions: usize = arg_value(&args, "--max-sessions").and_then(|p| p.parse().ok()).unwrap_or(32);
    let token = std::env::var("FOXTERM_TOKEN").unwrap_or_default();
    let app: Shared = Arc::new(App { sessions: Mutex::new(HashMap::new()), token, max_sessions });

    let api = Router::new()
        .route("/sessions", get(list).post(open))
        .route("/sessions/{id}", get(show).delete(close))
        .route("/sessions/{id}/screen", get(read_screen))
        .route("/sessions/{id}/meta", axum::routing::patch(update_meta))
        .route("/sessions/{id}/input", post(input))
        .route("/sessions/{id}/resize", post(resize))
        .route("/sessions/{id}/wait", post(wait))
        .route("/sessions/{id}/ws", get(ws))
        .layer(middleware::from_fn_with_state(app.clone(), auth));
    let router = Router::new()
        .route("/health", get(|| async { Json(json!({ "ok": true, "version": env!("CARGO_PKG_VERSION") })) }))
        .merge(api)
        .with_state(app.clone());

    tokio::spawn(housekeeping(app.clone()));
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let listener = match tokio::net::TcpListener::bind(addr).await {
        Ok(listener) => listener,
        Err(e) => {
            eprintln!("无法监听 {addr}: {e}");
            std::process::exit(1);
        }
    };
    eprintln!("foxterm {} 监听 {addr}", env!("CARGO_PKG_VERSION"));
    if let Err(e) = axum::serve(listener, router).await {
        eprintln!("服务出错: {e}");
        std::process::exit(1);
    }
}
