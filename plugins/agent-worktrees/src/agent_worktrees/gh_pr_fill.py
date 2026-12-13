"""Commit-derived description composition for ``gh pr create --fill*`` flags."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from agent_procutil import no_window_kwargs

from . import auto_attribution as core
from . import repos


def _git_stdout(git_dir: Path, *git_args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_dir), *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=5.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REPO_URL_RE = re.compile(
    r"^(?:https?://([^/\s?#]+)/|ssh://(?:[^@/\s]+@)?([^/\s]+?)/|git@([^:\s]+):)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
CLI_SHORT_VALUED = frozenset({"b", "F", "t", "B", "H", "R", "l", "a", "r", "m", "p", "T"})


def parse_repo_spec_and_host(raw_spec: str, default_host: str) -> tuple[str, str] | None:
    cand = raw_spec.strip()
    if not cand:
        return None
    m_url = _REPO_URL_RE.match(cand)
    if m_url is not None:
        if m_url.group(1):
            host = core._canonicalize_host(f"https://{m_url.group(1)}")
        elif m_url.group(2):
            host = core._canonicalize_host(f"ssh://{m_url.group(2)}")
        else:
            host = (m_url.group(3) or default_host).strip()
        slug_url = m_url.group(4)
        if _SLUG_RE.fullmatch(slug_url):
            return slug_url, (host or default_host)
    parts = [p for p in cand.split("/") if p]
    if len(parts) == 3 and ("." in parts[0] or ":" in parts[0]):
        slug_cand = f"{parts[1]}/{parts[2]}"
        if _SLUG_RE.fullmatch(slug_cand):
            return slug_cand, core._canonicalize_host(parts[0])
    if _SLUG_RE.fullmatch(cand):
        return cand, default_host
    return None


def split_global_gh_prefix(
    args: Sequence[str], top_valued_flags: frozenset[str]
) -> tuple[list[str], list[str]]:
    """Separate global ``gh`` options appearing before the subcommand."""
    prefix: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--" or not tok.startswith("-"):
            return prefix, list(args[i:])
        if tok in top_valued_flags and i + 1 < len(args):
            prefix.extend((tok, args[i + 1]))
            i += 2
            continue
        short = split_short_cluster(tok, frozenset({"R"}))
        if short is not None and short[1] == "R" and short[2] is None and i + 1 < len(args):
            prefix.extend((tok, args[i + 1]))
            i += 2
            continue
        prefix.append(tok)
        i += 1
    return prefix, []


def _gh_hosts_yml_paths(env: Mapping[str, str]) -> list[Path]:
    cfg_dir = env.get("GH_CONFIG_DIR", "").strip()
    if cfg_dir:
        return [Path(cfg_dir).expanduser() / "hosts.yml"]
    xdg = env.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return [Path(xdg).expanduser() / "gh" / "hosts.yml"]
    home_str = env.get("HOME") or env.get("USERPROFILE")
    home = Path(home_str).expanduser() if home_str else Path.home()
    paths: list[Path] = []
    app_data = (env.get("APPDATA") or env.get("AppData") or "").strip()
    if app_data:
        paths.append(Path(app_data) / "GitHub CLI" / "hosts.yml")
    paths.append(home / ".config" / "gh" / "hosts.yml")
    return paths


def configured_gh_hosts(env: Mapping[str, str]) -> tuple[str, ...]:
    import yaml

    for p in _gh_hosts_yml_paths(env):
        if not p.is_file():
            continue
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(raw, dict):
            out: list[str] = []
            for k in raw:
                if isinstance(k, str):
                    canon = core._canonicalize_host(k, provider_name="github")
                    if canon and canon not in out:
                        out.append(canon)
            return tuple(out)
    return ()


def resolve_gh_default_host(env: Mapping[str, str]) -> str:
    explicit = core._canonicalize_host(env.get("GH_HOST", "").strip(), provider_name="github")
    if explicit:
        return explicit
    hosts = configured_gh_hosts(env)
    if len(hosts) == 1:
        return hosts[0]
    return "github.com"


def _infer_git_default_repo(
    cwd: Path,
    default_host: str,
    *,
    required_host: str = "",
    allowed_hosts: frozenset[str] | None = None,
) -> tuple[str, str, bool, bool] | None:
    """Resolve ``gh``'s effective repository from ``cwd`` git remotes.

    Returns ``(slug, host, needs_explicit_pin, had_remotes)`` matching ``gh``'s order:
    ``remote.<name>.gh-resolved`` first, then ``upstream``, ``github``, ``origin``,
    filtered to ``required_host`` (when ``GH_HOST`` is set) or ``allowed_hosts``
    (``github.com`` plus configured ``hosts.yml`` enterprise hosts).
    """
    raw_cfg = _git_stdout(cwd, "config", "--get-regexp", r"^remote\..*\.(url|gh-resolved)$")
    if not raw_cfg:
        return None
    urls: dict[str, str] = {}
    resolved_marks: dict[str, str] = {}
    for line in raw_cfg.splitlines():
        key, _, val = line.partition(" ")
        val = val.strip()
        if not key.startswith("remote.") or not val:
            continue
        rem_and_prop = key[len("remote.") :]
        if rem_and_prop.endswith(".url"):
            urls[rem_and_prop[: -len(".url")]] = val
        elif rem_and_prop.endswith(".gh-resolved"):
            resolved_marks[rem_and_prop[: -len(".gh-resolved")]] = val

    if not urls:
        return None

    want_host = core._canonicalize_host(required_host)
    supported = allowed_hosts if allowed_hosts is not None else frozenset({"github.com"})
    ordered_names: list[str] = []
    for preferred in ("upstream", "github", "origin"):
        if preferred in urls:
            ordered_names.append(preferred)
    for other in urls:
        if other not in ordered_names:
            ordered_names.append(other)

    for name in ordered_names:
        mark = resolved_marks.get(name, "")
        if not mark:
            continue
        r_url = urls.get(name, "")
        r_host = core._canonicalize_host(r_url) or default_host
        if mark == "base":
            if want_host:
                if r_host != want_host:
                    continue
            elif r_host and r_host not in supported:
                continue
            c_slug = core._remote_slug(r_url)
            if c_slug and _SLUG_RE.fullmatch(c_slug):
                return c_slug, r_host, (name != "origin" or len(urls) > 1), True
        else:
            parsed_mark = parse_repo_spec_and_host(mark, r_host)
            if parsed_mark is not None:
                m_host = core._canonicalize_host(parsed_mark[1]) or default_host
                if want_host:
                    if m_host != want_host:
                        continue
                elif m_host and m_host not in supported:
                    continue
                return parsed_mark[0], m_host, True, True

    for name in ordered_names:
        r_url = urls[name]
        c_slug = core._remote_slug(r_url)
        c_host = core._canonicalize_host(r_url) or default_host
        if want_host:
            if c_host != want_host:
                continue
        elif c_host and c_host not in supported:
            continue
        if c_slug and _SLUG_RE.fullmatch(c_slug):
            return c_slug, c_host, (name != "origin" or len(urls) > 1), True
    return ("", want_host or default_host, False, True)


def infer_slug_and_host(
    target: str,
    tokens: Sequence[str],
    env: Mapping[str, str],
    cli_valued_flags: frozenset[str],
    *,
    short_valued: frozenset[str] = CLI_SHORT_VALUED,
    cwd: Path | None = None,
) -> tuple[str, str]:
    explicit_gh_host = core._canonicalize_host(
        env.get("GH_HOST", "").strip(), provider_name="github"
    )
    default_host = explicit_gh_host or resolve_gh_default_host(env)
    allowed_hosts = frozenset({"github.com", default_host, *configured_gh_hosts(env)})
    other_valued = cli_valued_flags - {"-R", "--repo"}
    saw_explicit_repo = False
    last_cand_raw: str | None = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        if tok in other_valued:
            idx += 2
            continue
        cand_raw: str | None = None
        if tok in {"-R", "--repo"} and idx + 1 < len(tokens):
            saw_explicit_repo = True
            cand_raw = tokens[idx + 1].strip()
            idx += 2
        elif tok.startswith("--repo="):
            saw_explicit_repo = True
            cand_raw = tok.split("=", 1)[1].strip()
            idx += 1
        elif tok.startswith("-") and not tok.startswith("--"):
            short = split_short_cluster(tok, short_valued)
            if short is not None and short[1] is not None:
                v_short, inline_val = short[1], short[2]
                if v_short == "R":
                    saw_explicit_repo = True
                    if inline_val is not None:
                        cand_raw = inline_val.strip()
                        idx += 1
                    elif idx + 1 < len(tokens):
                        cand_raw = tokens[idx + 1].strip()
                        idx += 2
                    else:
                        idx += 1
                else:
                    idx += 1 if inline_val is not None else 2
            else:
                idx += 1
        else:
            idx += 1
        if cand_raw is not None:
            last_cand_raw = cand_raw
    if saw_explicit_repo:
        if last_cand_raw is not None:
            parsed = parse_repo_spec_and_host(last_cand_raw, default_host)
            return parsed if parsed is not None else ("", default_host)
        return "", default_host
    gh_repo = env.get("GH_REPO", "").strip()
    if gh_repo:
        parsed_env = parse_repo_spec_and_host(gh_repo, default_host)
        return parsed_env if parsed_env is not None else ("", default_host)
    if cwd is not None and cwd.is_dir():
        git_resolved = _infer_git_default_repo(
            cwd,
            default_host,
            required_host=explicit_gh_host,
            allowed_hosts=allowed_hosts,
        )
        if git_resolved is not None:
            if git_resolved[0]:
                return git_resolved[0], git_resolved[1]
            if explicit_gh_host and git_resolved[3]:
                return "", explicit_gh_host
    if _SLUG_RE.fullmatch(target.strip()):
        return target.strip(), default_host
    try:
        reg = repos.read_registry()
        entry = reg.repos.get(target.strip())
        if entry is not None:
            derived = core._remote_slug(entry.remote or "")
            host = core._canonicalize_host(entry.remote or "") or default_host
            if derived and _SLUG_RE.fullmatch(derived):
                return derived, host
    except Exception:
        pass
    return "", default_host


def split_short_cluster(
    tok: str, short_valued: frozenset[str] = CLI_SHORT_VALUED
) -> tuple[tuple[str, ...], str | None, str | None] | None:
    """Parse a single-dash ``pflag`` short-option cluster.

    Returns ``(bool_flags, valued_short_or_none, inline_value_or_none)`` or ``None`` if
    ``tok`` is not a short-option token.
    """
    if len(tok) < 2 or not tok.startswith("-") or tok.startswith("--"):
        return None
    bools: list[str] = []
    for idx in range(1, len(tok)):
        ch = tok[idx]
        if ch in short_valued:
            rest = tok[idx + 1 :]
            if not rest:
                return tuple(bools), ch, None
            inline = rest[1:] if rest.startswith("=") else rest
            return tuple(bools), ch, inline
        if ch == "=":
            break
        bools.append(ch)
    return tuple(bools), None, None


def _resolve_base_remote(git_dir: Path, target_slug: str, target_host: str) -> str:
    norm_slug = target_slug.strip().casefold()
    want_host = core._canonicalize_host(target_host)
    raw = _git_stdout(git_dir, "remote", "-v") or ""
    matched: list[str] = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 2 or (len(parts) >= 3 and parts[2] != "(fetch)"):
            continue
        r_name, r_url = parts[0], parts[1]
        if core._remote_slug(r_url).casefold() != norm_slug:
            continue
        if want_host:
            u_host = core._canonicalize_host(r_url)
            if u_host and u_host != want_host:
                continue
        if r_name not in matched:
            matched.append(r_name)
    if "upstream" in matched:
        return "upstream"
    return matched[0] if matched else "origin"


def _resolve_remote_default_branch(
    gh_executable: str,
    target_slug: str,
    target_host: str,
    *,
    env: Mapping[str, str] | None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> str | None:
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = (
        subprocess.run if runner is None else runner
    )
    cmd = [gh_executable, "api"]
    if target_host:
        cmd.extend(["--hostname", target_host])
    cmd.append(f"repos/{target_slug}")
    run_env = dict(os.environ if env is None else env)
    kwargs: dict[str, object] = {
        "env": run_env,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "check": False,
        "timeout": 10.0,
        **no_window_kwargs(),
    }
    try:
        proc = run_fn(cmd, **kwargs)
    except TypeError:
        try:
            proc = run_fn(
                cmd,
                env=run_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except Exception:
            return None
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    raw_default = data.get("default_branch")
    return raw_default.strip() if isinstance(raw_default, str) and raw_default.strip() else None


def resolve_pr_fill_body_and_base(
    fill_mode: str,
    target_slug: str,
    *,
    cwd: Path | None,
    base_branch: str | None,
    head_branch: str | None,
    target_host: str = "",
    gh_executable: str = "gh",
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[str, str | None]:
    """Compose ``gh pr create --fill*`` text and return ``(body, resolved_base_branch)``."""
    resolved_cwd = (cwd or Path.cwd()).resolve()
    source_rec, _, _, _, _ = core.resolve_source_and_agent_records(
        target_slug, head_branch=head_branch, target_host=target_host, cwd=resolved_cwd
    )
    candidates: list[Path] = []
    if source_rec is not None and source_rec.worktree_path:
        candidates.append(Path(source_rec.worktree_path))
    candidates.append(resolved_cwd)
    git_dir = next(
        (
            p
            for p in candidates
            if p.is_dir()
            and (_git_stdout(p, "rev-parse", "--is-inside-work-tree") or "").strip() == "true"
        ),
        None,
    )
    if git_dir is None:
        if head_branch and head_branch.split(":", 1)[-1].strip():
            raise ValueError(
                "Cannot autofill PR description: explicit --head branch cannot be resolved locally"
            )
        return "", None

    clean_head = head_branch.split(":", 1)[-1].strip() if head_branch else ""
    head_cands = [clean_head, f"origin/{clean_head}"] if clean_head else ["HEAD"]
    head_ref: str | None = None
    for cand in head_cands:
        sha = _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        if sha is not None:
            head_ref = cand
            break
    if head_ref is None:
        if clean_head:
            raise ValueError(
                f"Cannot autofill PR description: explicit --head {clean_head!r} "
                "is unavailable locally"
            )
        return "", None

    base_remote = _resolve_base_remote(git_dir, target_slug, target_host)
    base_ref: str | None = None
    resolved_base: str | None = None
    if base_branch:
        clean_base = base_branch.strip()
        for cand in (f"{base_remote}/{clean_base}", clean_base):
            if (
                _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
                is not None
            ):
                base_ref = cand
                resolved_base = clean_base
                break
        if base_ref is None:
            raise ValueError(
                f"Cannot autofill PR description: explicit --base {clean_base!r} "
                "is unavailable locally"
            )
    else:
        eff_branch = (
            clean_head
            or (_git_stdout(git_dir, "symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
        )
        if eff_branch:
            gh_mb = (
                _git_stdout(git_dir, "config", "--get", f"branch.{eff_branch}.gh-merge-base")
                or ""
            ).strip()
            if gh_mb:
                for mb_cand in (f"{base_remote}/{gh_mb}", gh_mb):
                    mb_sha = _git_stdout(
                        git_dir, "rev-parse", "--verify", "--quiet", f"{mb_cand}^{{commit}}"
                    )
                    if mb_sha is not None:
                        base_ref = mb_cand
                        resolved_base = gh_mb
                        break
                if base_ref is None:
                    raise ValueError(
                        f"Cannot autofill PR description: configured gh-merge-base "
                        f"{gh_mb!r} is unavailable locally"
                    )
        if base_ref is None:
            api_default = _resolve_remote_default_branch(
                gh_executable, target_slug, target_host, env=env, runner=runner
            )
            if api_default:
                for cand in (f"{base_remote}/{api_default}", api_default):
                    if (
                        _git_stdout(
                            git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}"
                        )
                        is not None
                    ):
                        base_ref = cand
                        resolved_base = api_default
                        break
                if base_ref is None:
                    raise ValueError(
                        f"Cannot autofill PR description: repository default branch "
                        f"{api_default!r} is unavailable locally"
                    )
        if base_ref is None:
            sym = _git_stdout(
                git_dir, "symbolic-ref", "--quiet", f"refs/remotes/{base_remote}/HEAD"
            )
            prefix = f"refs/remotes/{base_remote}/"
            if sym and sym.strip().startswith(prefix):
                sym_branch = sym.strip().removeprefix(prefix)
                for cand in (f"{base_remote}/{sym_branch}", sym_branch):
                    if (
                        _git_stdout(
                            git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}"
                        )
                        is not None
                    ):
                        base_ref = cand
                        resolved_base = sym_branch
                        break
        if base_ref is None:
            raise ValueError(
                "Cannot determine repository default branch for PR autofill; "
                "set remote HEAD or pass --base explicitly"
            )

    raw_log = (
        _git_stdout(
            git_dir, "log", "--reverse", "--format=%x1e%s%x1f%b", f"{base_ref}..{head_ref}"
        )
        if base_ref is not None
        else _git_stdout(git_dir, "log", "-1", "--format=%x1e%s%x1f%b", head_ref)
    )
    commits: list[tuple[str, str]] = []
    for rec in (raw_log or "").split("\x1e"):
        if "\x1f" not in rec:
            continue
        subj, cbody = rec.split("\x1f", 1)
        if subj.strip() or cbody.strip():
            commits.append((subj.strip(), cbody.strip()))
    if not commits:
        return "", resolved_base

    def _indent(text: str) -> str:
        return "\n".join(f"  {ln}" if ln.strip() else "" for ln in text.splitlines())

    if len(commits) == 1:
        subj, cbody = commits[0]
        if fill_mode == "fill-verbose":
            body = f"- {subj}\n\n{_indent(cbody)}" if cbody else f"- {subj}"
            return body, resolved_base
        return cbody, resolved_base
    if fill_mode == "fill-first":
        return commits[0][1], resolved_base
    if fill_mode == "fill":
        return "\n".join(f"- {subj}" for subj, _ in commits), resolved_base
    body = "\n\n".join(
        f"- {subj}\n\n{_indent(cbody)}" if cbody else f"- {subj}" for subj, cbody in commits
    )
    return body, resolved_base


def compose_pr_fill_body(
    fill_mode: str,
    target_slug: str,
    *,
    cwd: Path | None,
    base_branch: str | None,
    head_branch: str | None,
    target_host: str = "",
    gh_executable: str = "gh",
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Compose the commit-derived description matching ``gh pr create --fill*``."""
    body, _ = resolve_pr_fill_body_and_base(
        fill_mode,
        target_slug,
        cwd=cwd,
        base_branch=base_branch,
        head_branch=head_branch,
        target_host=target_host,
        gh_executable=gh_executable,
        env=env,
        runner=runner,
    )
    return body


def adjust_fill_flags(
    tokens: Sequence[str], valued_flags: frozenset[str], *, has_title: bool
) -> list[str]:
    """Normalize ``--fill*`` flags so ``gh pr create`` accepts ``--body-file``."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            out.extend(tokens[i:])
            break
        if tok in valued_flags:
            out.append(tok)
            if i + 1 < len(tokens):
                out.append(tokens[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok in {"-f", "--fill", "--fill-first", "--fill-verbose"}:
            if not has_title:
                out.append("--fill" if tok == "--fill-verbose" else tok)
            i += 1
            continue
        short = split_short_cluster(tok)
        if short is not None:
            bools, v_short, inline_val = short
            if v_short is not None and inline_val is None:
                kept_b = "".join(c for c in bools if not (has_title and c == "f"))
                out.append(f"-{kept_b}{v_short}")
                if i + 1 < len(tokens):
                    out.append(tokens[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if "f" in bools and has_title:
                kept_b = "".join(c for c in bools if c != "f")
                if v_short is not None:
                    raw_tail = tok[tok.index(v_short, 1) :]
                    out.append(f"-{kept_b}{raw_tail}")
                elif kept_b:
                    out.append(f"-{kept_b}")
                i += 1
                continue
        out.append(tok)
        i += 1
    return out
