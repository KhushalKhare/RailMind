"""Frontend <-> API contract: the TypeScript types and mock fixtures in frontend/src use exactly the field names
of the published OpenAPI document (docs/openapi.json). Pure file parsing, no Node.js needed."""
from __future__ import annotations

import json
import re

import pytest

from qa_support import PROJECT_ROOT

FRONTEND = PROJECT_ROOT / "frontend"
OPENAPI = PROJECT_ROOT / "docs" / "openapi.json"
TYPES = FRONTEND / "src" / "api" / "types.ts"
FIELD = re.compile(r"^\s*(?:readonly\s+)?([A-Za-z_][A-Za-z0-9_]*)\??\s*:", re.M)


def _spec() -> dict:
    assert OPENAPI.is_file(), "docs/openapi.json is not published yet (backend stream)"
    return json.loads(OPENAPI.read_text(encoding="utf-8"))


def _components(spec: dict) -> dict[str, set[str]]:
    return {n: set((s.get("properties") or {})) for n, s in spec.get("components", {}).get("schemas", {}).items()}


def _top_level_fields(body: str) -> set[str]:
    """Field names at brace depth 0 of an interface body (nested inline object types are skipped)."""
    flat, depth = [], 0
    for ch in body:
        if ch in "{[(<":
            depth += 1
        elif ch in "}])>":
            depth -= 1
        elif depth == 0:
            flat.append(ch)
            continue
        flat.append(" " if depth else ch)
    text = "".join(flat).replace(";", "\n")
    return {m.group(1) for m in FIELD.finditer(text)}


def ts_interfaces(src: str) -> dict[str, set[str]]:
    out, parents = {}, {}
    for m in re.finditer(r"export interface (\w+)(?:\s+extends\s+(\w+))?\s*\{", src):
        i, depth = m.end(), 1
        while depth:
            depth += {"{": 1, "}": -1}.get(src[i], 0)
            i += 1
        out[m.group(1)] = _top_level_fields(src[m.end():i - 1])
        if m.group(2):
            parents[m.group(1)] = m.group(2)
    for child, parent in parents.items():
        out[child] |= out.get(parent, set())
    return out


def test_typescript_interfaces_match_openapi_schemas():
    assert TYPES.is_file(), "frontend/src/api/types.ts missing"
    comps = _components(_spec())
    ifaces = ts_interfaces(TYPES.read_text(encoding="utf-8"))
    shared = sorted(set(ifaces) & set(comps))
    for name in ("DisruptionEventIn", "DisruptionOut", "RunOut", "RunResultOut", "ApprovalDecisionOut",
                 "ApprovalIn", "ResumeIn"):
        assert name in shared, f"{name} missing in types.ts or openapi.json"
    mismatches = {n: {"ts_only": sorted(ifaces[n] - comps[n]), "api_only": sorted(comps[n] - ifaces[n])}
                  for n in shared if ifaces[n] != comps[n]}
    assert not mismatches, mismatches


def _mock_files():
    return sorted(p for p in (FRONTEND / "src").rglob("*") if p.is_file() and "mock" in p.name.lower()
                  and p.suffix in {".json", ".ts", ".tsx"} and ".test." not in p.name)


def test_mock_fixtures_only_use_contract_field_names():
    files = _mock_files()
    assert files, "no frontend mock fixtures found (frontend/src/**/mock*)"
    comps = _components(_spec())
    known = set().union(*comps.values()) | {"error", "code", "message", "request_id", "details"}
    # affected_connections.items are passed through "as the tool reports" (contract): the tool's own keys
    known |= set(re.findall(r'"([a-z_]+)":', (PROJECT_ROOT / "src" / "railmind" / "tools" / "disruption.py")
                            .read_text(encoding="utf-8")))
    unknown = {}
    for f in files:
        text = f.read_text(encoding="utf-8")
        if f.suffix == ".json":
            keys: set[str] = set()

            def walk(o):
                if isinstance(o, dict):
                    keys.update(o)
                    for v in o.values():
                        walk(v)
                elif isinstance(o, list):
                    for v in o:
                        walk(v)
            walk(json.loads(text))
        else:   # object-literal keys in TS fixtures: `key: value` at the start of a line or after { or ,
            keys = set(re.findall(r"(?:^|[{,])\s*([a-z][a-z0-9_]*)\s*:(?!:)", text, re.M))
            keys = {k for k in keys if "_" in k or k in known}       # skip TS keywords/locals heuristically
        bad = sorted(k for k in keys - known if "_" in k)
        if bad:
            unknown[str(f.relative_to(PROJECT_ROOT))] = bad
    assert not unknown, unknown


def test_browser_bundle_never_holds_the_api_key():
    """VITE_* variables are bundled: none may carry a key, and the client must not set X-API-Key itself."""
    for env in FRONTEND.glob(".env*"):
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("VITE_"):
                name = line.split("=", 1)[0]
                assert not re.search(r"KEY|SECRET|TOKEN|PASSWORD", name, re.I), f"{env.name}: {name}"
    for src in (FRONTEND / "src").rglob("*.ts*"):
        text = src.read_text(encoding="utf-8")
        assert not re.search(r"""["']X-API-Key["']\s*[:,]""", text, re.I), f"{src} sets X-API-Key in the browser"
        assert "RAILMIND_API_KEY" not in text, src
