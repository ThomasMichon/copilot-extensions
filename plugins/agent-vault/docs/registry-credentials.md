# OCI registry credentials

[Plugin overview](../README.md) | [Configuration](configuration.md) |
[Authenticated HTTP](authenticated-http.md)

The Vault wheel installs `docker-credential-agent-vault` alongside
`agent-vault`. It implements the Docker credential-helper wire protocol.
`get` accepts a fully qualified OCI repository (`host/namespace/image` or
`https://host/namespace/image`) on stdin and returns the bound username and
password as helper JSON on stdout. `get` requires a process pipe; do not invoke
it to inspect credentials. `store` and `erase` fail without reading stdin.
`list` returns an empty object: owner bindings are not enumerated as a
credential store.

## Owner policy

The default is deny. A Vault owner may put `registry-bindings.json` beside
the selected native `config.json` (including when `AGENT_VAULT_CONFIG`
selects that native file):

```json
{
  "version": 1,
  "bindings": [
    {
      "url": "https://registry.example.test/team/candidate",
      "entry": "Registries/candidate-publisher",
      "allow_injection": true,
      "copy_tag": "candidate-v1"
    }
  ]
}
```

Only exact HTTPS authorities and exact repository paths are accepted. This
example binds neither `/team` nor `/team/candidate-other` nor
`/team/candidate/child`. An explicit port must match exactly. A `false` binding
is disabled; a duplicate or invalid record invalidates the policy. Specify a
full KeePass entry path with both `username` and `password`. `copy_tag` is
optional and authorizes the scoped copy command for one literal tag; when
omitted no copy is admitted for that repository. Tag reuse or immutability is
not enforced by the helper. Apply the destination registry's immutability
policy or verify that the tag is absent before copying.

This is separate from HTTP bindings. An API-only binding does not authorize
registry credential use. Neither the repository's `.agent-vault.json` nor a
command option can set registry bindings. The binding is not itself authority
to push, and someone with the owner's local filesystem access is outside the
policy's trust boundary.

Reads use the selected protected cache first, without changing it. On a
miss, the helper requires a compatible, independently running Vault service
that can read the bound entry without unlocking. It neither activates Vault
nor prompts, retries a rejected read through a different protocol, or
populates a credential cache. A pre-feature service can still be used with
an existing cache hit, but cannot fill a miss for this helper. The helper is
advertised by `registry-credential-helper-v1` in `invocation-contract --json`;
check the executable is present in the selected runtime too.

## Scoped Skopeo copy (Linux)

Stock Skopeo, Podman, Buildah and Docker send only a host to their credential
helpers, even if the client supports separately stored repository-scoped
credentials. A host-only request cannot prove which repository or tag is in
use. Do not register this helper as a general host-wide `credHelpers` entry.
Direct host-only requests fail; unwrapped Podman, Buildah and Docker cannot
use this repository-scoped policy.

To copy a retained local OCI archive, use a selected installation advertising
`registry-copy-skopeo-v1` and a system Skopeo binary:

```sh
AGENT_VAULT_NO_SELFPROVISION=1 agent-vault registry-copy \
  /absolute/path/to/retained.oci registry.example.test/team/candidate:candidate-v1
```

Add `--cache-only` to require both fields already be present in the selected
protected cache. Add `--dry-run` (or `-n`) to validate the archive path,
repository and tag and print a JSON plan without looking up credentials,
creating scratch files or launching Skopeo. The command accepts no forwarded
Skopeo flags. It admits the literal repository and tag before launching
`skopeo copy --all --preserve-digests --dest-tls-verify=true`. The auth file is private,
temporary and contains the helper name, not credential data. The helper
receives the credential through a per-copy local socket only when its kernel
peer identity is a direct child of the launched copier and the requested
registry key matches. The helper's stdout pipe goes to Skopeo. Credentials
are not placed in arguments, the environment, temp files or error output.
The child uses isolated auth and registry configuration, with TLS verification
and the system image policy retained.

The registry (including its configured authentication service) and the system
copier are trusted credential consumers. The helper decides which credential
to supply for a copy, not the copier's wire-level authentication behavior or
the token's server-side access. Use an account and token scoped to the intended
registry operation. Verify the retained archive identity and intended tag
before starting, then verify the remote digest without changing the tag.
Copier output, including server-controlled errors, is intentionally not
forwarded. A failed copy may have left remote state: check before retrying.
