"""Recompute coverage.py's per-file analysis from recorded lines, optionally in parallel."""
from __future__ import annotations

import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from functools import partial

# Coverage.analysis2: (filename, statements, excluded, missing, formatted missing).
Analysis = tuple[str, list[int], list[int], list[int], str]


def analyze(include: list[str], omit: list[str], lines: dict[str, list[int]]) -> list[Analysis]:
    """Analyze each file exactly as Coverage.analysis2 would for these executed lines."""
    import coverage

    cov = coverage.Coverage(data_file=None, config_file=False, include=include, omit=omit)
    cov.get_data().add_lines(lines)
    return [cov.analysis2(name) for name in lines]


def analyze_files(
    include: list[str], omit: list[str], lines: dict[str, list[int]], *, workers: int,
) -> dict[str, Analysis]:
    """Parsing every measured file dominates the analysis, so spread it across processes."""
    names = list(lines)
    count = min(len(names), max(workers, 1) * 4)
    chunks = [names[start::count] for start in range(count)]
    work = [{name: lines[name] for name in chunk} for chunk in chunks]
    task = partial(analyze, include, omit)
    if workers <= 1:
        results = list(map(task, work))
    else:
        # Spawn rather than fork: the parent still carries the finished run's audit hook and state.
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=workers, mp_context=context) as pool:
            results = list(pool.map(task, work))
    found = {
        name: analysis for chunk, analyses in zip(chunks, results, strict=True)
        for name, analysis in zip(chunk, analyses, strict=True)
    }
    return {name: found[name] for name in names}
