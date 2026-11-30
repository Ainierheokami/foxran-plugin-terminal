"""Knowing when a shell command has finished.

Right after a shell opens, a prompt hook is installed that prints an OSC 133 "command done"
mark (``ESC ] 133 ; D ; <exit code> BEL``) before every prompt: invisible on screen, and
foxterm reads the exit code from it. The prompt line itself is also remembered as a regex, as
the fallback when the mark does not get through (old Windows consoles may drop unknown OSC).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

from . import service

# 前导空格：HISTCONTROL=ignorespace 时不进历史；clear 把这行从画面和滚动历史里抹掉
BASH_HOOK = (" __fx_done(){ printf '\\033]133;D;%s\\007' \"$1\"; };"
             " PROMPT_COMMAND=\"__fx_done \\$?${PROMPT_COMMAND:+;$PROMPT_COMMAND}\"; clear\n")
ZSH_HOOK = (" __fx_done(){ printf '\\033]133;D;%s\\007' $? }; precmd_functions=(__fx_done $precmd_functions); clear\n")
POWERSHELL_HOOK = (" $global:__fxPrompt = $function:prompt; function global:prompt {"
                   " $c = if ($?) { 0 } elseif ($LASTEXITCODE) { $LASTEXITCODE } else { 1 };"
                   " [Console]::Write([char]27 + \"]133;D;$c\" + [char]7); & $global:__fxPrompt }; Clear-Host\n")


def shell_family(argv0: str) -> str:
    name = re.split(r"[\\/]", argv0.strip())[-1].lower()
    name = name[:-4] if name.endswith(".exe") else name
    if name in ("bash", "sh"):
        return "bash"
    if name == "zsh":
        return "zsh"
    if name in ("powershell", "pwsh"):
        return "powershell"
    return ""


def prompt_regex(line: str) -> str:
    """A regex matching this prompt line even after ``cd`` changes the path in it."""
    text = line.rstrip()
    if not text or len(text) > 200:
        return ""
    if text.startswith("PS ") and text.endswith(">"):
        return r"^PS .*>\s*$"
    if ":" in text:
        head = text[: text.index(":") + 1]
        return "^" + re.escape(head) + ".*" + re.escape(text[-1]) + r"\s*$"
    return "^" + re.escape(text) + r"\s*$"


async def install(terminal_id: str, family: str, idle_ms: int) -> Dict[str, Any]:
    """Install the hook, learn the prompt; returns the meta fields to store and the last screen."""
    hook = {"bash": BASH_HOOK, "zsh": ZSH_HOOK, "powershell": POWERSHELL_HOOK}.get(family)
    fields: Dict[str, Any] = {"shell_family": family or None}
    screen: Optional[Dict[str, Any]] = None
    if hook:
        screen = await service.request("POST", f"/sessions/{terminal_id}/input", timeout=30, json={
            "items": [{"text": hook}],
            "wait": {"idle_ms": max(idle_ms, 800), "timeout_ms": 15000, "history": 0},
        })
    else:
        screen = await service.request("GET", f"/sessions/{terminal_id}/screen")
    lines = screen.get("lines") or []
    row = int((screen.get("cursor") or {}).get("row", -1))
    if 0 <= row < len(lines) and not screen.get("alt_screen"):
        fields["prompt_regex"] = prompt_regex(lines[row]) or None
    return {"meta": fields, "screen": screen}


def at_prompt(meta: Dict[str, Any], screen: Dict[str, Any]) -> bool:
    """The shell is idle at its prompt (no command running)."""
    pattern = meta.get("prompt_regex")
    if not pattern or screen.get("alt_screen"):
        return False
    lines = screen.get("lines") or []
    row = int((screen.get("cursor") or {}).get("row", -1))
    return 0 <= row < len(lines) and re.search(pattern, lines[row]) is not None
