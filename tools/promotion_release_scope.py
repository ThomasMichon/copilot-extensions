"""Project the composed promotion index onto Main's consumption-side release scope.

``tools/promotion-release-scope.json`` is the reviewed policy. Its
``release_roots`` are the only top-level entries that may reach Main, so new
top-level content stays on Dev until a reviewer classifies it. Its ``excluded``
paths are removed even inside a release root.

``tools/promotion-release-scope-patterns.json`` is a separate reviewed policy
whose ``excluded_patterns`` remove every path under a matching prefix, where
``*`` stands for exactly one path segment. They name repeated dev-only shapes
such as the tests inside vendored library copies and never touch the
Main-owned ``.github`` control. The patterns live in their own file so the
primary policy keeps its v1 shape: an installed Manager whose packaged reader
predates patterns still composes newer source, it just keeps those paths.

Per-directory ``.promotionignore`` files express the same scope in a
gitignore subset (see ``IgnoreScope``). Readers in this module select them when
the root file exists; while the JSON policy also exists, every query evaluates
both and refuses a disagreement, so an installed reader that only knows the
JSON files still composes the same tree.

Dev keeps everything; only the promoted tree changes. A tree without either
policy (an isolated fixture) is left unchanged.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Protocol

POLICY_PATH = "tools/promotion-release-scope.json"
SCHEMA = "copilot-extensions.promotion-release-scope/v1"
PATTERNS_PATH = "tools/promotion-release-scope-patterns.json"
PATTERNS_SCHEMA = "copilot-extensions.promotion-release-scope-patterns/v1"
IGNORE_FILE = ".promotionignore"
CONTROL_ROOT = ".github"


class ReleaseScopeError(ValueError):
    """The release-scope policy is missing a required field or is ambiguous."""


@dataclass(frozen=True)
class ReleaseScope:
    release_roots: frozenset[str]
    excluded: tuple[str, ...]
    excluded_patterns: tuple[tuple[str, ...], ...] = ()

    def released(self, path: str) -> bool:
        """Return whether one tracked path belongs on Main."""
        if path.split("/", 1)[0] not in self.release_roots:
            return False
        if any(path == prefix or path.startswith(prefix + "/") for prefix in self.excluded):
            return False
        parts = path.split("/")
        if parts[0] == ".github":
            return True
        return not any(_matches(pattern, parts) for pattern in self.excluded_patterns)

    def unclassified(self, paths: Iterable[str]) -> list[str]:
        """Top-level entries that are neither released nor explicitly excluded."""
        roots = {path.split("/", 1)[0] for path in paths}
        return sorted(roots - self.release_roots - set(self.excluded))


def _matches(pattern: tuple[str, ...], parts: list[str]) -> bool:
    return len(parts) >= len(pattern) and all(
        want == "*" or want == part for want, part in zip(pattern, parts))


def _pattern(value: str) -> tuple[str, ...]:
    parts = tuple(_relative(value).split("/"))
    if any("*" in part and part != "*" for part in parts):
        raise ReleaseScopeError(f"a pattern wildcard must be a whole path segment: {value}")
    if parts[-1] == "*":
        raise ReleaseScopeError(f"a pattern must end in a literal segment: {value}")
    if parts[0] == ".github":
        raise ReleaseScopeError(f"Main-owned control paths cannot be excluded: {value}")
    return parts


def _relative(value: object) -> str:
    if (
        not isinstance(value, str) or not value or "\\" in value or ":" in value
        or value.startswith("/") or value.endswith("/")
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ReleaseScopeError(f"release scope path is not repository-relative: {value!r}")
    return PurePosixPath(value).as_posix()


def parse_scope(data: object) -> ReleaseScope:
    if not isinstance(data, dict) or set(data) != {"schema", "release_roots", "excluded"}:
        raise ReleaseScopeError("release scope requires exactly schema, release_roots and excluded")
    if data["schema"] != SCHEMA:
        raise ReleaseScopeError(f"unsupported release scope schema: {data['schema']!r}")
    roots, excluded = data["release_roots"], data["excluded"]
    if not isinstance(roots, list) or not roots or not isinstance(excluded, dict):
        raise ReleaseScopeError("release_roots must be a non-empty list and excluded an object")
    names = [_relative(root) for root in roots]
    if len(set(names)) != len(names) or any("/" in name for name in names):
        raise ReleaseScopeError("release_roots must be unique top-level names")
    prefixes = [_relative(path) for path in excluded]
    if any(not isinstance(reason, str) or not reason.strip() for reason in excluded.values()):
        raise ReleaseScopeError("every excluded path needs a review reason")
    for prefix in prefixes:
        if prefix in names:
            raise ReleaseScopeError(f"path is both released and excluded: {prefix}")
        if prefix.split("/", 1)[0] == ".github":
            raise ReleaseScopeError(f"Main-owned control paths cannot be excluded: {prefix}")
    return ReleaseScope(frozenset(names), tuple(sorted(prefixes)))


def parse_patterns(data: object) -> tuple[tuple[str, ...], ...]:
    if not isinstance(data, dict) or set(data) != {"schema", "excluded_patterns"}:
        raise ReleaseScopeError("release scope patterns require exactly schema and excluded_patterns")
    if data["schema"] != PATTERNS_SCHEMA:
        raise ReleaseScopeError(f"unsupported release scope patterns schema: {data['schema']!r}")
    patterns = data["excluded_patterns"]
    if not isinstance(patterns, dict):
        raise ReleaseScopeError("excluded_patterns must be an object")
    if any(not isinstance(reason, str) or not reason.strip() for reason in patterns.values()):
        raise ReleaseScopeError("every excluded pattern needs a review reason")
    return tuple(sorted(_pattern(pattern) for pattern in patterns))


def load_policy(root: Path) -> ReleaseScope | None:
    """The JSON policy alone, as installed readers that predate ``.promotionignore`` see it."""
    path = root / POLICY_PATH
    if not path.is_file():
        return None
    scope = parse_scope(json.loads(path.read_text(encoding="utf-8")))
    patterns = root / PATTERNS_PATH
    if not patterns.is_file():
        return scope
    return replace(scope, excluded_patterns=parse_patterns(
        json.loads(patterns.read_text(encoding="utf-8"))))


class Scope(Protocol):
    def released(self, path: str) -> bool: ...

    def unclassified(self, paths: Iterable[str]) -> list[str]: ...


@dataclass(frozen=True)
class IgnoreRule:
    """One ``.promotionignore`` pattern, relative to the directory of its file."""

    source: str
    negated: bool
    anchored: bool
    literal: bool
    regex: re.Pattern[str]

    def matches(self, relative: tuple[str, ...]) -> bool:
        subject = "/".join(relative) if self.anchored else relative[-1]
        return self.regex.fullmatch(subject) is not None


def _segment_regex(segment: str) -> str:
    return "".join(
        "[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char) for char in segment)


def _ignore_rule(line: str, source: str) -> IgnoreRule:
    negated = line.startswith("!")
    body = line[1:] if negated else line
    if line != line.rstrip():
        raise ReleaseScopeError(f"{source}: remove trailing whitespace")
    if not body or any(char in body for char in "\\[]"):
        raise ReleaseScopeError(f"{source}: escapes and character classes are not supported: {line}")
    if body.endswith("/"):
        raise ReleaseScopeError(
            f"{source}: drop the trailing '/'; a pattern names files and directories alike: {line}")
    anchored = "/" in body
    segments = body.removeprefix("/").split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise ReleaseScopeError(f"{source}: pattern is not a relative path: {line}")
    if any("**" in segment and segment != "**" for segment in segments):
        raise ReleaseScopeError(f"{source}: '**' must be a whole path segment: {line}")
    parts: list[str] = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append((".*" if index == 0 else ".+") if last else "(?:.*/)?")
            continue
        parts.append(_segment_regex(segment))
        if not last:
            parts.append("/")
    return IgnoreRule(
        source, negated, anchored, not any(char in body for char in "*?"),
        re.compile("".join(parts), re.DOTALL))


def parse_ignore(text: str, source: str) -> tuple[IgnoreRule, ...]:
    """Parse one ``.promotionignore`` file; every pattern block needs a ``#`` reason."""
    rules: list[IgnoreRule] = []
    reason = False
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            reason = False
        elif line.startswith("#"):
            reason = reason or bool(line[1:].strip())
        elif not reason:
            raise ReleaseScopeError(
                f"{source}:{number}: start each pattern block with a '#' reason line")
        else:
            rules.append(_ignore_rule(line, f"{source}:{number}"))
    return tuple(rules)


@dataclass
class IgnoreScope:
    """Release scope from per-directory ``.promotionignore`` files.

    Gitignore semantics over a subset of its syntax: ``#`` comments, ``!``
    negation, a leading or middle ``/`` anchoring the pattern to its file's
    directory (otherwise it matches a name at any depth), ``*`` and ``?``
    within one segment, and ``**`` as a whole segment. A deeper file overrides
    a shallower one and a later line an earlier one; nothing under an excluded
    directory can be re-included. Patterns match files and directories alike.
    Queries need no index, so generated and extracted paths are answered too;
    under the Main-owned ``.github`` only its top-level decision applies.
    """

    root: Path
    _files: dict[tuple[str, ...], tuple[IgnoreRule, ...]] = field(default_factory=lambda: {})
    _excluding: dict[tuple[str, ...], IgnoreRule | None] = field(default_factory=lambda: {})

    def rules(self, directory: tuple[str, ...]) -> tuple[IgnoreRule, ...]:
        if directory not in self._files:
            relative = "/".join((*directory, IGNORE_FILE))
            path = self.root / relative
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ReleaseScopeError(f"{relative} must be a regular file")
            self._files[directory] = (
                parse_ignore(path.read_text(encoding="utf-8"), relative) if path.is_file() else ())
        return self._files[directory]

    def decision(self, parts: tuple[str, ...]) -> IgnoreRule | None:
        """The last rule naming this path itself, ignoring its ancestors' decisions."""
        for depth in range(len(parts) - 1, -1, -1):
            for rule in reversed(self.rules(parts[:depth])):
                if rule.matches(parts[depth:]):
                    return rule
        return None

    def excluding_rule(self, path: str) -> IgnoreRule | None:
        """The rule that excludes ``path`` or its nearest excluded ancestor."""
        parts = tuple(path.split("/"))
        if parts[0] == CONTROL_ROOT:
            parts = parts[:1]
        return self._excluding_parts(parts)

    def _excluding_parts(self, parts: tuple[str, ...]) -> IgnoreRule | None:
        if parts not in self._excluding:
            rule = self._excluding_parts(parts[:-1]) if len(parts) > 1 else None
            if rule is None:
                decided = self.decision(parts)
                rule = decided if decided is not None and not decided.negated else None
            self._excluding[parts] = rule
        return self._excluding[parts]

    def released(self, path: str) -> bool:
        return self.excluding_rule(path) is None

    def unclassified(self, paths: Iterable[str]) -> list[str]:
        """Top-level entries no root rule names literally (such as those only ``/*`` decides)."""
        roots = {path.split("/", 1)[0] for path in paths}
        return sorted(
            name for name in roots
            if (rule := self.decision((name,))) is None or not rule.literal)


@dataclass(frozen=True)
class CheckedScope:
    """``.promotionignore`` scope held to the JSON policy that installed readers still load."""

    policy: ReleaseScope
    ignore: IgnoreScope

    def released(self, path: str) -> bool:
        released = self.ignore.released(path)
        if released != self.policy.released(path):
            raise ReleaseScopeError(
                f"{IGNORE_FILE} files and {POLICY_PATH} disagree about {path}; "
                "keep them in agreement while installed readers load the JSON policy")
        return released

    def unclassified(self, paths: Iterable[str]) -> list[str]:
        listed = list(paths)
        found = self.ignore.unclassified(listed)
        if found != self.policy.unclassified(listed):
            raise ReleaseScopeError(
                f"{IGNORE_FILE} and {POLICY_PATH} classify top-level entries differently: "
                f"{found} != {self.policy.unclassified(listed)}")
        return found


def load_scope(root: Path) -> Scope | None:
    """The release scope readers apply: ``.promotionignore`` when present, checked against JSON."""
    policy = load_policy(root)
    if not (root / IGNORE_FILE).is_file():
        return policy
    ignore = IgnoreScope(root)
    return ignore if policy is None else CheckedScope(policy, ignore)


def omits(root: Path, relative: str) -> bool:
    """Whether ``relative`` is absent from ``root`` only because its release scope excludes it.

    A promoted tree lacks Dev-only paths that Dev manifests may still name; a
    path missing for any other reason is not explained by the release scope.
    """
    if os.path.lexists(root / relative):
        return False
    scope = load_scope(root)
    return scope is not None and not scope.released(relative)


def removed_paths(scope: Scope, tracked: Iterable[str]) -> list[str]:
    return sorted(path for path in tracked if not scope.released(path))


def project_index(root: Path, git: Callable[..., str]) -> list[str]:
    """Drop out-of-scope entries from ``root``'s index; return the removed paths.

    ``git(args, cwd=..., input_text=...)`` is the caller's Git runner. The
    working tree keeps every file, so a later ``git add -A`` must be followed
    by another projection before ``write-tree``.
    """
    scope = load_scope(root)
    if scope is None:
        return []
    listing = git(["ls-files", "-z", "--cached"], cwd=root)
    removed = removed_paths(scope, [path for path in listing.split("\0") if path])
    if removed:
        git(
            ["update-index", "-z", "--force-remove", "--stdin"], cwd=root,
            input_text="".join(f"{path}\0" for path in removed),
        )
    return removed
