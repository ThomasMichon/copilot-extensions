"""ProxyCommand classification for a self-contained SSH route."""

from __future__ import annotations

import random
import shlex
import subprocess

import pytest

from ssh_manager.proxy_route import (
    POSIX,
    WINDOWS,
    Opaque,
    SshHop,
    classify,
    lex_posix,
    lex_windows,
    mentions_ssh,
)

_FORCED = ("-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no")
_TRIPLE = "-o ControlMaster=no -o ControlPath=none -o ControlPersist=no"


def _hop(command: str, syntax: str) -> SshHop:
    hop = classify(command, syntax)
    assert isinstance(hop, SshHop)
    return hop


def _forced(command: str, syntax: str) -> str:
    hop = _hop(command, syntax)
    return hop.wrap(hop.rewrite(_FORCED, drop_jumps=True))


def _words(command: str, syntax: str) -> tuple[object, ...]:
    """The command's argument structure, independent of spacing and quoting.

    An argument after the program that itself holds several words (a shell
    wrapper's command string) is compared by its own words in turn.
    """
    lexed = (lex_posix if syntax == POSIX else lex_windows)(command)
    program, *rest = (word.value for word in lexed.words)
    return (program, *(
        _words(value, syntax) if " " in value.strip() else value
        for value in rest
    ))


@pytest.mark.parametrize(("syntax", "command", "forced"), [
    # A quoted ssh program with options before -W, as real profiles write it.
    (
        POSIX, '"ssh" -o BatchMode=yes -o ForwardAgent=no -W 127.0.0.1:22622 jump',
        f'"ssh" {_TRIPLE} -o BatchMode=yes -o ForwardAgent=no -W 127.0.0.1:22622 jump',
    ),
    (POSIX, "ssh -W %h:%p jump", f"ssh {_TRIPLE} -W %h:%p jump"),
    (POSIX, "/usr/bin/ssh -J a,b -W %h:%p jump", f"/usr/bin/ssh {_TRIPLE} -W %h:%p jump"),
    (POSIX, "exec ssh -W %h:%p jump", f"exec ssh {_TRIPLE} -W %h:%p jump"),
    (POSIX, "ssh -W %h:%p jump 2>/dev/null", f"ssh {_TRIPLE} -W %h:%p jump 2>/dev/null"),
    (POSIX, "ssh.exe -l user -W%h:%p jump", f"ssh.exe {_TRIPLE} -l user -W%h:%p jump"),
    (POSIX, 'sh -c "ssh -W %h:%p jump"', f"sh -c 'ssh {_TRIPLE} -W %h:%p jump'"),
    (
        POSIX, "bash -lc 'exec ssh -W %h:%p jump'",
        f"bash -lc 'exec ssh {_TRIPLE} -W %h:%p jump'",
    ),
    (
        WINDOWS, r"C:\Windows\System32\OpenSSH\ssh.exe -W %h:%p jump",
        rf"C:\Windows\System32\OpenSSH\ssh.exe {_TRIPLE} -W %h:%p jump",
    ),
    (
        WINDOWS, r'"C:\Program Files\Git\usr\bin\ssh.exe" -o BatchMode=yes -W %h:%p jump',
        rf'"C:\Program Files\Git\usr\bin\ssh.exe" {_TRIPLE} -o BatchMode=yes -W %h:%p jump',
    ),
    (
        WINDOWS, "ssh.exe -o BatchMode=yes -o ForwardAgent=no -W 127.0.0.1:22622 jump",
        f"ssh.exe {_TRIPLE} -o BatchMode=yes -o ForwardAgent=no -W 127.0.0.1:22622 jump",
    ),
    (WINDOWS, "cmd /c ssh -W %h:%p jump", f"cmd /c ssh {_TRIPLE} -W %h:%p jump"),
    (WINDOWS, 'cmd /c "ssh -W %h:%p jump"', f'cmd /c "ssh {_TRIPLE} -W %h:%p jump"'),
    (
        WINDOWS, "powershell -NoProfile -Command ssh -W %h:%p jump",
        f"powershell -NoProfile -Command ssh {_TRIPLE} -W %h:%p jump",
    ),
    (
        WINDOWS, 'pwsh -nop -c "ssh -W %h:%p jump"',
        f'pwsh -nop -c "ssh {_TRIPLE} -W %h:%p jump"',
    ),
    # Git for Windows' ssh runs its ProxyCommand through sh.
    (WINDOWS, 'sh -c "ssh -W %h:%p jump"', f'sh -c "ssh {_TRIPLE} -W %h:%p jump"'),
])
def test_ssh_hops_are_forced_right_after_their_program(
    syntax: str, command: str, forced: str,
) -> None:
    assert _words(_forced(command, syntax), syntax) == _words(forced, syntax)
    assert _hop(command, syntax).destination == "jump"


@pytest.mark.parametrize(("syntax", "command"), [
    # A provider's exec bridge cannot select an SSH control socket.
    (POSIX, '"/opt/bin/agent-containers" ssh-stdio "sandbox-1"'),
    (POSIX, "cloudflared access ssh --hostname %h"),
    (POSIX, "nc %h %p"),
    (POSIX, "sh -c 'cloudflared access ssh --hostname %h'"),
    (POSIX, "exec nc %h %p"),
    (POSIX, "env FOO=1 nc %h %p"),
    (POSIX, "timeout 5 nc %h %p; true"),
    (POSIX, "ssh-stdio %h"),
    (WINDOWS, r'"C:\Tools\agent-containers.exe" ssh-stdio "sandbox-1"'),
    (WINDOWS, "cloudflared.exe access ssh --hostname %h"),
    (WINDOWS, "cmd /c cloudflared access ssh --hostname %h"),
    (WINDOWS, 'pwsh -c "cloudflared access ssh --hostname %h"'),
    (WINDOWS, r"C:\Program Files\Tools\relay %h %p"),
])
def test_other_programs_are_kept_verbatim(syntax: str, command: str) -> None:
    assert isinstance(classify(command, syntax), Opaque)


@pytest.mark.parametrize(("syntax", "command"), [
    (POSIX, ""),
    (POSIX, "ssh -W %h:%p jump; true"),
    (POSIX, "ssh -W %h:%p $JUMP"),
    (POSIX, "$PROXY -W %h:%p jump"),
    (POSIX, "ssh jump nc %h %p"),
    (POSIX, "ssh jump"),
    (POSIX, "ssh -W %h:%p"),
    (POSIX, "ssh -W"),
    (POSIX, "ssh -AJ hop -W %h:%p jump"),
    (POSIX, "env FOO=1 ssh -W %h:%p jump"),
    (POSIX, "FOO=1 ssh -W %h:%p jump"),
    (POSIX, "sudo ssh -W %h:%p jump"),
    (POSIX, 'sh -c "ssh -W %h:%p jump && ssh other"'),
    (POSIX, "sh -c \"$(echo ssh) -W %h:%p jump\""),
    (POSIX, "ssh -W %h:%p jump >"),
    (POSIX, "ssh -W %h:%p 'jump"),
    (WINDOWS, "cmd /c ssh -W %h:%p jump & echo"),
    (WINDOWS, "powershell -EncodedCommand AAAA"),
    (WINDOWS, "powershell -Command ssh -W %h:%p jump; echo"),
    (WINDOWS, r"C:\Program Files\OpenSSH\ssh -W %h:%p jump"),
    (WINDOWS, '"ssh"-W %h:%p jump'),
    (WINDOWS, "wsl ssh -W %h:%p jump"),
    (WINDOWS, '"ssh -W %h:%p jump'),
])
def test_unforceable_ssh_commands_are_refused(syntax: str, command: str) -> None:
    with pytest.raises(ValueError) as caught:
        classify(command, syntax)
    assert "jump" not in str(caught.value) and "%" not in str(caught.value)


def test_hop_metadata_follows_its_wrapper() -> None:
    hop = _hop("/usr/bin/ssh -J a,b -W %h:%p jump", POSIX)
    assert hop.program == "/usr/bin/ssh" and hop.nested_ok and hop.shell is None
    # Jumps are kept unless the caller replaces them with its own route.
    assert "-J a,b" in hop.rewrite(_FORCED)
    assert _hop("bash -c 'ssh -W %h:%p jump'", POSIX).shell == "bash"
    assert _hop("sh -c \"bash -c 'ssh -W %h:%p jump'\"", POSIX).shell == "bash"
    assert not _hop("cmd /c ssh -W %h:%p jump", WINDOWS).nested_ok
    assert not _hop("powershell -Command ssh -W %h:%p jump", WINDOWS).nested_ok
    # Options are quoted for the syntax, and protected from token expansion.
    route = "ProxyCommand=ssh -W [%h]:%p x"
    assert _hop("ssh -W %h:%p jump", POSIX).rewrite(["-o", route]) == (
        "ssh -o 'ProxyCommand=ssh -W [%%h]:%%p x' -W %h:%p jump"
    )
    assert _hop("ssh -W %h:%p jump", WINDOWS).rewrite(["-o", route]) == (
        'ssh -o "ProxyCommand=ssh -W [%%h]:%%p x" -W %h:%p jump'
    )


def test_mentions_ssh() -> None:
    for text in ("ssh", "SSH.EXE", "/usr/bin/ssh -W", r"C:\x\ssh.exe", "a ssh b"):
        assert mentions_ssh(text)
    for text in ("ssh-stdio", "openssh", "x.ssh", "sshd", "ssh_config"):
        assert not mentions_ssh(text)


def test_posix_lexer_words_and_compounds() -> None:
    lexed = lex_posix("""a 'b c' "d\\"e" f\\ g 2>/dev/null h""")
    assert [word.value for word in lexed.words] == ["a", "b c", 'd"e', "f g", "h"]
    assert not lexed.compound
    assert not lex_posix('a "$HOME"').words[1].literal
    # Redirections are not words, and do not change the program that runs.
    redirected = lex_posix("a <b >c 2>&1")
    assert [word.value for word in redirected.words] == ["a"] and not redirected.compound
    assert not lex_posix("a `b`").words[1].literal
    for text in ("a; b", "a | b", "a && b", "a $(b)", "a <<EOF", "a # c", "a >"):
        assert lex_posix(text).compound


def test_lexers_round_trip_quoted_arguments() -> None:
    rng = random.Random(20261205)
    alphabet = 'ab \t"\\\'$%:;&|<>()'
    for _ in range(2000):
        args = ["".join(rng.choice(alphabet) for _ in range(rng.randrange(6)))
                for _ in range(rng.randrange(1, 5))]
        posix = lex_posix("prog " + shlex.join(args))
        assert [word.value for word in posix.words[1:]] == args
        assert not posix.compound and all(word.literal for word in posix.words)
        windows = lex_windows("prog " + subprocess.list2cmdline(args))
        assert [word.value for word in windows.words[1:]] == args


def test_classification_never_raises_unexpectedly() -> None:
    """Any text is a hop, opaque or ``ValueError``; a forced hop stays a hop."""
    rng = random.Random(20261206)
    pieces = [
        "ssh", "ssh.exe", '"ssh"', "sh", "-c", "bash", "cmd", "/c", "powershell", "-Command",
        "-W", "%h:%p", "jump", "-J", "a,b", "-o", "X=1", " ", " ", " ", "'", '"', "\\", ";",
        "&", "|", "$", "`", ">", "<", "2>", "(", ")", "#", "\n", "-", "--", "exec", "env",
        "nc", "%", "[", "]", ":", "-Wx:1", "^", "!", "-EncodedCommand", r"C:\x y\ssh.exe",
        "\t",
    ]
    templates = [
        "ssh {} -W %h:%p {}", "sh -c 'ssh {} -W %h:%p {}'", 'cmd /c "ssh {} -W %h:%p {}"',
        'powershell -Command "ssh {} -W %h:%p {}"', '"ssh" {} -W %h:%p {}', "{} {}",
    ]
    nested = (*_FORCED, "-o", "ProxyCommand=ssh -W [%h]:%p x")
    hops = 0
    for _ in range(6000):
        def fragment() -> str:
            return "".join(rng.choice(pieces) for _ in range(rng.randrange(5)))

        text = rng.choice(templates).format(fragment(), fragment())
        for syntax in (POSIX, WINDOWS):
            try:
                hop = classify(text, syntax)
            except ValueError:
                continue
            if isinstance(hop, Opaque):
                continue
            hops += 1
            forced = hop.wrap(hop.rewrite(nested if hop.nested_ok else _FORCED, drop_jumps=True))
            again = classify(forced, syntax)
            assert isinstance(again, SshHop), (syntax, text)
            assert again.destination == hop.destination and not again.jump_spans
    assert hops > 500
