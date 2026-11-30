/**
 * Key sequences for the key bar: "C-b d", "Esc \":wq\" Enter", "C-M-x", "S-Tab", "F5".
 * Tokens are separated by spaces; C- / M- (or A-) / S- prefixes stack; quoted text is typed as is.
 * Arrow-type keys follow the program's cursor-key mode (vim and less switch to application mode).
 */

export type Mods = { ctrl: boolean; alt: boolean; shift: boolean }

const NAMED: Record<string, string> = {
  esc: '\x1b', escape: '\x1b', tab: '\t', enter: '\r', return: '\r', space: ' ', spc: ' ',
  backspace: '\x7f', bs: '\x7f',
}
const CURSOR: Record<string, string> = { up: 'A', down: 'B', right: 'C', left: 'D', home: 'H', end: 'F' }
const TILDE: Record<string, number> = {
  insert: 2, ins: 2, delete: 3, del: 3, pageup: 5, pgup: 5, pagedown: 6, pgdn: 6,
  f5: 15, f6: 17, f7: 18, f8: 19, f9: 20, f10: 21, f11: 23, f12: 24,
}
const SS3: Record<string, string> = { f1: 'P', f2: 'Q', f3: 'R', f4: 'S' }

export function ctrlChar(ch: string): string | null {
  const c = ch.toLowerCase()
  if (c.length === 1 && c >= 'a' && c <= 'z') return String.fromCharCode(c.charCodeAt(0) - 96)
  const map: Record<string, string> = {
    '@': '\x00', ' ': '\x00', '2': '\x00', '[': '\x1b', '3': '\x1b', '\\': '\x1c', '4': '\x1c',
    ']': '\x1d', '5': '\x1d', '^': '\x1e', '6': '\x1e', '_': '\x1f', '-': '\x1f', '/': '\x1f', '7': '\x1f', '?': '\x7f', '8': '\x7f',
  }
  return map[ch] ?? null
}

/** Split "C-M-x" into modifiers and the key; "C--" is Ctrl + "-". */
export function splitMods(token: string): { mods: Mods; key: string } {
  const mods: Mods = { ctrl: false, alt: false, shift: false }
  let rest = token
  for (;;) {
    const m = /^(c|ctrl|m|a|alt|meta|s|shift)[-+](.+)$/i.exec(rest)
    if (!m) break
    const word = m[1].toLowerCase()
    if (word === 'c' || word === 'ctrl') mods.ctrl = true
    else if (word === 's' || word === 'shift') mods.shift = true
    else mods.alt = true
    rest = m[2]
  }
  return { mods, key: rest }
}

/** Bytes for one key with modifiers; null when the key is unknown. */
export function encodeKey(key: string, mods: Mods, appCursor: boolean): string | null {
  const lower = key.toLowerCase()
  const num = 1 + (mods.shift ? 1 : 0) + (mods.alt ? 2 : 0) + (mods.ctrl ? 4 : 0)
  if (lower in CURSOR) {
    const f = CURSOR[lower]
    return num > 1 ? `\x1b[1;${num}${f}` : appCursor ? `\x1bO${f}` : `\x1b[${f}`
  }
  if (lower in TILDE) return num > 1 ? `\x1b[${TILDE[lower]};${num}~` : `\x1b[${TILDE[lower]}~`
  if (lower in SS3) return num > 1 ? `\x1b[1;${num}${SS3[lower]}` : `\x1bO${SS3[lower]}`
  if (lower === 'tab' && mods.shift) return '\x1b[Z'
  let base: string | null = null
  if (lower in NAMED) {
    base = NAMED[lower]
    if (mods.ctrl && lower === 'space') base = '\x00'
  } else if ([...key].length === 1) {
    base = mods.shift ? key.toUpperCase() : key
    if (mods.ctrl) {
      const c = ctrlChar(key)
      if (c === null) return null
      base = c
    }
  }
  if (base === null) return null
  return mods.alt ? `\x1b${base}` : base
}

/** Tokens of a sequence: words, or "quoted text" (with \n \t \" escapes). */
export function tokenize(sequence: string): string[] {
  const tokens: string[] = []
  const re = /"((?:[^"\\]|\\.)*)"|(\S+)/g
  let m: RegExpExecArray | null
  while ((m = re.exec(sequence))) tokens.push(m[1] !== undefined ? `"${m[1]}` : m[2])
  return tokens
}

/** Bytes for a whole sequence, or the first token that could not be understood. */
export function encodeSequence(sequence: string, appCursor: boolean): { bytes: string } | { error: string } {
  let out = ''
  const tokens = tokenize(sequence)
  if (!tokens.length) return { error: '按键序列是空的' }
  for (const token of tokens) {
    if (token.startsWith('"')) {
      out += token.slice(1).replace(/\\(.)/g, (_, c: string) => (c === 'n' ? '\r' : c === 't' ? '\t' : c))
      continue
    }
    const { mods, key } = splitMods(token)
    const bytes = encodeKey(key, mods, appCursor)
    if (bytes === null) return { error: `不认识「${token}」` }
    out += bytes
  }
  return { bytes: out }
}
