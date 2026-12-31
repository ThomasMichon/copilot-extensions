# Explicit External-Provider Source Selection

The core supports an external-only source requirement through its existing
`SourceSpec`:

```python
SourceSpec(name="example:documents", type="provider")
```

The complete source name retains its existing identity. Discovery must admit a
manifest-backed factory for its exact name or longest hierarchical prefix in
the existing connector registry. `type="provider"` does not rename the source,
install a provider, import provider code or permit a built-in override.

## Admission and failure

Before opening stores or acquiring other sources, the shared reindex path
preflights explicitly typed providers. It rejects missing/non-provider
selections and built-in path/auth fields. Connector resolution enforces the
same positive external-factory requirement before construction, including
hinted acquisition. It cannot fall back to Git, acquire built-in credentials,
retry full history or treat unavailable content as an authoritative empty set.
Existing store/checkpoint state survives failed admission; the worker records
the failure through its normal task settlement.

Provider executable and credential configuration stay in the provider's
existing manifest/CLI contract. Core source fields such as `repo_path`, `ref`,
`auth_account`, Gateway/relay selection, `trust_domain` and `remote_url` cannot
be silently applied or discarded for an external-only source.
Project grafting's internal `_repo_path` checkout hint is contributor metadata,
not an explicit provider path requirement; provider projection omits that hint.
Explicit configured path/auth fields and direct `SourceSpec` requirements
remain invalid. Git source projection retains its existing checkout identity.

Ordinary source declarations retain exact/longest-prefix dispatch and their
serialized source/account hashes. Unrelated malformed or colliding manifests
remain warning/skip findings; they do not block valid built-ins or providers.
Discovery stays additive, with no second registry or hot-refresh mechanism.

## Runtime support

The semantic contract is `external-provider-source-v1`, independent of package
versions. The actual `indexing.engine.run_reindex` and default
`indexing.worker.run_worker` callables declare
`external_provider_source_versions=(1,)`.
`indexing.provider_sources.require_execution(indexer, worker)` requires
explicit v1 support on both selected callables without executing either.
Metadata on another callable or a package stamp cannot substitute for them.

The standalone host's
[explicit provider source form](../../../services/index/README.md#explicit-external-provider-sources)
requires this support from the actual loaded core and isolated worker runtime
before effectful service admission. Existing Git/GitHub forms retain their
legacy baseline; unsupported provider configurations have no built-in fallback.
Existing immutable-runtime, service/canary, data and deployment owners retain
their responsibilities. No source or running service selection is implied.

## See also

- [Architecture](architecture.md#incremental-connector-and-reuse-contracts)
- [External provider hint contract](external-provider-hints.md)
- [External provider work observations](external-provider-work.md)
