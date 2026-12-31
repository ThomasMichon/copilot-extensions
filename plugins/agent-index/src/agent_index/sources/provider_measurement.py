"""Invocation-local diagnostic composition around the existing provider call."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace

from agent_index.indexing.work_counts import (
    ExternalWorkCounts,
    WorkCounts,
    current_counts,
)
from agent_index.sources.provider_delta import (
    DeltaDeclaration,
    parse_declaration,
    validate_scope_echo,
)
from agent_index.sources.provider_observations import (
    ACQUISITION_FIELDS,
    HTTP_FIELDS,
    MAX_COUNT,
    UnsupportedObservation,
    WorkObservation,
    parse_work_observation,
)


class _Unavailable(ValueError):
    pass


def _add(left: int, right: int) -> int:
    result = left + right
    if not 0 <= result <= MAX_COUNT:
        raise OverflowError("External work observation aggregate overflow")
    return result


def _sum_fields(
    left: dict[str, int],
    right: dict[str, int],
    names: tuple[str, ...],
) -> dict[str, int]:
    return {name: _add(left[name], right[name]) for name in names}


def _merge(entry: ExternalWorkCounts, observation: WorkObservation) -> ExternalWorkCounts:
    http = entry.http
    if observation.http is not None:
        http = _sum_fields(http or dict.fromkeys(HTTP_FIELDS, 0), observation.http, HTTP_FIELDS)
    purposes = dict(entry.http_by_purpose)
    for name, http_counts in observation.http_by_purpose.items():
        purposes[name] = _sum_fields(
            purposes.get(name, dict.fromkeys(HTTP_FIELDS, 0)),
            http_counts,
            HTTP_FIELDS,
        )
    acquisition = dict(entry.acquisition_by_source)
    observed = dict(entry.acquisition_observed_calls)
    for source, acquisition_counts in observation.acquisition_by_source.items():
        acquisition[source] = _sum_fields(
            acquisition.get(source, dict.fromkeys(ACQUISITION_FIELDS, 0)),
            acquisition_counts,
            ACQUISITION_FIELDS,
        )
        observed[source] = _add(observed.get(source, 0), 1)
    return replace(
        entry,
        calls_reported=_add(entry.calls_reported, 1),
        http_observed_calls=_add(entry.http_observed_calls, int(observation.http is not None)),
        http_unobserved_calls=_add(entry.http_unobserved_calls, int(observation.http is None)),
        http=http,
        http_by_purpose=purposes,
        acquisition_by_source=acquisition,
        acquisition_observed_calls=observed,
    )


def _unavailable(counts: WorkCounts, source: str, reason: str) -> None:
    entry = counts.external_by_source[source]
    entry.calls_unavailable += 1
    entry.http_unobserved_calls += 1
    entry.unavailable_causes[reason] = entry.unavailable_causes.get(reason, 0) + 1


def _observation(
    data: object,
    source: str,
    verb: str,
    declaration: DeltaDeclaration | None,
) -> tuple[WorkObservation, tuple[str, str, str]]:
    if not isinstance(data, dict):
        raise _Unavailable("invalid")
    if declaration is None and verb != "content-current-commit":
        raise _Unavailable("scope")
    try:
        echo = parse_declaration(data, declaration.family if declaration is not None else source)
        if echo is None or not echo.available:
            raise _Unavailable("unsupported")
        if declaration is not None:
            validate_scope_echo(data, declaration)
    except _Unavailable:
        raise
    except ValueError as exc:
        raise _Unavailable("scope") from exc
    versions = data["source_delta"].get("work_observation_versions", [])
    if (
        not isinstance(versions, list)
        or any(type(version) is not int or version < 1 for version in versions)
        or len(set(versions)) != len(versions)
    ):
        raise _Unavailable("invalid")
    if 1 not in versions:
        raise _Unavailable("unsupported")
    if "work_observation" not in data:
        raise _Unavailable("missing")
    return (
        parse_work_observation(data["work_observation"], echo.family),
        (echo.family, echo.account, echo.target),
    )


@contextmanager
def observe_provider_call(
    source: str,
    verb: str,
    declaration: DeltaDeclaration | None,
) -> Iterator[Callable[[object], None]]:
    """Observe an attempted call, never cache its counters or change its result."""
    counts = current_counts()
    if counts is None:
        yield lambda _data: None
        return
    entry = counts.external_by_source.setdefault(source, ExternalWorkCounts())
    entry.calls_attempted += 1
    completed = False

    def received(data: object) -> None:
        nonlocal completed
        if completed:
            return
        completed = True
        try:
            observation, scope = _observation(data, source, verb, declaration)
            combined = _merge(counts.external_by_source[source], observation)
            if not counts.bind_external_scope(source, scope):
                raise _Unavailable("scope")
        except _Unavailable as exc:
            _unavailable(counts, source, str(exc))
        except UnsupportedObservation:
            _unavailable(counts, source, "unsupported")
        except OverflowError:
            _unavailable(counts, source, "overflow")
        except (TypeError, ValueError):
            _unavailable(counts, source, "invalid")
        else:
            counts.external_by_source[source] = combined

    try:
        yield received
    finally:
        if not completed:
            _unavailable(counts, source, "failed")
