"""Exact legacy command ownership; see docs/install-contract.md."""

from __future__ import annotations

import json
from hashlib import sha256
import re
import shlex
import stat
from pathlib import Path


_PRODUCTS = (
    "agent-bridge", "agent-dispatch", "agent-vault", "budget-guidance",
    "agent-mcp", "agent-logger", "agent-codespaces", "agent-ssh",
    "agent-pull-requests", "agent-machines", "agent-containers", "agent-worktrees",
)
_INIT = {"agent-mcp", "agent-machines", "agent-containers"}
_STANDALONE_CMD = {"agent-mcp", "agent-machines"}
_SIMPLE = {"agent-vault", "agent-ssh", "agent-pull-requests"}
_DEFAULT_ONLY = {
    "agent-bridge", "agent-dispatch", "budget-guidance", "agent-mcp",
    "agent-logger", "agent-machines", "agent-worktrees",
}
_AUXILIARY = (
    "session-sync", "collate-session", "read-session-digest",
    "prepare-session-log", "ramp-up-session",
)


# Full normalized predecessor bodies from bea4d7bb70c2ec727b2f38caeff9ec84eaca26c2
# are retained in tools/fixtures/logger-pre-queue, not duplicated in each installer.
_LOGGER_PRE_QUEUE = {
    "agent-logger.ps1": "d86261013082702036c623e9cd83c2ec4e088d733fd900abfd893ab8641d7bbf",
    "session-sync.ps1": "83929b12a048f2296a10160d11f2232fc50b0e9ca4c64cbdca9a0d99a9c3ab30",
    "collate-session.ps1": "3c548b445ffd4bdfcef3bb0f7aa87b9fec429085a49c498c38763803064d0b46",
    "read-session-digest.ps1": "5358a6040524ce99357df46b50e4715e6db87daa0ee93f6af7234178ea0c0aad",
    "prepare-session-log.ps1": "d52a7877ac7496f912eca9f9a940c67312fff23c3f3642bb5eb5ea8ecc8ffd7e",
    "ramp-up-session.ps1": "8dcbf3310edf26c18fab259e42db491a4955105ff29a609c337859b7eaffa52a",
}


def _read(path: Path) -> str:
    try:
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        if not stat.S_ISREG(info.st_mode) or attributes & 0x400:
            raise ValueError(f"Command template is not an ordinary file: {path}")
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"Cannot read trusted command template {path}: {exc}") from exc


def _one(matches: list[str], label: str) -> str:
    if len(matches) != 1:
        raise RuntimeError(f"Expected one {label}; found {len(matches)}")
    return matches[0]


def _function(source: str, name: str, ps: bool = False) -> str:
    opening = rf"function {re.escape(name)} \{{" if ps else rf"{re.escape(name)}\(\) \{{"
    starts = list(re.finditer(rf"(?m)^{opening}\n", source))
    if len(starts) != 1:
        raise RuntimeError(f"Expected one native writer {name}; found {len(starts)}")
    lines = source[starts[0].end():].splitlines(keepends=True)
    body: list[str] = []
    delimiter = None
    for line in lines:
        if delimiter is not None:
            body.append(line)
            if (ps and line.startswith(delimiter)) or line.rstrip("\n") == delimiter:
                delimiter = None
            continue
        if line.rstrip("\n") == "}":
            return "".join(body)
        body.append(line)
        if ps:
            match = re.search(r"= @(['\"])\s*$", line.rstrip("\n"))
            if match:
                delimiter = match[1] + "@"
        else:
            match = re.search(r"<<\s*'?([A-Za-z_][A-Za-z_0-9]*)'?", line)
            if match:
                delimiter = match[1]
    raise RuntimeError(f"Unterminated native writer {name}")


def _ps(source: str, variable: str) -> tuple[str, bool]:
    matches = re.findall(
        rf"(?m)^\s*\${re.escape(variable)} = @(['\"])\n", source,
    )
    if len(matches) != 1:
        raise RuntimeError(f"Expected one PowerShell template ${variable}; found {len(matches)}")
    quote = matches[0]
    body = _one(re.findall(
        rf"(?ms)^\s*\${re.escape(variable)} = @{quote}\n(.*?)^{quote}@",
        source,
    ), f"PowerShell body ${variable}")
    if not body.endswith("\n"):
        raise RuntimeError(f"Unterminated PowerShell template ${variable}")
    return body[:-1], quote == '"'


def _heredocs(source: str, delimiter: str) -> list[str]:
    """Extract only complete here-docs with the specified declared delimiter."""
    pattern = (
        rf"(?m)^[^\n]*<<\s*(?:'{re.escape(delimiter)}'|{re.escape(delimiter)})"
        rf"(?:[ \t]*(?:\|\| return 1)?)?[ \t]*\n"
    )
    bodies = []
    for match in re.finditer(pattern, source):
        end = re.search(rf"(?m)^{re.escape(delimiter)}$", source[match.end():])
        if end is None:
            raise RuntimeError(f"Unterminated Bash template {delimiter}")
        bodies.append(source[match.end():match.end() + end.start()])
    return bodies


def _sh(source: str, delimiter: str) -> str:
    return _one(_heredocs(source, delimiter), f"Bash body {delimiter}")


def _expand(body: str, values: dict[str, str], ps: bool = False) -> str:
    """Interpret only native here-string escapes and explicitly declared variables."""
    result = []
    i = 0
    escape = "`" if ps else "\\"
    while i < len(body):
        char = body[i]
        if char == escape and i + 1 < len(body):
            following = body[i + 1]
            escapes = {'n': "\n", 'r': "\r", 't': "\t"} if ps else {}
            if ps or following in "$`\\\n":
                result.append(escapes.get(following, following) if following != "\n" else "")
                i += 2
                continue
        if char == "$":
            match = re.match(r"\$([A-Za-z_][A-Za-z_0-9]*)", body[i:])
            if match is None or match[1] not in values:
                raise RuntimeError(f"Unsupported native template substitution near {body[i:i + 40]!r}")
            result.append(values[match[1]])
            i += len(match[0])
            continue
        result.append(char)
        i += 1
    return "".join(result)


def _render_ps(source: str, variable: str, values: dict[str, str] | None = None) -> str:
    body, expandable = _ps(source, variable)
    if expandable:
        return _expand(body, values or {}, ps=True)
    for old, new in (values or {}).items():
        if old not in body:
            raise RuntimeError(f"Missing declared PowerShell placeholder {old!r} in ${variable}")
        body = body.replace(old, new)
    return body


def _printf(source: str, values: tuple[str, ...]) -> str:
    fmt = _one(re.findall(
        r"(?m)^\s*printf '(#!/usr/bin/env bash(?:[^'\\]|\\.)*)'", source,
    ), "Bash command prefix printf")
    # These writers declare only literal text, newlines, and %q/%s.
    fmt = fmt.replace(r"\n", "\n")
    slots = re.findall(r"%[qs]", fmt)
    if len(slots) != len(values) or "\\" in fmt:
        raise RuntimeError("Unsupported Bash command prefix format")
    iterator = iter(values)
    return re.sub(r"%[qs]", lambda match: (
        _bash_quote(next(iterator)) if match[0] == "%q" else next(iterator)
    ), fmt)


def _bash_quote(value: str) -> str:
    """Bash printf %q for printable paths, including native Windows separators."""
    if not value:
        return "''"
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Command binding paths must not contain control characters")
    special = " !\"#$&'()*;<>?[\\]^`{|}~"
    return "".join("\\" + char if char in special else char for char in value)


def _shell_paths(path: Path) -> tuple[str, ...]:
    values = [str(path), path.as_posix()]
    # Git Bash's cygpath -u canonicalization of a native drive-qualified path.
    if len(path.drive) == 2 and path.drive[1] == ":":
        values.append("/" + path.drive[0].lower() + path.as_posix()[2:])
    return tuple(dict.fromkeys(values))


def _shell_literal(value: str, style: str = "ssh") -> str:
    quote = "'\\''" if style == "ssh" else "'\"'\"'"
    return "'" + value.replace("'", quote) + "'"


def _ps_array(source: str, values: dict[str, str] | None = None) -> str:
    body = _one(re.findall(
        r'(?ms)^\s*\$stubContent = @\(\n(.*?)^\s*\) -join "`n"', source,
    ), "PowerShell Bash array")
    lines = []
    for line in body.splitlines():
        line = line.strip()
        if line.endswith(","):
            line = line[:-1]
        if len(line) < 2 or line[0] not in "'\"" or line[-1] != line[0]:
            raise RuntimeError("Unsupported PowerShell Bash array element")
        lines.append(
            line[1:-1].replace("''", "'") if line[0] == "'"
            else _expand(line[1:-1], values or {}, ps=True)
        )
    return "\n".join(lines)


def _native(payload: Path, product: str, ext: str) -> str:
    return _read(payload / "scripts" / (("init" if product in _INIT else "install") + "." + ext))


def _engine(payload: Path, ext: str) -> str:
    local = payload / "scripts" / ("installer-engine." + ext)
    if local.exists() or local.is_symlink():
        return _read(local)
    # The source checkout's own canonical shared library, never a sibling plugin.
    canonical = payload.parent.parent / "libs" / "installer-engine" / local.name
    return _read(canonical)


def _simple_dispatchers(source: str) -> tuple[list[str], str | None]:
    bodies: dict[str, list[str]] = {"cold_dispatch": [], "early_dispatch": []}

    def capture(match: re.Match[str]) -> str:
        bodies[match[2]].append(match[3])
        return match[1] + match[2] + "=DISPATCH"

    structure = re.sub(
        r"""(?ms)^([ \t]*)(cold_dispatch|early_dispatch)="\$\(cat <<'DISPATCH'\n(.*?)^DISPATCH\n\)" \|\| return 1$""",
        capture, source,
    )
    cold, early = bodies["cold_dispatch"], bodies["early_dispatch"]
    if len(cold) != 3 or len(early) > 1 or len(_heredocs(source, "DISPATCH")) != len(cold) + len(early):
        raise RuntimeError("Expected three assigned cold dispatchers and at most one Vault early dispatcher")
    expected = '    if [[ "$command_name" == agent-vault ]]; then\n'
    if early:
        expected += "        early_dispatch=DISPATCH\n"
    expected += "        cold_dispatch=DISPATCH\n"
    for product in ("agent-ssh", "agent-pull-requests"):
        expected += f'    elif [[ "$command_name" == {product} ]]; then\n        cold_dispatch=DISPATCH\n'
    expected += "    fi\n"
    if structure.count(expected) != 1:
        raise RuntimeError("Simple-writer dispatcher product assignments changed")
    for variable, count in (("cold_dispatch", 3), ("early_dispatch", len(early))):
        declarations = re.findall(rf'(?m)^    local {variable}=""$', structure)
        assignments = re.findall(rf"(?m)^[ \t]*{variable}=", structure)
        if len(declarations) != bool(count) or len(assignments) != count:
            raise RuntimeError(f"Simple-writer dispatcher declaration changed: {variable}")
    stub = _sh(source, "EOF")
    if len(re.findall(r"(?m)^\$cold_dispatch$", stub)) != 1 or (
        len(re.findall(r"(?m)^\$early_dispatch$", stub)) != bool(early)
    ):
        raise RuntimeError("Simple-writer dispatcher substitutions changed")
    return cold, early[0].removesuffix("\n") if early else None


def _simple_ps_dispatchers(source: str) -> tuple[list[str], str | None]:
    bodies: dict[str, list[str]] = {"coldDispatcher": [], "earlyDispatcher": []}

    def capture(match: re.Match[str]) -> str:
        bodies[match[2]].append(match[3])
        return match[1] + "$" + match[2] + " = DISPATCH"

    structure = re.sub(
        r"(?ms)^([ \t]*)\$(coldDispatcher|earlyDispatcher) = @'\n(.*?)^'@$",
        capture, source,
    )
    cold, early = bodies["coldDispatcher"], bodies["earlyDispatcher"]
    if len(cold) != 3 or len(early) > 1:
        raise RuntimeError("Expected three assigned PowerShell cold dispatchers and at most one Vault early dispatcher")
    expected = "    if ($CommandName -ceq 'agent-vault') {\n"
    if early:
        expected += "        $earlyDispatcher = DISPATCH\n"
    expected += "        $coldDispatcher = DISPATCH\n"
    for product in ("agent-ssh", "agent-pull-requests"):
        expected += f"    }} elseif ($CommandName -ceq '{product}') {{\n        $coldDispatcher = DISPATCH\n"
    expected += "    }\n"
    if structure.count(expected) != 1:
        raise RuntimeError("PowerShell simple-writer dispatcher product assignments changed")
    for variable, count in (("coldDispatcher", 3), ("earlyDispatcher", len(early))):
        declarations = re.findall(rf"(?m)^    \${variable} = ''$", structure)
        assignments = re.findall(rf"(?m)^[ \t]*\${variable} = ", structure)
        if len(declarations) != bool(count) or len(assignments) != count + bool(count):
            raise RuntimeError(f"PowerShell simple-writer dispatcher declaration changed: {variable}")
    stub, _expandable = _ps(source, "ps1Content")
    if len(re.findall(r"(?m)^\$coldDispatcher$", stub)) != 1 or (
        len(re.findall(r"(?m)^\$earlyDispatcher$", stub)) != bool(early)
    ):
        raise RuntimeError("PowerShell simple-writer dispatcher substitutions changed")
    return cold, early[0].removesuffix("\n") if early else None


def _simple(payload: Path, root: Path, product: str, module: str) -> dict[str, tuple[str, ...]]:
    sh_install = _native(payload, product, "sh")
    ps_install = _native(payload, product, "ps1")
    no_provision = product.replace("-", "_").upper() + "_NO_SELFPROVISION"
    # Admission metadata is checked against the actual calls, not inferred from
    # a matching executable substring in an operator's command.
    calls = re.findall(
        r"(?m)^[ \t]*write_simple_binstub \\\n((?:[^\n]*\\\n)*[^\n]*)", sh_install,
    )
    if not calls:
        raise RuntimeError(f"Missing declared Bash simple-writer call for {product}")
    expected = [
        product, module, "$INSTALL_DIR", "$LOCAL_BIN", "$INSTALL_DIR/bin",
        "scripts/install.sh", no_provision,
    ]
    for call in calls:
        try:
            arguments = shlex.split(call.replace("\\\n", ""))
        except ValueError as exc:
            raise RuntimeError(f"Malformed Bash simple-writer call for {product}") from exc
        if arguments[:7] != expected:
            raise RuntimeError(f"Unsupported Bash simple-writer arguments for {product}")
    calls = re.findall(
        r"(?m)^[ \t]*Write-SimpleBinstub `\n((?:[^\n]*`\n)*[^\n]*)", ps_install,
    )
    if not calls:
        raise RuntimeError(f"Missing declared PowerShell simple-writer call for {product}")
    expected_ps = {
        "CommandName": "'" + product + "'", "ModuleName": "'" + module + "'",
        "RuntimeRoot": "$InstallDir", "LocalBin": "$LocalBin",
        "InstallBinDir": "(Join-Path $InstallDir 'bin')",
        "SnapshotInstallerPath": r"'scripts\install.ps1'",
        "NoSelfProvisionEnv": "'" + no_provision + "'",
    }
    for call in calls:
        for parameter, value in expected_ps.items():
            if not re.search(
                rf"(?m)^[ \t]*-{parameter} {re.escape(value)}(?:[ \t]*`)?[ \t]*$",
                call,
            ):
                raise RuntimeError(f"Unsupported PowerShell simple-writer parameter {parameter} for {product}")
    sh = _function(_engine(payload, "sh"), "write_simple_binstub")
    ps = _function(_engine(payload, "ps1"), "Write-SimpleBinstub", True)
    branch = ("agent-vault", "agent-ssh", "agent-pull-requests").index(product)
    cold_sh, early_sh = _simple_dispatchers(sh)
    cold_ps, early_ps = _simple_ps_dispatchers(ps)
    if len(cold_sh) != 3 or len(cold_ps) != 3:
        raise RuntimeError("Expected three declared simple-writer cold dispatchers")
    shell_values = {
        "command_name": product, "module_name": module,
        "snapshot_installer_literal": "scripts/install.sh",
        "no_self_provision_env": no_provision,
        "cold_dispatch": cold_sh[branch].removesuffix("\n"),
    }
    if early_sh is not None:
        shell_values["early_dispatch"] = early_sh if product == "agent-vault" else ""
    shell_bodies = tuple(_expand(_sh(sh, "EOF"), {
        **shell_values, "runtime_root_literal": _bash_quote(path),
    }) for path in _shell_paths(root))
    values = {
        "runtimeRootLiteral": str(root).replace("'", "''"),
        "snapshotInstallerLiteral": r"scripts\install.ps1",
        "moduleLiteral": module, "commandLiteral": product,
        "NoSelfProvisionEnv": no_provision, "CommandName": product,
        "coldDispatcher": cold_ps[branch].removesuffix("\n"),
    }
    if early_ps is not None:
        values["earlyDispatcher"] = early_ps if product == "agent-vault" else ""
    result = {
        product: shell_bodies,
        product + ".ps1": (_render_ps(ps, "ps1Content", values),),
        product + ".cmd": (_render_ps(ps, "cmdContent", values),),
    }
    # Predecessors before footprint-follow and ready-runtime Vault home propagation.
    _append_predecessors(result, (
        (
            product,
            '        if [ -n "$AGENT_RT_PY" ] && [ "$_name" = agent-vault ]; then\n'
            '            export AGENT_RT_ROOT="${AGENT_RT_ROOT:-$_root}"\n'
            '            export AGENT_VAULT_HOME="$AGENT_RT_ROOT"\n'
            '        fi\n',
            "",
        ),
        (
            product + ".ps1",
            "    if (Test-Path -LiteralPath $_resolver) {\n"
            "        $env:AGENT_RT_ROOT = $_root\n"
            "        . $_resolver -TraceMode $TraceMode\n"
            f"        if ($AgentRtPy -and $env:AGENT_RT_ROOT -and ('{product}' -ceq 'agent-vault')) {{\n"
            "            $env:AGENT_VAULT_HOME = $env:AGENT_RT_ROOT\n"
            "        }\n"
            "    }\n",
            "    if (Test-Path -LiteralPath $_resolver) { $env:AGENT_RT_ROOT = $_root; . $_resolver -TraceMode $TraceMode }\n",
        ),
        (product, 'if [ "$_name" = agent-vault ]; then export AGENT_VAULT_HOME="$_root"; fi\n', ""),
        (
            product + ".ps1",
            f"if ('{product}' -ceq 'agent-vault') {{ $env:AGENT_VAULT_HOME = $_root }}\n",
            "",
        ),
    ))
    if product == "agent-ssh":
        writer = _function(ps_install, "Write-Binstubs", True)
        result[product] += tuple(_ps_array(writer, {
            "installDirShellLiteral": _shell_literal(path),
        }) for path in _shell_paths(root))
    return result


def _templates(payload: Path, root: Path, product: str, *,
               publisher_root: Path | None = None,
               home: Path | None = None) -> dict[str, tuple[str, ...]]:
    module = product.replace("-", "_")
    if product in _SIMPLE:
        return _simple(payload, root, product, module)
    if product == "agent-worktrees":
        # Both native installers copy these exact payload-owned files.
        commands: dict[str, tuple[str, ...]] = {name: (_read(payload / "bin" / name),) for name in (
            product, product + ".ps1", product + ".cmd",
            "agent-worktrees-update-entry.sh", "agent-worktrees-update-entry.ps1",
        )}
        commands["agent-worktrees-update-json.awk"] = (
            _read(payload / "scripts" / "installation-context" / "json-query.awk"),
        )
        return commands
    sh = _native(payload, product, "sh")
    ps = _native(payload, product, "ps1")
    sh_name = "deploy_binstub"
    ps_name = "Deploy-SelfProvisioningBinstub"
    if product == "agent-bridge":
        ps_name = "Write-Binstubs"
    sh = _function(sh, sh_name)
    ps = _function(ps, ps_name, True)
    root_ps = str(root).replace("'", "''")
    publisher = publisher_root or payload
    payload_ps = str(publisher).replace("'", "''")
    if product == "agent-bridge":
        bash = tuple(_printf(sh, (r, p, qualified)) + _sh(sh, "STUB")
                     for r in _shell_paths(root) for p in _shell_paths(publisher)
                     for qualified in ("", "1"))
        power = tuple(_render_ps(ps, "ps1", {
            "__ROOT__": root_ps, "__SOURCE__": payload_ps,
            "__QUALIFIED_SOURCE__": qualified,
        }) for qualified in ("$false", "$true"))
        cmd = _render_ps(ps, "cmd", {
            "__PS1__": str((home or Path.home()) / ".local" / "bin" / (product + ".ps1")),
        })
    elif product == "agent-dispatch":
        bash = tuple(_printf(sh, (p, r + "/bin/runtime-gate.sh")) + _sh(sh, "STUBEOF")
                     for r in _shell_paths(root) for p in _shell_paths(publisher))
        power = (_render_ps(ps, "ps1Content", {
            "@INSTALL_DIR@": root_ps, "@PAYLOAD_ROOT@": payload_ps,
        }),)
        cmd = _render_ps(ps, "stubContent")
    elif product == "agent-codespaces":
        bash = tuple(_printf(sh, (_bash_quote(r),)) + _sh(sh, "STUB")
                     for r in _shell_paths(root))
        power = (_render_ps(ps, "ps1Content", {"__RUNTIME_ROOT__": root_ps}),)
        cmd = _render_ps(ps, "stubContent")
    elif product == "agent-containers":
        bash = tuple(_printf(sh, (r, p, "", mode)) + _sh(sh, "STUBEOF")
                     for r in _shell_paths(root) for p in _shell_paths(publisher)
                     for mode in ("legacy", "unknown"))
        bash += tuple(_render_ps(ps, "stubContent", {
            "__ROOT__": _shell_literal(r, "containers"),
            "__SOURCE__": _shell_literal(p, "containers"),
            "__CONTEXT__": "''", "__MODE__": mode,
        }) for r in _shell_paths(root) for p in _shell_paths(publisher)
            for mode in ("legacy", "unknown"))
        power = tuple(_render_ps(ps, "ps1Content", {
            "__ROOT__": root_ps, "__SOURCE__": payload_ps,
            "__CONTEXT__": "", "__MODE__": mode,
        }) for mode in ("legacy", "unknown"))
        cmd = _render_ps(ps, "cmdContent")
    else:
        bash = (_sh(sh, "STUBEOF"),)
        if product == "budget-guidance":
            bash += (_ps_array(ps),)
        else:
            bash += (_render_ps(ps, "stubContent"),)
        if product in _STANDALONE_CMD:
            return {product: bash, product + ".cmd": (_render_ps(ps, "cmdContent"),)}
        power = (_render_ps(ps, "ps1Content"),)
        cmd = _render_ps(ps, "cmdContent")
    result = {product: bash, product + ".ps1": power, product + ".cmd": (cmd,)}
    if product == "agent-dispatch":
        board = product + "-board"
        result[board] = tuple(body.replace(
            "AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch\n",
            "AGENT_DISPATCH_COMMAND_MODULE=agent_dispatch.board_cli\n",
        ) for body in bash)
        result[board + ".ps1"] = tuple(body.replace(
            "AGENT_DISPATCH_COMMAND_MODULE = 'agent_dispatch'",
            "AGENT_DISPATCH_COMMAND_MODULE = 'agent_dispatch.board_cli'",
        ) for body in power)
        result[board + ".cmd"] = (cmd.replace(
            "%~dp0agent-dispatch.ps1", "%~dp0agent-dispatch-board.ps1",
        ),)
    if product == "agent-logger":
        install_sh = _native(payload, product, "sh")
        install_ps = _native(payload, product, "ps1")
        expected_names = "@(" + ", ".join(
            "'" + name + "'" for name in (_AUXILIARY[0], product, *_AUXILIARY[1:])
        ) + ")"
        if "$BinstubNames = " + expected_names not in install_ps:
            raise RuntimeError("Logger auxiliary command declaration changed")
        auxiliary_sh = _function(install_sh, "deploy_auxiliary_compatibility_binstubs")
        auxiliary_ps = _function(install_ps, "Deploy-AuxiliaryCompatibilityBinstubs", True)
        for name in _AUXILIARY:
            result[name] = (_sh(auxiliary_sh, "STUBEOF"),)
            result[name + ".ps1"] = (_render_ps(auxiliary_ps, "ps1Content", {"__COMMAND__": name}),)
            result[name + ".cmd"] = (_render_ps(auxiliary_ps, "cmdContent", {"__COMMAND__": name}),)
    _add_pre_footprint_follow_variants(product, result)
    return result


def _append_predecessors(
    result: dict[str, tuple[str, ...]], replacements: tuple[tuple[str, str, str], ...],
) -> None:
    for name, current, previous in replacements:
        if name in result:
            result[name] += tuple(
                body.replace(current, previous, 1) for body in result[name] if body.count(current) == 1
            )


def _root_predecessors(product: str) -> tuple[tuple[str, str, str], ...]:
    bridge = product == "agent-bridge"
    prefix, keys = (
        ("AGENT_BRIDGE_", ("INSTALL_DIR", "CONFIG_DIR")) if bridge
        else ("AGENT_CONTAINERS_", ("HOME", "STATE_DIR"))
    )
    pad = " " * 16
    shell = "".join(f'{pad}export {prefix}{key}="$_root"\n' for key in keys)
    power = "".join(f"{pad}$env:{prefix}{key} = $_root\n" for key in keys)
    if bridge:
        shell += f'{pad}export {prefix}CONNECT_LOG="$_root/logs/connect.log"\n'
        power += f"{pad}$env:{prefix}CONNECT_LOG = Join-Path $_root 'logs\\connect.log'\n"
    return (
        (product, pad + '_app_root="${AGENT_RT_ROOT:-$_root}"\n' + shell.replace("$_root", "$_app_root"), shell),
        (product + ".ps1", pad + "$_appRoot = if ($env:AGENT_RT_ROOT) { $env:AGENT_RT_ROOT } else { $_root }\n"
         + power.replace("$_root", "$_appRoot"), power),
    )


def _add_pre_footprint_follow_variants(product: str, result: dict[str, tuple[str, ...]]) -> None:
    """Retain exact pre-#16686 binstub predecessors for in-place legacy upgrades."""
    if product in {"agent-bridge", "agent-containers"}:
        _append_predecessors(result, _root_predecessors(product))
        return
    replacements = {
        "agent-codespaces": (
            (
                "agent-codespaces.ps1",
                "    if ($AgentRtPy -and $env:AGENT_RT_ROOT) {\n"
                "        $env:AGENT_CODESPACES_HOME = $env:AGENT_RT_ROOT\n"
                "    }\n",
                "",
            ),
        ),
        "agent-logger": (
            (
                "agent-logger",
                '        if [ -n "$AGENT_RT_PY" ]; then\n'
                '            export AGENT_RT_ROOT="${AGENT_RT_ROOT:-$_root}"\n'
                '            export AGENT_LOGGER_HOME="$AGENT_RT_ROOT"\n'
                '        fi\n',
                "",
            ),
            (
                "agent-logger",
                'if [ -n "$AGENT_RT_PY" ]; then\n'
                '    export AGENT_RT_ROOT="${AGENT_RT_ROOT:-$_root}"\n'
                '    export AGENT_LOGGER_HOME="$AGENT_RT_ROOT"\n'
                '    exec "$AGENT_RT_PY" -m agent_logger "$@"\n'
                'fi\n',
                '[ -n "$AGENT_RT_PY" ] && exec "$AGENT_RT_PY" -m agent_logger "$@"\n',
            ),
            (
                "agent-logger.ps1",
                "    if ($AgentRtPy -and $env:AGENT_RT_ROOT) {\n"
                "        $env:AGENT_LOGGER_HOME = $env:AGENT_RT_ROOT\n"
                "    }\n",
                "",
            ),
        ),
    }
    _append_predecessors(result, replacements.get(product, ()))
    if product == "agent-codespaces" and "agent-codespaces" in result:
        new_fn = (
            "_resolve_python() {\n"
            '    AGENT_RT_ROOT="$_root"\n'
            '    AGENT_RT_PY=""\n'
            '    _python=""\n'
            '    local AGENT_RT_RESOLVE_TRACE_MODE="${1:-ready}"\n'
            '    source "$_resolver"\n'
            '    if [[ -n "$AGENT_RT_PY" ]]; then\n'
            '        _python="$AGENT_RT_PY"\n'
            '        export AGENT_RT_ROOT="${AGENT_RT_ROOT:-$_root}"\n'
            '        export AGENT_CODESPACES_HOME="$AGENT_RT_ROOT"\n'
            "    fi\n"
            "}\n"
        )
        old_fn = (
            "_resolve_python() {\n"
            '    AGENT_RT_ROOT="$_root"\n'
            '    AGENT_RT_PY=""\n'
            '    local AGENT_RT_RESOLVE_TRACE_MODE="${1:-ready}"\n'
            '    source "$_resolver"\n'
            '    [[ -z "$AGENT_RT_PY" ]] || printf \'%s\\n\' "$AGENT_RT_PY"\n'
            "}\n"
        )
        extra = []
        for body in result["agent-codespaces"]:
            if body.count(new_fn) == 1:
                extra.append(
                    body.replace(new_fn, old_fn, 1)
                    .replace("\n_resolve_python normal\n", '\n_python="$(_resolve_python normal)"\n')
                    .replace("\n_resolve_python\n", '\n_python="$(_resolve_python)"\n')
                )
        if extra:
            result["agent-codespaces"] += tuple(extra)


def _text(value: str) -> str:
    # No whitespace trimming, case folding, comment stripping, or program
    # normalization: only native newline encodings and a single UTF-8 BOM.
    return value.removeprefix("\ufeff").replace("\r\n", "\n")


def owned_local_names(
    payload: Path, root: Path, module: str, contents: dict[str, str],
    *, publisher_root: Path | None = None, home: Path | None = None,
) -> tuple[str, ...]:
    """Match owned ordinary command bodies; the caller still owns file custody."""
    product = module.replace("_", "-")
    if product not in _PRODUCTS or product.replace("-", "_") != module:
        raise ValueError(f"Unsupported command ownership module: {module!r}")
    if not payload.is_absolute() or not root.is_absolute():
        raise ValueError("Command ownership requires absolute payload and installation roots")
    if ".." in payload.parts or ".." in root.parts:
        raise ValueError("Command ownership roots must not contain parent traversal")
    if not contents:
        return ()
    try:
        manifest = json.loads(_read(payload / "plugin.json"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Malformed trusted command payload manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("name") != product:
        raise ValueError(f"Command payload manifest does not identify {product}")
    home = home or Path.home()
    templates = _templates(payload, root, product, home=home)
    if publisher_root is not None and product in {
        "agent-bridge", "agent-dispatch", "agent-containers",
    }:
        if (not publisher_root.is_absolute() or ".." in publisher_root.parts
                or any(char in str(publisher_root) for char in "\r\n\0")):
            raise ValueError("Installed command publisher must be an absolute non-traversing path")
        installed = _templates(payload, root, product, publisher_root=publisher_root, home=home)
        templates = {name: bodies + installed.get(name, ()) for name, bodies in templates.items()}
    if product in _DEFAULT_ONLY and root != home / ("." + product):
        return ()
    selected = {
        name for name, text in contents.items()
        if _text(text) in tuple(_text(body) for body in templates.get(name, ()))
    }
    if product == "agent-logger":
        selected.update(
            name for name, digest in _LOGGER_PRE_QUEUE.items()
            if name in contents and sha256(_text(contents[name]).encode("utf-8", "surrogatepass")).hexdigest() == digest
        )
    selected = {
        name for name in selected
        if not name.endswith(".cmd") or name[:-4] + ".ps1" in selected
        or (product in _STANDALONE_CMD and name == product + ".cmd")
    }
    if product == "agent-vault":
        askpass = _sh(_function(_native(payload, product, "sh"), "_write_askpass"), "EOF")
        if product in selected and _text(contents.get("vault-askpass", "")) == _text(askpass):
            selected.add("vault-askpass")
    return tuple(name for name in contents if name in selected)
