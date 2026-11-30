//! Named keys ("Enter", "C-c", "Up", "F5", "M-x", "C-Left") to the bytes a terminal sends.
//! Arrow / Home / End follow the application-cursor mode the program switched on (vim, less).

pub fn encode(name: &str, app_cursor: bool) -> Result<Vec<u8>, String> {
    let raw = name.trim();
    if raw.is_empty() {
        return Err("空按键名".into());
    }
    let (mods, key) = split_modifiers(raw);
    let mut ctrl = mods.ctrl;
    let alt = mods.alt;
    let shift = mods.shift;
    let lower = key.to_ascii_lowercase();

    // Modifier number for CSI sequences: 1 + shift(1) + alt(2) + ctrl(4)
    let modnum = 1 + (shift as u8) + 2 * (alt as u8) + 4 * (ctrl as u8);

    let cursor = |final_byte: char| -> Vec<u8> {
        if modnum > 1 {
            format!("\x1b[1;{}{}", modnum, final_byte).into_bytes()
        } else if app_cursor {
            format!("\x1bO{}", final_byte).into_bytes()
        } else {
            format!("\x1b[{}", final_byte).into_bytes()
        }
    };
    let tilde = |code: u8| -> Vec<u8> {
        if modnum > 1 {
            format!("\x1b[{};{}~", code, modnum).into_bytes()
        } else {
            format!("\x1b[{}~", code).into_bytes()
        }
    };

    let seq: Vec<u8> = match lower.as_str() {
        "enter" | "return" | "cr" => b"\r".to_vec(),
        "tab" => {
            if shift {
                return Ok(b"\x1b[Z".to_vec());
            }
            b"\t".to_vec()
        }
        "backtab" => return Ok(b"\x1b[Z".to_vec()),
        "esc" | "escape" => b"\x1b".to_vec(),
        "backspace" | "bs" | "bspace" => b"\x7f".to_vec(),
        "space" | "spc" => b" ".to_vec(),
        "up" => return Ok(cursor('A')),
        "down" => return Ok(cursor('B')),
        "right" => return Ok(cursor('C')),
        "left" => return Ok(cursor('D')),
        "home" => return Ok(cursor('H')),
        "end" => return Ok(cursor('F')),
        "insert" | "ins" => return Ok(tilde(2)),
        "delete" | "del" => return Ok(tilde(3)),
        "pageup" | "pgup" | "ppage" => return Ok(tilde(5)),
        "pagedown" | "pgdn" | "npage" => return Ok(tilde(6)),
        "f1" => return Ok(ss3_or_csi('P', modnum)),
        "f2" => return Ok(ss3_or_csi('Q', modnum)),
        "f3" => return Ok(ss3_or_csi('R', modnum)),
        "f4" => return Ok(ss3_or_csi('S', modnum)),
        "f5" => return Ok(tilde(15)),
        "f6" => return Ok(tilde(17)),
        "f7" => return Ok(tilde(18)),
        "f8" => return Ok(tilde(19)),
        "f9" => return Ok(tilde(20)),
        "f10" => return Ok(tilde(21)),
        "f11" => return Ok(tilde(23)),
        "f12" => return Ok(tilde(24)),
        _ => {
            let mut chars = key.chars();
            let first = chars.next().unwrap();
            if chars.next().is_some() {
                return Err(format!("不认识的按键「{}」", raw));
            }
            let mut c = first;
            if shift && c.is_ascii_alphabetic() {
                c = c.to_ascii_uppercase();
            }
            if ctrl {
                if let Some(b) = ctrl_byte(c) {
                    ctrl = false;
                    let _ = ctrl;
                    let mut out = Vec::new();
                    if alt {
                        out.push(0x1b);
                    }
                    out.push(b);
                    return Ok(out);
                }
                return Err(format!("Ctrl 不能和「{}」组合", c));
            }
            let mut buf = [0u8; 4];
            c.encode_utf8(&mut buf).as_bytes().to_vec()
        }
    };
    let mut out = Vec::new();
    if ctrl {
        // Ctrl+Enter / Ctrl+Space etc.: Ctrl+Space is NUL, the rest send the plain key
        if lower == "space" || lower == "spc" {
            return Ok(if alt { vec![0x1b, 0] } else { vec![0] });
        }
    }
    if alt {
        out.push(0x1b);
    }
    out.extend(seq);
    Ok(out)
}

fn ss3_or_csi(final_byte: char, modnum: u8) -> Vec<u8> {
    if modnum > 1 {
        format!("\x1b[1;{}{}", modnum, final_byte).into_bytes()
    } else {
        format!("\x1bO{}", final_byte).into_bytes()
    }
}

fn ctrl_byte(c: char) -> Option<u8> {
    match c {
        'a'..='z' => Some(c as u8 - b'a' + 1),
        'A'..='Z' => Some(c as u8 - b'A' + 1),
        '@' | '2' | ' ' => Some(0),
        '[' | '3' => Some(0x1b),
        '\\' | '4' => Some(0x1c),
        ']' | '5' => Some(0x1d),
        '^' | '6' => Some(0x1e),
        '_' | '7' | '-' | '/' => Some(0x1f),
        '?' | '8' => Some(0x7f),
        _ => None,
    }
}

#[derive(Default)]
struct Mods {
    ctrl: bool,
    alt: bool,
    shift: bool,
}

/// "C-c", "Ctrl+C", "ctrl-shift-tab", "M-x", "A-Left", "S-Tab", "^C".
fn split_modifiers(raw: &str) -> (Mods, &str) {
    let mut mods = Mods::default();
    if let Some(rest) = raw.strip_prefix('^') {
        if rest.chars().count() == 1 {
            mods.ctrl = true;
            return (mods, rest);
        }
    }
    let mut rest = raw;
    loop {
        let Some(pos) = rest.find(['-', '+']) else { break };
        if pos == 0 || pos + 1 >= rest.len() {
            break; // "-" itself, or a trailing separator ("C--" means Ctrl + '-')
        }
        let word = rest[..pos].to_ascii_lowercase();
        match word.as_str() {
            "c" | "ctrl" | "control" => mods.ctrl = true,
            "m" | "a" | "alt" | "meta" | "opt" | "option" => mods.alt = true,
            "s" | "shift" => mods.shift = true,
            _ => break,
        }
        rest = &rest[pos + 1..];
    }
    (mods, rest)
}

#[cfg(test)]
mod tests {
    use super::encode;

    #[test]
    fn basics() {
        assert_eq!(encode("Enter", false).unwrap(), b"\r");
        assert_eq!(encode("C-c", false).unwrap(), vec![3]);
        assert_eq!(encode("Ctrl+C", false).unwrap(), vec![3]);
        assert_eq!(encode("^D", false).unwrap(), vec![4]);
        assert_eq!(encode("Up", false).unwrap(), b"\x1b[A");
        assert_eq!(encode("Up", true).unwrap(), b"\x1bOA");
        assert_eq!(encode("C-Left", true).unwrap(), b"\x1b[1;5D");
        assert_eq!(encode("M-x", false).unwrap(), b"\x1bx");
        assert_eq!(encode("S-Tab", false).unwrap(), b"\x1b[Z");
        assert_eq!(encode("F5", false).unwrap(), b"\x1b[15~");
        assert_eq!(encode("PageDown", false).unwrap(), b"\x1b[6~");
        assert_eq!(encode("-", false).unwrap(), b"-");
        assert_eq!(encode("C--", false).unwrap(), vec![0x1f]);
        assert!(encode("Hyper", false).is_err());
    }
}
