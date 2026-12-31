# Construction-source inventory

With Python 3.11 or newer, `tools/run-python tools/construction_inventory.py` reads the
tracked Python projects,
canonical marketplace and `standalone_consumers.py` roster without constructing
or launching any runtime. It records declared package/Python requirements,
optional dependency group names and script bindings. Products and optional
extras are not assumed to be separate environments; canonical and identified
vendored libraries remain construction inputs.

`--root` binds every ownership declaration to that requested checkout. Its
standalone roster is read as an immutable literal tuple, never imported or
executed; mutable, missing, computed or ambiguous declarations are refused.

Plugin-owned Python projects below a plugin root are declared with
`additionalPythonProjects` in that plugin's manifest, using plugin-relative
`pyproject.toml` paths. Missing, duplicate or escaping declarations are refused.
This inert source-owner declaration does not select or install an environment.
Resolved project locations must stay within their owning plugin/product root
and cannot acquire multiple owners through path aliases.

Exit `1` reports unclassified Python projects, including nested projects and
fixtures that have no established source-owner classification. Exit `2` reports
invalid, missing, duplicate or escaping source declarations. Exit `0` means only
that source-owner classification is complete: `runtime_qualification` remains
`not-performed`. Actual environment composition, selected production profiles,
native interpreter matrix, canonical construction/launch actions and bootstrap/
build closure still require classification and execution. This diagnostic is
not a configured-feed CI or promotion gate.

Run `tools/run-python -m unittest discover -s tools -p test_construction_inventory.py -v`
for its local contracts. The real CLI control creates a private Git fixture and
checks the actual tracked-tree invocation and nonzero unknown-owner result.
That native subprocess control is separate from eligible-unit promotion
evidence; this change does not add it to the admitted unit packet or alter CI.
