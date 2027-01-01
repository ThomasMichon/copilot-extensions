# ruff: noqa: F401,F821
# Executed into installation_context.py's shared module globals.
from __future__ import annotations

RUNTIME_DEPLOYMENT_SCHEMA = "copilot-extensions.runtime-deployment"
RUNTIME_DEPLOYMENT_FILE = "runtime-deployment.json"
RUNTIME_PROFILE_RECOVERY = (
    "Runtime profile intent requires a profile-aware construction lifecycle; "
    "ordinary plugin publication cannot ignore it."
)


def _runtime_download_origins(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > 256:
        _fail("runtimeProfiles.downloadOrigins must be a bounded JSON array.")
    result = []
    for origin in value:
        if (
            not isinstance(origin, str) or not origin.isascii() or len(origin) > 2048
            or any(character.isspace() or ord(character) < 32 for character in origin)
            or "\\" in origin
        ):
            _fail("runtimeProfiles.downloadOrigins requires exact HTTPS origins.")
        try:
            parsed = urlsplit(origin)
            host, port = parsed.hostname, parsed.port
            if (
                parsed.scheme != "https" or not host
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or port == 0
            ):
                raise ValueError
            if ":" in host:
                if re.fullmatch(r"[0-9a-f:]+", host) is None:
                    raise ValueError
                ipaddress.IPv6Address(host)
                host = "[" + host + "]"
            elif not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            ):
                raise ValueError
            canonical = "https://" + host
            if port is not None and port != 443:
                canonical += ":" + str(port)
        except ValueError:
            _fail("runtimeProfiles.downloadOrigins requires exact HTTPS origins.")
        if canonical in result:
            _fail("runtimeProfiles.downloadOrigins contains duplicate origins.")
        result.append(canonical)
    return sorted(result)


def _runtime_profile_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not set(value) <= {
        "allowSourceFallback", "backend", "downloadOrigins",
    }:
        _fail("runtimeProfiles has unsupported settings.")
    result = dict(value)
    if "allowSourceFallback" in result and not isinstance(result["allowSourceFallback"], bool):
        _fail("runtimeProfiles.allowSourceFallback must be a JSON boolean.")
    if "backend" in result and (
        not isinstance(result["backend"], str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", result["backend"]) is None
    ):
        _fail("runtimeProfiles.backend must be an explicit opaque capability reference.")
    if "downloadOrigins" in result:
        result["downloadOrigins"] = _runtime_download_origins(result["downloadOrigins"])
    return result


def _runtime_profile_selection(
    settings: Mapping[str, Any], *, backend: str | None,
    retained_backend: str | None, existing_installation: bool,
) -> dict[str, Any]:
    settings = _runtime_profile_settings(settings)
    for selection in (backend, retained_backend):
        if selection is not None:
            _runtime_profile_settings({"backend": selection})
    if not isinstance(existing_installation, bool):
        _fail("existing_installation must be a boolean.")
    configured = settings.get("backend")
    if backend is not None and configured is not None and backend != configured:
        _fail("Explicit runtime backend conflicts with the installation-owned policy.")
    selected = backend or configured or retained_backend
    if selected is None:
        if existing_installation:
            _fail("An unprofiled runtime requires an explicit migration capability.")
        selected = "cpu"
    result = {
        "preferArtifact": True,
        "allowSourceFallback": settings.get("allowSourceFallback", True),
        "backend": selected,
    }
    if settings.get("downloadOrigins"):
        result["downloadOrigins"] = settings["downloadOrigins"]
    return result


def _deployment_owner(
    resolution: Mapping[str, Any], arguments: Mapping[str, Any],
) -> dict[str, Any]:
    src_args = {k: arguments[k] for k in ("payload_root", "plugin_id", "copilot_home", "project_root", "source_descriptor", "marketplace_key", "environment", "durable_home") if k in arguments}
    if (spr := arguments.get("source_payload_root")) is not None:
        e0 = src_args.get("environment")
        src_args.update(payload_root=spr, environment={k: v for k, v in (os.environ if e0 is None else e0).items() if k != "COPILOT_PLUGIN_ROOT"})
    provenance = resolve_payload_source(**src_args)
    if (
        not (
            resolution["status"] == "ready"
            or (resolution["status"] == "deactivation-required"
                and resolution["actualMode"] == "namespaced")
        )
        or resolution["actualMode"] not in {"legacy", "namespaced"}
        or provenance["marketplaceId"] != resolution["marketplaceId"]
        or provenance["pluginId"] != resolution["pluginId"]
    ):
        _fail("Runtime deployment requires a resolved installation owner.")
    return {
        "sourceFingerprint": provenance["sourceFingerprint"],
        "pluginId": resolution["pluginId"],
        "mode": resolution["actualMode"],
        "runtimeRoot": resolution["runtimeRoot"],
        "environment": resolution["environment"],
    }


def _deployment_policy(
    path: Path, resolution: Mapping[str, Any], arguments: Mapping[str, Any],
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "state": "missing",
        "managed": False,
        "allowPluginPublication": True,
        "reason": "deployment-default-standalone",
        "owner": None,
        "diagnostic": None,
        "recovery": None,
    }
    try:
        path.lstat()
    except FileNotFoundError:
        return result
    except OSError as error:
        result["diagnostic"] = str(error)
    result.update(
        state="invalid", managed=None, allowPluginPublication=False,
        reason="deployment-policy-invalid",
        recovery="Repair the installation-owned runtime deployment policy explicitly.",
    )
    if result["diagnostic"] is not None:
        return result
    try:
        # Do not canonicalize the leaf before inspecting it: that would turn
        # an injected policy symlink into an apparently ordinary JSON file.
        content = _read_regular_file_bytes(
            path, label="Runtime deployment policy", require_stable_identity=True,
        )
        policy = json.loads(
            content.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys,
        )
        if not isinstance(policy, Mapping):
            _fail("Runtime deployment policy must be a JSON object.")
        if _exact_property(policy, "schema") != RUNTIME_DEPLOYMENT_SCHEMA:
            _fail("Runtime deployment policy has an invalid schema.")
        version = _exact_property(policy, "version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            _fail("Runtime deployment policy version must be a positive integer.")
        if version > 1:
            result.update(
                state="unsupported", reason="deployment-policy-version-unsupported",
                diagnostic=f"Runtime deployment policy version {version} is unsupported.",
            )
            return result
        required = {"schema", "version", "owner", "managed"}
        if not required <= set(policy) or not set(policy) <= required | {"runtimeProfiles"}:
            _fail("Runtime deployment policy has missing or unsupported fields.")
        profiles = (
            _runtime_profile_settings(_exact_property(policy, "runtimeProfiles"))
            if "runtimeProfiles" in policy else None
        )
        managed = _exact_property(policy, "managed")
        if not isinstance(managed, bool):
            _fail("Runtime deployment policy managed must be a JSON boolean.")
        owner = _exact_property(policy, "owner")
        expected = _deployment_owner(resolution, arguments)
        if not isinstance(owner, Mapping) or dict(owner) != expected:
            _fail("Runtime deployment policy belongs to another installation or environment.")
        result.update(
            state="valid", managed=managed,
            allowPluginPublication=not managed and profiles is None,
            reason=(
                "deployment-managed" if managed else
                "runtime-profile-consumer-required" if profiles is not None else
                "deployment-explicit-standalone"
            ),
            owner=expected,
            recovery=(
                "Use explicit installation management to install or update this runtime; "
                "plugin bootstrap and first use may not publish it."
                if managed else RUNTIME_PROFILE_RECOVERY if profiles is not None else None
            ),
        )
        if profiles is not None:
            result["runtimeProfiles"] = profiles
    except (InstallationContextError, OSError, UnicodeError, json.JSONDecodeError) as error:
        result["diagnostic"] = str(error)
    return result


@_validation_scope
def resolve_runtime_deployment(**arguments: Any) -> dict[str, Any]:
    """Read plugin-publication policy without selecting, installing or authorizing a runtime."""
    try:
        mode_args = (
            {k: v for k, v in arguments.items() if k != "source_payload_root"}
            if "source_payload_root" in arguments else arguments
        )
        resolution = resolve_installation_mode(**mode_args)
    except OSError as error:
        _fail(f"Cannot resolve runtime deployment installation: {error}")
    runtime_root = resolution["runtimeRoot"]
    if runtime_root is None:
        # An unattributed standalone legacy bootstrap still has a governed
        # legacy root. Inspect its policy too; missing provenance must never
        # turn an existing managed/invalid policy into a standalone default.
        runtime_root = resolution["legacy"]["root"]
    policy = _deployment_policy(
        Path(runtime_root) / RUNTIME_DEPLOYMENT_FILE, resolution, arguments,
    )
    return {**resolution, "deployment": policy}


@_validation_scope
def resolve_runtime_profile_policy(
    *, backend: str | None = None, retained_backend: str | None = None,
    existing_installation: bool = False, **arguments: Any,
) -> dict[str, Any]:
    """Read owner-bound selection intent, not record approval or permission to install."""
    resolution = resolve_runtime_deployment(**arguments)
    deployment = resolution["deployment"]
    result: dict[str, Any] = {
        "status": "blocked", "reason": "runtime-profile-owner-unresolved",
        "owner": None, "selection": None, "policyId": None,
    }
    if resolution["status"] != "ready" or resolution.get("reason") == "activation-required":
        return {**resolution, "runtimeProfiles": result}
    if deployment["state"] not in {"missing", "valid"}:
        result["reason"] = deployment["reason"]
        return {**resolution, "runtimeProfiles": result}
    owner = _deployment_owner(resolution, arguments)
    selection = _runtime_profile_selection(
        deployment.get("runtimeProfiles", {}), backend=backend,
        retained_backend=retained_backend, existing_installation=existing_installation,
    )
    identity = {
        "schema": "copilot-extensions.runtime-profile-policy", "version": 1,
        "owner": owner, "selection": selection,
        "managed": deployment["managed"],
        "allowPluginPublication": deployment["allowPluginPublication"],
        "profileAwarePublicationRequired": "runtimeProfiles" in deployment,
    }
    digest = hashlib.sha256(json.dumps(
        identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")).hexdigest()
    result.update(
        status="ready", reason="runtime-profile-policy-resolved",
        owner=owner, selection=selection, policyId=f"sha256:{digest}",
    )
    return {**resolution, "runtimeProfiles": result}


_P_SHA40 = re.compile(r"[0-9a-f]{40}", flags=re.ASCII)
_P_ERR = (InstallationContextError, OSError, ValueError)
_UPSTREAM_DEF = NormalizedSource("github", "github:thomasmichon/copilot-extensions", "")
_DIRK, _PF, _CE, _MM = {"directory", "local"}, "promoted-footprint", "copilot-extensions", "main-marketplace"
_lj, _pe, _pr, _sp, _fq, _wi, _cp = _is_link_or_junction, paths_equal, _property, _string_property, _path_is_fully_qualified, path_is_within, canonical_path


def _ex(p: Path) -> bool: return os.path.lexists(p)
def _sv1(d: Any, s: str) -> bool: return isinstance(d, Mapping) and _pr(d, "schema") == s and type(_pr(d, "version")) is int and _pr(d, "version") == 1
def _srel(v: Any) -> bool: return isinstance(v, str) and bool(v) and v == v.strip() and not any(ord(c) < 32 or ord(c) == 127 for c in v) and not v.startswith(("/", "\\")) and "\\" not in v and ":" not in v
def _lkey(p: Path) -> str: return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _wunl(b: Path, pts: Sequence[str], *, cf: bool = False) -> Path | None:
    c = b
    for p in pts:
        c = c / p
        if _lj(c) or (cf and _ex(c / ".changefiles")): return None
    return c


def _ochain(p: Path) -> bool:
    if ".." in p.parts: return False
    c = Path(os.path.abspath(str(p)))
    while not _lj(c):
        if c.parent == c: return True
        c = c.parent
    return False


def _opj(d: Path) -> bool:
    for r in (("plugin.json",), (".github", "plugin", "plugin.json"), (".claude-plugin", "plugin.json")):
        if (c := _wunl(d, r)) is None: return False
        if _ex(c): return c.is_file()
    return False


def _vmp(mp: Path, pid: str | None = None) -> bool:
    if _ex(mp / ".changefiles") or not mp.is_dir(): return False
    for r in ((".github", "plugin", "marketplace.json"), (".claude-plugin", "marketplace.json")):
        c = _wunl(mp, r)
        if c is None or (_ex(c) and not c.is_file()): return False
        if not _ex(c): continue
        try: doc = read_json(c)
        except _P_ERR: return False
        ps = _pr(doc, "plugins") if isinstance(doc, Mapping) else None
        if not isinstance(ps, list) or not ps: return False
        seen: set[str] = set()
        hit = False
        for e in ps:
            nm, s = (_sp(e, "name").strip(), _sp(e, "source")) if isinstance(e, Mapping) else ("", "")
            if not nm or nm in seen or not _srel(s): return False
            seen.add(nm)
            if pid and nm != pid: continue
            rp = PurePosixPath(s).parts
            pts = tuple(p for p in rp if p != ".")
            pd = _wunl(mp, pts) if pts and ".." not in rp else None
            if pd is None or not pd.is_dir() or not _wi(pd, mp) or not _opj(pd): return False
            hit = True
        return hit if pid else True
    return False


def _spdir(rt: Path, v: Any, *, mp: bool = True) -> Path | None:
    pts = PurePosixPath(v).parts if _srel(v) else ()
    c = _wunl(rt, pts, cf=True) if pts and not any(p in {".", ".."} for p in pts) else None
    r = _cp(c, must_exist=True) if c is not None and c.is_dir() and (not mp or _vmp(c)) else None
    return r if r is not None and _wi(r, rt) else None


def _droot(env: Mapping[str, str] | None, dh: str | os.PathLike[str] | None, *, mgr: bool = False) -> Path | None:
    e = os.environ if env is None else env
    ht = (e.get("USERPROFILE") or e.get("HOME")) if os.name == "nt" else e.get("HOME")
    h = Path(ht) if ht else Path.home()
    try: return _cp((h / f".{_CE}") if mgr else _default_durable_home(dh, h, e))
    except _P_ERR: return None


def _snew(d: Path) -> bool:
    s = d / "install-footprint"
    try:
        st = s.lstat()
        return _ochain(s) and stat.S_ISREG(st.st_mode) and st.st_size <= 32 and s.read_text(encoding="utf-8-sig").strip().lower() == "new"
    except (OSError, UnicodeError): return False


def _opdir(raw: Path, *, allow_ip: bool = False) -> Path | None:
    try: return _cp(raw, must_exist=True) if _fq(raw) and _ochain(raw) and raw.is_dir() and not _ex(raw / ".changefiles") and (allow_ip or not _ex(raw / ".local-promotion-in-progress.json")) else None
    except _P_ERR: return None


def _valid_pipeline_root(rt: Path, pid: str | None = None) -> bool:
    pp = rt / ".github/release-pipeline-state.json"
    if not _ex(pp) or _lj(pp.parent) or _lj(pp): return False
    st = read_json(pp)
    lp = _pr(st, "last_promotion") if isinstance(st, Mapping) else None
    return _sv1(st, f"{_CE}.release-pipeline-state") and _P_SHA40.fullmatch(_sp(lp, "dev_head") if isinstance(lp, Mapping) else "") is not None and _vmp(rt, pid)


def _rlpm(rt: Path) -> tuple[Mapping[str, Any], str, str] | None:
    p = rt / f"{_PF}.json"
    try: mf = read_json(p) if _ex(p) and _ochain(p) and p.is_file() else None
    except _P_ERR: return None
    c, t = (_sp(mf, "source_commit"), _sp(mf, "source_tree")) if isinstance(mf, Mapping) else ("", "")
    return (mf, c, t) if isinstance(mf, Mapping) and _sv1(mf, f"{_CE}.{_PF}") and _pr(mf, "kind") == "local-promotion" and _P_SHA40.fullmatch(c) and _P_SHA40.fullmatch(t) else None


def _poctx(env: Mapping[str, str] | None, dh: str | os.PathLike[str] | None) -> tuple[Path | None, Path | None, tuple[Path, ...], Path | None]:
    e = os.environ if env is None else env
    d = _droot(e, dh)
    em: tuple[Path | None, Path | None, tuple[Path, ...], Path | None] = (None, None, (), d)
    rt = e.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", "").strip()
    if not rt:
        if d is None or e.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE") == "1": return em
        ov = d / f"{_PF}-override.json"
        if _ex(ov):
            try:
                doc = read_json(ov) if _ochain(ov) and ov.is_file() else None
                rt = _sp(doc, "path").strip() if isinstance(doc, Mapping) and _sv1(doc, f"{_CE}.{_PF}-override") else ""
            except _P_ERR: return em
        elif _snew(d) and _ex(d / _MM): rt = str(d / _MM)
    fp = _opdir(Path(rt).expanduser()) if rt else None
    if fp is None: return em
    rr, al = Path(rt).expanduser(), []
    try:
        if _ex(fp / f"{_PF}.json"):
            if (p := _rlpm(fp)) is None: return em
            mf, c, t = p
            gr = _pr(mf, "generation_dir")
            if gr is not None and ((gp := _spdir(fp, gr, mp=False)) is None or _pe(gp, fp)): return em
            if (mp := _spdir(fp, _pr(mf, "marketplace_dir"))) is None or (gr is not None and _pe(mp, fp)): return em
            al.append(mp)
            if (pr := _pr(mf, "persistent_marketplace_dir")) is not None:
                if (pp := _spdir(fp, pr)) is None or _pe(pp, fp): return em
                al.append(pp)
            rp = fp / "marketplace-manifest.json"
            if _ex(rp) and not _lj(rp):
                try: rc = read_json(rp)
                except _P_ERR: rc = None
                if isinstance(rc, Mapping) and _pr(rc, "source_commit") == c and _pr(rc, "source_tree") == t and (cm := _spdir(fp, "marketplace")) is not None: al.append(cm)
        elif _valid_pipeline_root(fp): al.append(fp)
    except _P_ERR: return em
    return (rr, fp, tuple(al), d) if al else em


def _runl(raw: Path, rfp: Path, fp: Path) -> bool:
    if ".." in raw.parts: return False
    tks, c = {_lkey(rfp), _lkey(fp)}, Path(os.path.abspath(str(raw)))
    while not (_lj(c) or _ex(c / ".changefiles")):
        if _lkey(c) in tks: return True
        if c.parent == c: return False
        c = c.parent
    return False


def _vsmd(it: Mapping[str, Any], d: Path | None, *, ready: bool = True, pid: str | None = None) -> bool:
    s, rd = it["source"], it.get("rawDeclaredPath")
    if d is None or s.kind != "directory" or s.ref or not s.canonical.startswith("directory:") or not isinstance(rd, Path) or not _snew(d): return False
    rm = d / _MM
    try: return (mr := _opdir(rm, allow_ip=not ready)) is not None and _runl(rd, rm, mr) and _pe(Path(s.canonical[10:]), mr) and (not ready or _valid_pipeline_root(mr, pid))
    except _P_ERR: return False


def _smroot(it: Mapping[str, Any], roots: tuple[Path | None, ...], *, ready: bool = True, pid: str | None = None) -> Path | None:
    return next((r for r in roots if r is not None and _vsmd(it, r, ready=ready, pid=pid)), None)


def _sdir(v: Any, dd: Path) -> bool:
    s = _pr(v, "source") if isinstance(v, Mapping) else None
    p = _sp(s, "path") if isinstance(s, Mapping) else ""
    return isinstance(s, Mapping) and _sp(s, "source").strip().lower() in _DIRK and bool(p) and _fq(p) and _pe(p, dd)


def _read_ledger_json(p: Path, mb: int | None = None) -> Mapping[str, Any] | None:
    try:
        raw = _read_regular_file_bytes(p, label="Ledger", require_stable_identity=False, max_bytes=mb)
        if (mb is not None and len(raw) > mb) or raw.startswith(b"\xef\xbb\xbf"): return None
        def _ep(ps: list[tuple[str, Any]]) -> dict[str, Any]:
            o: dict[str, Any] = {}
            for k, v in ps:
                if k in o: _fail(f"Duplicate JSON key '{k}'.")
                o[k] = v
            return o
        def _cc(obj: Any, sk: bool = False) -> None:
            if isinstance(obj, dict):
                if not sk:
                    sn: dict[str, str] = {}
                    for k in obj:
                        if (lk := k.lower()) in sn and sn[lk] != k: _fail(f"Case-variant keys: '{sn[lk]}'/'{k}'.")
                        sn[lk] = k
                for k, v in obj.items(): _cc(v, os.name != "nt" and not sk and k == "entries")
            elif isinstance(obj, list):
                for it in obj: _cc(it)
        if not isinstance(doc := json.loads(raw.decode("utf-8"), object_pairs_hook=_ep), dict): return None
        _cc(doc); return doc
    except (*_P_ERR, UnicodeError, ValueError, RecursionError): return None


def _fledg(dr: Path | None, rel: str, sch: str, sp: Any, *, flat: bool = False, mb: int | None = None) -> Mapping[str, Any] | None:
    p = (dr / rel) if dr is not None else None
    try: ok = p is not None and _ochain(p) and p.is_file() and (mb is None or p.lstat().st_size <= mb)
    except OSError: return None
    doc = _read_ledger_json(p, mb) if ok and p is not None else None
    if not isinstance(doc, Mapping) or not _sv1(doc, sch): return None
    lk = _lkey(Path(sp)) if flat else ""
    def _m(c: str) -> bool: return (_lkey(Path(c)) == lk) if flat else _pe(c, sp)
    if isinstance(es := _pr(doc, "entries"), Mapping):
        return next((v for k, v in es.items() if isinstance(k, str) and _fq(k) and _m(k) and isinstance(v, Mapping)), None)
    raw = _sp(doc, "settings_path") if flat else ""
    return doc if raw and _fq(raw) and _m(raw) else None


def _sgh(a: NormalizedSource, b: NormalizedSource) -> bool:
    if a.ref or b.ref: return False
    def _gh(s: NormalizedSource) -> str:
        c = s.canonical.lower()
        return c[7:] if s.kind == "github" and c.startswith("github:") else (c[23:] if s.kind == "git" and c.startswith("git:https://github.com/") and re.fullmatch(r"[^/]+/[^/]+", c[23:]) else "")
    return bool(ga := _gh(a)) and ga == _gh(b)


def _msys_dirs(p: Path) -> tuple[str, ...]:
    if os.name != "nt" or len(p.drive) != 2 or p.drive[1] != ":": return ()
    out = [f"/{p.drive[0].lower()}/{p.as_posix()[3:]}"]
    for k in ("TMPDIR", "TEMP", "TMP"):
        if (tv := os.environ.get(k)):
            try:
                tp = _cp(tv, must_exist=False)
                if p.is_relative_to(tp): out.append("/tmp/" + p.relative_to(tp).as_posix())
            except _P_ERR: pass
    return tuple(dict.fromkeys(out))


def _has_dir_spec(c: str, ref: str, sr: Path, env: Mapping[str, str] | None, dh: str | os.PathLike[str] | None, pid: str | None) -> bool:
    idn = source_identity(NormalizedSource(kind="directory", canonical=c, ref=ref), _PROMOTED_MARKETPLACE_KEY)
    fp, mid = idn["fingerprint"], idn["marketplaceId"]
    for r in (sr, _droot(env, dh)):
        if r is None: continue
        try:
            if (ns := r / "marketplaces" / mid / "namespace.json").is_file() and validate_namespace_receipt(ns, r)["identity"]["fingerprint"] == fp: return True
        except _P_ERR: pass
        try:
            if pid and (dm := r.parent / f".{pid}" / "deploy-manifest.json").is_file() and _ochain(dm) and isinstance(cb := _pr(read_json(dm), "commandBinding"), Mapping) and _pr(cb, "sourceFingerprint") == fp and _pr(cb, "pluginId") == pid: return True
        except _P_ERR: pass
    return False


def _lsm(dd: Path, sp: Path, dr: Path | None, ch: Path, *, pid: str | None = None, env: Mapping[str, str] | None = None, dh: str | os.PathLike[str] | None = None) -> tuple[NormalizedSource, bool] | None:
    try:
        um = "promoted-user-marketplace"
        rec = _fledg(dr, f"agent-worktrees/{um}.json", f"{_CE}.{um}", sp, flat=True, mb=65536)
        if rec is None or not (_sdir(_pr(rec, "stamped_value"), dd) or (_pr(rec, "pending") is True and _sdir(_pr(rec, "pending_stamped_value"), dd))): return None
        hp, us = _pr(rec, "had_prior"), _pr(rec, "upstream_source")
        if us is not None:
            uk = _sp(us, "source").strip().lower() if isinstance(us, Mapping) else ""
            if uk in _DIRK:
                up = _sp(us, "path").strip()
                cp = _cp(up, must_exist=False) if up and _fq(up) and dr is not None and _ochain(Path(up)) else None
                if cp is None or dr is None or not _wi(cp, dr): return None
                ref, nat = _sp(us, "ref"), f"directory:{cp}"
                ms_hit = next((f"directory:{m}" for m in _msys_dirs(cp) if _has_dir_spec(f"directory:{m}", ref, dr, env, dh, pid)), None) if not _has_dir_spec(nat, ref, dr, env, dh, pid) else None
                return NormalizedSource(kind="directory", canonical=ms_hit or nat, ref=ref), hp is True
            return (normalize_source(us, ch), hp is True) if uk else None
        if hp is False: return _UPSTREAM_DEF, False
        if hp is True and isinstance(pv := _pr(rec, "prior_value"), Mapping) and isinstance(ps := _pr(pv, "source"), Mapping) and _sp(ps, "source").strip().lower() not in {"", *_DIRK}:
            return normalize_source(ps, ch), True
    except _P_ERR: pass
    return None


def _logical_standing_main_source(dd: Path, sp: Path, dr: Path | None, ch: Path) -> NormalizedSource | None:
    return r[0] if (r := _lsm(dd, sp, dr, ch)) is not None else None


def _has_dir_owner(mr: Path, sr: Path, env: Mapping[str, str] | None, dh: str | os.PathLike[str] | None, pid: str | None) -> bool:
    return _has_dir_spec(f"directory:{mr}", "", sr, env, dh, pid) or any(_has_dir_spec(f"directory:{m}", "", sr, env, dh, pid) for m in _msys_dirs(mr))


def _read_mkt_src(p: Path, k: str, u: bool) -> Mapping[str, Any] | None:
    if u:
        if not _ex(p): return None
        if _lj(p) or not p.is_file(): _fail(f"User settings '{p}' is unreadable or not a regular file.")
    elif not p.is_file(): return None
    tok, mtok = _ALLOW_JSON_BANNER.set(u), _MAX_JSON_BYTES.set(_MAX_SET_B if u else None)
    try: doc = read_json(p)
    finally: _ALLOW_JSON_BANNER.reset(tok); _MAX_JSON_BYTES.reset(mtok)
    if not isinstance(doc, Mapping): _fail(f"Settings '{p}' must be a JSON object.")
    if (mps := _pr(doc, "extraKnownMarketplaces")) is None: return None
    if not isinstance(mps, Mapping):
        if u: _fail(f"extraKnownMarketplaces must be an object in '{p}'.")
        return None
    if any(c != k and c.casefold() == k.casefold() for c in mps): _fail(f"JSON property conflicts with exact case '{k}' in '{p}'.")
    if k not in mps: return None
    if not isinstance(decl := mps[k], Mapping) or not isinstance(d := _pr(decl, "source"), Mapping): _fail(f"Marketplace '{k}' has no source in '{p}'.")
    return _powershell_source_descriptor(d) if _POWERSHELL_PATHS.get() else d


def _sminp(mr: Path, ch: Path, env: Mapping[str, str] | None, dh: str | os.PathLike[str] | None, pr: Path | None = None, pid: str | None = None) -> NormalizedSource | None:
    sp, sr0 = ch / "settings.json", (_droot(env, None, mgr=True), _droot(env, dh))
    if mr.name != _MM or not _ex(sp) or not any(r is not None and _snew(r) and _pe(mr, r / _MM) for r in sr0): return None
    if (d := _read_mkt_src(sp, _PROMOTED_MARKETPLACE_KEY, True)) is None: return None
    try:
        rt = _sp(d, "path")
        src = normalize_source(d, ch) if _sp(d, "source").strip().lower() in _DIRK and rt.strip() else None
        if src is None or src.ref or not src.canonical.startswith("directory:") or not _pe(Path(src.canonical[10:]), mr): return None
        rp, csp = Path(rt), _cp(sp)
        sr = _smroot({"source": src, "rawDeclaredPath": rp if rp.is_absolute() else ch / rp, "settingsPath": csp}, sr0, ready=True, pid=pid)
        if sr is None or (lr := _lsm(mr, csp, sr, ch, pid=pid, env=env, dh=dh)) is None or _has_dir_owner(mr, sr, env, dh, pid): return None
        if not lr[1] and pr is not None:
            try:
                ds = _get_declarations(_PROMOTED_MARKETPLACE_KEY, ch, pr, env, dh, pid)
                if ds and _sgh(lr[0], ds[0]["source"]): return cast(NormalizedSource, ds[0]["source"])
            except _P_ERR: pass
        return lr[0]
    except _P_ERR: return None


def _ivpo(it: Mapping[str, Any], rfp: Path | None, fp: Path | None, al: tuple[Path, ...], d: Path | None) -> bool:
    s, rd = it["source"], it.get("rawDeclaredPath")
    if not it.get("isProjectCopilotLocal") or fp is None or rfp is None or s.kind != "directory" or s.ref or not s.canonical.startswith("directory:") or not isinstance(rd, Path) or not _runl(rd, rfp, fp): return False
    dd = Path(s.canonical[10:])
    if any(_pe(dd, c) for c in al): return True
    gen = fp / "generations"
    if d is None or not gen.is_dir() or _lj(gen) or _lj(dd) or not dd.is_dir() or not _wi(dd, gen) or not _vmp(dd): return False
    try:
        rec = _fledg(d, f"agent-worktrees/{_PF}-overlays.json", f"{_CE}.{_PF}-overlays", it["settingsPath"])
        return rec is not None and _pr(rec, "marketplace") == _PROMOTED_MARKETPLACE_KEY and _sdir(_pr(rec, "value"), dd)
    except _P_ERR: return False
