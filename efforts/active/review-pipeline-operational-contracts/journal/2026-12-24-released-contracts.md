# 2026-12-24 - Activation and control-readiness release evidence

Back to the [effort](../README.md).

## Merged source and qualification

| Contract | Reviewed delivery | Evidence |
|---|---|---|
| Parent update result | [#16465](https://github.com/ThomasMichon/copilot-extensions/pull/16465) | A failed update with a published-target receipt does not retry `install` or report success. The unpublished-target negative control retains the legitimate fallback. |
| Ordinary serving cutover | [#16498](https://github.com/ThomasMichon/copilot-extensions/pull/16498) | Both installer shells use the ordinary cutover owner without implicit force or a second stop/start fallback, and confirm the serving result before reporting completion. |
| Protocol and classic/cold startup | [#16519](https://github.com/ThomasMichon/copilot-extensions/pull/16519) | Target protocol/readiness are checked on actual serving confirmation; predecessor skew and rollback cleanup remain supported. Both shells have bounded readiness tests. |
| Control-authority proof | [#16536](https://github.com/ThomasMichon/copilot-extensions/pull/16536) | A dedicated authenticated read-only endpoint and redacted CLI distinguish wrong, ordinary and unavailable authority. Focused tests cover command failures, direct and command sources, malformed credential output and control-only central probes. |

These are reviewed implementation and fixture results. The aggregate
validation items remain open where they also require the native console
qualification or running-state evidence.

## Released source

The [pinned `main` tree][release] contains the effective changes. In that
tree, Worktrees `1.51.8-dev1` has the published-target continuation guard;
Bridge `0.23.21-dev1` carries both shell confirmation paths and the serving
protocol checks; Dispatch `0.29.29-dev1` carries the probe source, CLI
registration, control-guarded endpoint and health capability. This is
content evidence, not an inference from patch ancestry or version numbers.

## Remaining acceptance

- Release content does not prove installation, active generation, or an
  authorized operator's readiness. Verify those independently through the
  rollout owner; this evidence does not grant rollout authority.
- [#6266][console] remains open. The census correction and local controls
  did not reproduce or explain the historical hosted count. Its recorded
  exact-context qualification depends on the [native test portfolio][portfolio].
  Do not weaken the existing window, focus, containment or deadline assertions.

[release]: https://github.com/ThomasMichon/copilot-extensions/tree/02520ce15b5ebd3907bbe4bcc70ff583d72e0c7c
[console]: https://github.com/ThomasMichon/copilot-extensions/issues/6266
[portfolio]: https://github.com/ThomasMichon/copilot-extensions/issues/1303
