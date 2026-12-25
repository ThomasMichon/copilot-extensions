# Index bootstrap qualification

Back to the repository [testing guide](../../../TESTING.md).

`test_managed_bootstrap_reader_ps1.py` retains the prepared-only Windows
PowerShell and PowerShell Core controls. Raw and materialized readers reject
missing UV, interpreter, provider and request inputs without
ambient/cached/incumbent fallback; explicit closed-wheel binding stays with its
existing owner. Actual early-cell and native-driver entries retain the selected
interpreter, arguments, isolated execution and exit status before runtime code.

The vendored-library registry controls use the real prepared helper without
site packages. They cover explicit checkout paths, `srcroot`, home expansion,
Unicode/spaces/apostrophes, missing libraries, malformed registry input and
missing preparation, including unrelated dotted and quoted repository keys.
Plain names such as `nan`, `inf`, `true` and `null` remain strings rather
than undergoing value coercion; decoded duplicate keys still refuse.
The pure YAML controls retain literal quotes inside plain paths and keys,
quoted comment/comma/escape semantics, and rejection of unterminated quotes.
The native fixtures retain UTF-8-BOM registry bytes; a document-leading BOM
is ignored without stripping a literal BOM from a quoted key.
Quoted registry paths retain YAML hexadecimal and eight-digit Unicode escapes
without PyYAML; invalid escapes refuse rather than selecting a different path.
Raw and materialized fixtures write explicit LF and CRLF bytes respectively,
so host text-writer translation cannot invalidate the preservation assertion.
Vendored and checkout precedence, source-qualified
missing-dependency refusal and optional common-checkout fallback remain intact.
Registry and caller environment are preserved; the fixtures acquire no
interpreter, create no application runtime and start no service or engine.
The registry child uses the existing native capture owner with a 30-second
deadline and three-second cleanup reserve. The POSIX counterpart already uses
the prepared helper and the same stdlib-capable YAML reader.

Run the lightweight source adapter through the bounded plugin test runner:

```text
tools/run-tests payload-invocation --test-file tests/test_index_bootstrap_source.py --allow-explicit-tiers
```

The adapter exports the original tests and fixture without installing Index's
unrelated application dependencies or pooling native processes. The path-gated
`python-selection-native.yml` mixed-Python job requires all 86 controls, with
separate 43-case assertions and output directories for each host. Each host
retains two repeated bootstrap-reader reports and two repeated registry-reader
reports, distinguishing helper 3.11.18 from application-runtime selection.
Those offline measurements do not qualify full installation, CPU, desktop
observation or latency tails.

Serial batches retain at most seven copied fixtures; the worker count and
deadlines are unchanged.
All prior native controls remain required.
