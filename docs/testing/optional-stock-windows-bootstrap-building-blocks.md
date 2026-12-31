# Optional stock Windows bootstrap building blocks

Select `bootstrap_file_guard`, `bootstrap_file_trust`, `bootstrap_path_guard`,
`bootstrap_drive_map` or `bootstrap_canonical_path` in `agent-codespaces`
through the bounded plugin runner. These repository-only helpers are not
distributed or enabled by the existing bootstrap selector. Native tests use
64-bit Windows PowerShell and PowerShell Core for the file guard and WinTrust.
Unsupported Core binding shapes must refuse before native library loading.
Linux runs the portable source contract with
explicit native skips.

The trust packet requires an existing official PSF-signed Python executable.
Set `EVALUATOR_BOOTSTRAP_TEST_PYTHON` to that file if the test interpreter's base
executable is not suitable. Tests copy it into a disposable fixture and never
execute the copy. They query the actual retained file's signature, including
unsigned/modified and mismatched pathname/handle controls, repeated state
closure, error cleanup and native-module identity refusals. Each captured,
windowless PowerShell child has a 20-second timeout within the runner's finite
Job/process boundary. No compiler, interpreter acquisition, foreign DLL load,
production registration or desktop positive control is part of this packet.

Core trust controls observe the actual typed record passed to the existing
by-reference WinTrust method. The native output's state handle must reach
cleanup even when a test proxy throws after the real verification call.
Additional release-error controls throw only after the actual owned library
reference is freed. Both cases must emit zero success objects and release
their temporary guard references before the shell exits.
Signer/provider success does not establish native dependency-search policy.
The loader controls pass through to the actual stock wrappers while checking
the System32 path, null reserved argument, `0x800` value and edition-specific
integer type. Free must receive that exact owned module reference; completed
load/free counts must agree before the consumer observes success.
The public NativeLibrary load API is not a supported replacement for the
flag-preserving CoreLib wrapper.

The guard packet runs sharing, no-follow, identity and failure/release controls
on both shell editions. Core-only final-path controls exercise the existing
managed `char[]` wrapper on the exact retained file/directory handle with a
bounded buffer. Synthetic native-error/length/termination controls test error
propagation and zero output; they are not additional native-call qualification.
Closing the exact handle in the same child must succeed before that host exits.

The ancestor guard retains the drive-root directory and every addressed
component, with a 128-component limit checked before opening anything. Its
controls cover file/directory leaves, ancestor rename exclusion, junction
refusal, reverse-order release and complete cleanup after an open or release
failure. Both guard forms reject non-root trailing separators before native
binding, including existing file/directory inputs; the drive root remains a
valid directory leaf. This is retained ancestor custody, not canonical-name,
short-name, drive-mapping or source admission.

The canonical-path candidate consumes one current mapping only when it names a
direct physical volume, then uses internally derived `GLOBALROOT` addresses
for every retained open, fixed-drive query and long-name check. It never uses
the mutable DOS address again. Existing handles reject reparse points and
wrong kinds; the actual long name must match every component, including
ancestors. Reserved device names and wildcards refuse before bindings.
The stock find record is copied into bounded owned memory because Core's name
getter returns a non-boxable span. Its `SafeFindHandle` uses `FindClose`; both
search and memory resources close before any name is returned. Tests distinguish
actual physical opens and short-name refusals from synthetic mapping changes,
malformed records and release errors. The pass-through memory observer tracks
live allocations, not all previously freed addresses; a deterministic recycled
address control retains double-free and unknown-address refusal. An actual short-name control skips
explicitly when the fixture volume has no short names; that is not qualification
of short-name refusal on that host. Stock normalization can expand an existing
alias and reject the original input before opening anything. Separate controls
retain that full-path refusal and isolate the post-open long-name defense with
an unexpanded-input validation control; the actual alias and physical lookups
remain native. That injected normalization case is not an actual DOS-remap race.
This unused helper does not establish
interpreter startup, source admission or a complete bootstrap handoff.

The current-drive query calls existing stock declarations without defining or
removing a DOS mapping. Windows PowerShell uses the existing StringBuilder
declaration, whose marshaler exposes the current first string but not the
native MULTI_SZ tail. Core passes owned UTF-16 buffers through the existing
raw-pointer declaration using reflection's IntPtr conversion, without emitting
an interop type or delegate. Its raw thunk does not capture native last error;
zero results must report that diagnostic limit, not a stale error code.
Controls check the fixed 32768-code-unit bound, actual pointer/argument
forwarding, current-versus-prior mapping semantics and release before any
consumer-visible result. Synthetic failures cover malformed output, partial
allocation, invocation and post-free errors. Malformed drive inputs, including
trailing newline, NUL and Unicode line-separator data, must fail before binding
and emit no result. A current mapping is a snapshot,
not proof that a drive is canonical or unchanged.

```text
tools/run-tests agent-codespaces -k bootstrap_file_trust --timeout 600 --plugin-timeout 600
```

These controls do not establish the full prerequisite-to-helper admission,
canonical path/drive/source closure, complete PowerShell Core prerequisite
support, production headlessness or any compiled-caller replacement.
