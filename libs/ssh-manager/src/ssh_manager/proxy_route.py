"""Classify a ProxyCommand for a self-contained SSH route.

A self-contained client needs exactly one guarantee from its route: no hop may
multiplex over an SSH ControlMaster that :class:`ConnectionManager` can close.
Only an ``ssh`` client can select such a master, so a ProxyCommand is judged by
the program it runs:

* an ``ssh ... -W host:port`` hop -- run directly, or as the whole command of a
  ``sh``/``bash -c``, ``cmd /c`` or ``powershell -Command`` wrapper -- is an
  :class:`SshHop`, which the caller forces off any ControlMaster;
* any other program (``cloudflared``, ``nc``, a provider's exec bridge, or a
  wrapper around one of those) is :class:`Opaque` and kept verbatim, because
  it cannot name a manager-owned control socket. The residual is an opaque
  program that internally runs ``ssh`` with multiplexing of its own; neither
  OpenSSH configuration nor this check can see inside it;
* anything that runs ``ssh`` but is not a single plain hop -- a compound
  command, an ``ssh`` without ``-W`` or with a remote command, a word only a
  shell expansion can resolve -- raises ``ValueError``.

OpenSSH hands a POSIX ProxyCommand to ``$SHELL -c`` (Git for Windows uses its
``sh.exe``), while Win32-OpenSSH starts it directly as a Windows command line;
``syntax`` selects the matching lexer. Messages never echo command text.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import re
import shlex
import subprocess

POSIX = "posix"
WINDOWS = "windows"
_MAX_DEPTH = 4


def _names(*stems: str) -> frozenset[str]:
    return frozenset(name for stem in stems for name in (stem, stem + ".exe"))


_SSH = _names("ssh")
_POSIX_SHELLS = _names("sh", "bash", "dash", "zsh", "ksh", "ash", "mksh")
_CMD = _names("cmd")
_POWERSHELL = _names("powershell", "pwsh")
_LAUNCHERS = _names(
    "env", "command", "nohup", "sudo", "doas", "timeout", "stdbuf", "nice", "setsid",
    "ionice", "chrt", "taskset", "xargs", "busybox", "start", "wsl",
)
_KNOWN = _SSH | _POSIX_SHELLS | _CMD | _POWERSHELL
_MENTIONS_SSH = re.compile(r"(?i)(?<![\w.-])ssh(?:\.exe)?(?![\w.-])")
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_EXE_END = re.compile(r"(?i)\.exe(?=[ \t]|$)")
_VALUE_FLAGS = frozenset("BbcDEeFIiJLlmOopPQRSWw")
_POSIX_BREAK = frozenset(" \t\n;&|()<>")
_CMD_CODE = frozenset("&|<>^()!\n\r")
_POWERSHELL_SAFE = re.compile(r"[A-Za-z0-9._:/\\=+% \t-]*")
_PS_FLAGS = ("noprofile", "nologo", "noninteractive", "noexit", "sta", "mta", "login")
_PS_VALUES = (
    "executionpolicy", "windowstyle", "version", "inputformat", "outputformat",
    "configurationname", "workingdirectory", "psconsolefile", "settingsfile",
    "custompipename",
)
_PS_ALIASES = {
    "nop": "noprofile", "nol": "nologo", "noni": "noninteractive", "ep": "executionpolicy",
    "ex": "executionpolicy", "wd": "workingdirectory", "c": "command", "e": "encodedcommand",
    "ec": "encodedcommand", "en": "encodedcommand", "enc": "encodedcommand",
}


@dataclass(frozen=True)
class Word:
    """One argument and the span of command text that produced it."""

    value: str
    start: int
    end: int
    literal: bool = True


@dataclass(frozen=True)
class Lexed:
    words: tuple[Word, ...]
    compound: bool


@dataclass(frozen=True)
class Opaque:
    """A program that is not ``ssh``; the route keeps it verbatim."""


def _same(script: str) -> str:
    return script


@dataclass(frozen=True)
class SshHop:
    """A plain ``ssh ... -W`` hop and how to rebuild the command around it.

    ``script`` is the hop's own command line in ``syntax``; ``wrap`` puts an
    edited script back into the full ProxyCommand. ``shell`` is the program a
    wrapper runs a POSIX script with (``None`` for the client's own shell).
    """

    script: str
    syntax: str
    program: str
    program_end: int
    destination: str
    jump_spans: tuple[tuple[int, int], ...] = ()
    wrap: Callable[[str], str] = _same
    nested_ok: bool = True
    shell: str | None = None

    def rewrite(self, options: Sequence[str], *, drop_jumps: bool = False) -> str:
        """The script with ``options`` right after its program.

        ``%`` is doubled because the client expands tokens in its ProxyCommand
        before running it. ``drop_jumps`` removes the hop's own ``-J``, which
        OpenSSH refuses to combine with an explicit ProxyCommand.
        """
        inserted = "".join(" " + quote(option, self.syntax) for option in options)
        pieces = [self.script[:self.program_end], inserted]
        position = self.program_end
        for start, end in sorted(self.jump_spans) if drop_jumps else ():
            pieces.append(self.script[position:start])
            position = end
        pieces.append(self.script[position:])
        return "".join(pieces)


def quote(word: str, syntax: str) -> str:
    """``word`` as one argument in ``syntax``, protected from token expansion."""
    quoted = shlex.quote(word) if syntax == POSIX else subprocess.list2cmdline([word])
    return quoted.replace("%", "%%")


def _basename(program: str) -> str:
    return re.split(r"[\\/]", program)[-1].casefold()


def mentions_ssh(text: str) -> bool:
    return _MENTIONS_SSH.search(text) is not None


def lex_posix(text: str) -> Lexed:
    """POSIX ``sh`` words; ``compound`` marks anything beyond one simple command."""
    words: list[Word] = []
    index, size = 0, len(text)
    redirect = False
    while True:
        while index < size and text[index] in " \t":
            index += 1
        if index >= size:
            return Lexed(tuple(words), redirect)
        char = text[index]
        if char in "\n;&|()#":
            return Lexed(tuple(words), True)
        if char in "<>":
            index = _redirect(text, index)
            if index < 0 or redirect:
                return Lexed(tuple(words), True)
            redirect = True
            continue
        start = index
        value: list[str] = []
        literal = True
        while index < size and text[index] not in _POSIX_BREAK:
            char = text[index]
            if char == "'":
                close = text.find("'", index + 1)
                if close < 0:
                    raise ValueError("Unterminated quote in an SSH ProxyCommand")
                value.append(text[index + 1:close])
                index = close + 1
            elif char == '"':
                index, literal = _double_quoted(text, index + 1, value, literal)
            elif char == "\\":
                if index + 1 < size and text[index + 1] != "\n":
                    value.append(text[index + 1])
                elif index + 1 >= size:
                    value.append(char)
                index += 2
            else:
                literal = literal and char not in "$`{"
                value.append(char)
                index += 1
        if index < size and text[index] in "<>" and text[start:index].isdigit():
            continue
        if redirect:
            redirect = False
        else:
            words.append(Word("".join(value), start, index, literal))


def _redirect(text: str, index: int) -> int:
    """Index after a redirection operator, or -1 for a heredoc/substitution."""
    char = text[index]
    index += 1
    follow = text[index:index + 1]
    if follow == "(" or (char == "<" and follow == "<"):
        return -1
    if follow in (("&", ">") if char == "<" else (">", "&", "|")):
        index += 1
    return index


def _double_quoted(
    text: str, index: int, value: list[str], literal: bool,
) -> tuple[int, bool]:
    while index < len(text):
        char = text[index]
        if char == '"':
            return index + 1, literal
        if char == "\\" and index + 1 < len(text) and text[index + 1] in '$`"\\\n':
            if text[index + 1] != "\n":
                value.append(text[index + 1])
            index += 2
            continue
        literal = literal and char not in "$`"
        value.append(char)
        index += 1
    raise ValueError("Unterminated quote in an SSH ProxyCommand")


def lex_windows(text: str) -> Lexed:
    """A Windows command line as Win32-OpenSSH and the C runtime split it."""
    program = _windows_program(text)
    return Lexed((program, *_crt_words(text, program.end)), False)


def _windows_program(text: str) -> Word:
    start = len(text) - len(text.lstrip(" \t"))
    if start >= len(text):
        raise ValueError("Empty SSH ProxyCommand")
    if text[start] == '"':
        close = text.find('"', start + 1)
        if close < 0:
            raise ValueError("Unterminated quote in an SSH ProxyCommand")
        if _glued(text, start):
            raise ValueError("Ambiguous program in an SSH ProxyCommand")
        return Word(text[start + 1:close], start, close + 1)
    exe = _EXE_END.search(text, start)
    if exe is not None:
        return Word(text[start:exe.end()], start, exe.end())
    ends = [match.start() for match in re.finditer(r"[ \t]+", text[start:])]
    ends = [start + end for end in ends] + [len(text)]
    first = Word(text[start:ends[0]], start, ends[0])
    # Windows tries longer space-joined prefixes when the first is missing.
    if _basename(first.value) not in _KNOWN and any(
        _basename(text[start:end]) in _KNOWN for end in ends[1:]
    ):
        raise ValueError("Ambiguous program in an SSH ProxyCommand")
    return first


def _glued(text: str, start: int) -> bool:
    """Whether text runs on from a quoted program without whitespace.

    Windows starts the quoted program but its C runtime reads the program
    word up to the next whitespace, so the arguments are not what they seem.
    """
    close = text.find('"', start + 1)
    return 0 <= close < len(text) - 1 and text[close + 1] not in " \t"


def _crt_words(text: str, index: int) -> list[Word]:
    words: list[Word] = []
    size = len(text)
    while True:
        while index < size and text[index] in " \t":
            index += 1
        if index >= size:
            return words
        start = index
        value: list[str] = []
        quoted = False
        while index < size and (quoted or text[index] not in " \t"):
            char = text[index]
            if char == "\\":
                end = index
                while end < size and text[end] == "\\":
                    end += 1
                count = end - index
                if end < size and text[end] == '"':
                    value.append("\\" * (count // 2))
                    if count % 2:
                        value.append('"')
                        end += 1
                else:
                    value.append("\\" * count)
                index = end
            elif char == '"':
                if quoted and text[index + 1:index + 2] == '"':
                    value.append('"')
                    index += 2
                else:
                    quoted = not quoted
                    index += 1
            else:
                value.append(char)
                index += 1
        words.append(Word("".join(value), start, index))


def classify(text: str, syntax: str, *, depth: int = 0) -> Opaque | SshHop:
    """Classify a ProxyCommand in ``syntax``; ``ValueError`` when unsupported."""
    if depth > _MAX_DEPTH:
        raise ValueError("SSH ProxyCommand wrappers are nested too deeply")
    if syntax == WINDOWS:
        start = len(text) - len(text.lstrip(" \t"))
        if text[start:start + 1] == '"' and _glued(text, start):
            return _loose(text)
    lexed = lex_posix(text) if syntax == POSIX else lex_windows(text)
    words = list(lexed.words)
    if lexed.compound:
        return _loose(text)
    if syntax == POSIX and words and words[0].literal and words[0].value == "exec":
        if len(words) > 1 and words[1].value.startswith("-"):
            return _loose(text)
        words = words[1:]
    if not words or not words[0].value and words[0].literal:
        raise ValueError("Empty SSH ProxyCommand")
    program = words[0]
    if not program.literal:
        raise ValueError("SSH ProxyCommand program is only known to its shell")
    if syntax == POSIX and _ASSIGNMENT.match(program.value):
        return _loose(text)
    name = _basename(program.value)
    if name in _SSH:
        return _hop(text, syntax, words)
    if name in _POSIX_SHELLS:
        return _posix_shell(text, syntax, words, depth)
    if syntax == WINDOWS and name in _CMD:
        return _cmd(text, words, depth)
    if syntax == WINDOWS and name in _POWERSHELL:
        return _powershell(text, words, depth)
    if name in _CMD | _POWERSHELL | _LAUNCHERS:
        return _loose(text)
    return Opaque()


def _loose(text: str) -> Opaque:
    if mentions_ssh(text):
        raise ValueError("SSH ProxyCommand runs ssh in a form that cannot be forced")
    return Opaque()


def _hop(text: str, syntax: str, words: Sequence[Word]) -> SshHop:
    jumps: list[tuple[int, int]] = []
    destination: str | None = None
    forwards = options_done = False
    index = 1
    while index < len(words):
        word = words[index]
        if not word.literal:
            raise ValueError("An SSH proxy hop uses a word only its shell can resolve")
        value = word.value
        if not options_done and value == "--":
            options_done = True
        elif not options_done and len(value) > 1 and value.startswith("-"):
            for position, flag in enumerate(value[1:], 1):
                if flag not in _VALUE_FLAGS:
                    continue
                separate = position == len(value) - 1
                if separate and (index + 1 >= len(words) or not words[index + 1].literal):
                    raise ValueError("An SSH proxy hop option is missing its value")
                if flag == "J":
                    if position != 1:
                        raise ValueError("An SSH proxy hop clusters its -J option")
                    jumps.append((word.start, words[index + 1].end if separate else word.end))
                forwards = forwards or flag == "W"
                index += separate
                break
        elif destination is None:
            destination = value
        else:
            raise ValueError("An SSH proxy hop runs a remote command")
        index += 1
    if destination is None or not forwards:
        raise ValueError("SSH ProxyCommand is not an ssh -W hop")
    return SshHop(
        script=text, syntax=syntax, program=words[0].value, program_end=words[0].end,
        destination=destination, jump_spans=tuple(jumps),
    )


def _posix_shell(text: str, syntax: str, words: Sequence[Word], depth: int) -> Opaque | SshHop:
    index, command_mode = 1, False
    while index < len(words):
        word = words[index]
        if not word.literal:
            return _loose(text)
        value = word.value
        if value in {"--", "-"}:
            index += 1
            break
        if value in {"--rcfile", "--init-file"}:
            index += 2
        elif value.startswith("--"):
            index += 1
        elif len(value) > 1 and value[0] in "-+":
            command_mode = command_mode or (value[0] == "-" and "c" in value)
            index += 1 + sum(flag in "oO" for flag in value[1:])
        else:
            break
    if not command_mode or index >= len(words) or not words[index].literal:
        return _loose(text)
    script = words[index]
    inner = classify(script.value, POSIX, depth=depth + 1)
    if isinstance(inner, Opaque):
        return inner

    def wrap(new: str) -> str:
        rebuilt = inner.wrap(new)
        requoted = (
            shlex.quote(rebuilt) if syntax == POSIX else subprocess.list2cmdline([rebuilt])
        )
        return text[:script.start] + requoted + text[script.end:]

    return replace(
        inner, wrap=wrap, shell=inner.shell if inner.shell is not None else words[0].value,
    )


def _splice(text: str, start: int, end: int, inner: SshHop) -> SshHop:
    def wrap(new: str) -> str:
        return text[:start] + inner.wrap(new) + text[end:]

    return replace(inner, wrap=wrap, nested_ok=False)


def _cmd(text: str, words: Sequence[Word], depth: int) -> Opaque | SshHop:
    index = 1
    while index < len(words) and words[index].value.casefold() not in {"/c", "/k"}:
        if not words[index].value.startswith("/"):
            return _loose(text)
        index += 1
    if index >= len(words) - 1:
        return _loose(text)
    start, end = words[index + 1].start, len(text.rstrip(" \t"))
    if text.count('"', start, end) == 2 and text[start] == '"' and text[end - 1] == '"':
        start, end = start + 1, end - 1
    script = text[start:end]
    if any(char in _CMD_CODE for char in script) or "%%" in script:
        return _loose(text)
    inner = classify(script, WINDOWS, depth=depth + 1)
    return inner if isinstance(inner, Opaque) else _splice(text, start, end, inner)


def _powershell_option(word: str) -> str | None:
    if not word.startswith(("-", "/")) or len(word) < 2:
        return None
    name = word[1:].casefold()
    if name in _PS_ALIASES:
        return _PS_ALIASES[name]
    found = [
        option for option in (*_PS_FLAGS, *_PS_VALUES, "command", "encodedcommand", "file")
        if option.startswith(name)
    ]
    return found[0] if len(found) == 1 else None


def _powershell(text: str, words: Sequence[Word], depth: int) -> Opaque | SshHop:
    index = 1
    while index < len(words):
        option = _powershell_option(words[index].value)
        if option == "encodedcommand":
            raise ValueError("SSH ProxyCommand hides its program in an encoded command")
        if option == "command":
            break
        if option in _PS_FLAGS:
            index += 1
        elif option in _PS_VALUES:
            index += 2
        else:
            return _loose(text)
    rest = words[index + 1:]
    if not rest:
        return _loose(text)
    if len(rest) == 1:
        script, start, end = rest[0].value, rest[0].start, rest[0].end
    elif any(any(char in " \t" for char in word.value) for word in rest):
        return _loose(text)
    else:
        script = " ".join(word.value for word in rest)
        start, end = rest[0].start, rest[-1].end
    if _POWERSHELL_SAFE.fullmatch(script) is None or "%%" in script:
        return _loose(text)
    inner = classify(script, WINDOWS, depth=depth + 1)
    if isinstance(inner, Opaque):
        return inner
    hop = _splice(text, start, end, inner)
    if len(rest) == 1:
        def wrap(new: str) -> str:
            return text[:start] + subprocess.list2cmdline([inner.wrap(new)]) + text[end:]

        hop = replace(hop, wrap=wrap)
    return hop
