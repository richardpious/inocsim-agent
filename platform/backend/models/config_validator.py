"""Static BookSim configuration validator grounded in booksim_config.cpp and config.l."""

from collections import OrderedDict
import os
import re
from typing import Any

from paths import get_project_root

_STR_FIELD_RE = re.compile(r'AddStrField\s*\(\s*"([^"]+)"\s*,\s*"([^"]*)"\s*\)')
_INT_FIELD_RE = re.compile(r'_int_map\s*\[\s*"([^"]+)"\s*\]\s*=\s*([^;]+);')
_FLOAT_FIELD_RE = re.compile(r'_float_map\s*\[\s*"([^"]+)"\s*\]\s*=\s*([^;]+);')

_INT_VAL_RE = re.compile(r"^-?[0-9]+$")
_FLOAT_VAL_RE = re.compile(r"^-?(?:[0-9]*\.[0-9]+(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+)$")
_BRACE_VAL_RE = re.compile(r"^\{[A-Za-z0-9_\-\.\{\,\}]+\}$")
_STR_VAL_RE = re.compile(r"^[A-Za-z_\-/\.][A-Za-z0-9_\-/\.\+\{\,\}]*$")
_KEY_RE = re.compile(r"^[A-Za-z_\-/\.][A-Za-z0-9_\-/\.\+\{\,\}]*$")

VALID_TOPOLOGIES = frozenset({
    "torus",
    "mesh",
    "cmesh",
    "fly",
    "qtree",
    "tree4",
    "fattree",
    "flatfly",
    "anynet",
    "dragonflynew",
})

_MAX_SCHEMA_CACHE = 32
_SCHEMA_CACHE: OrderedDict[tuple[str, float], dict[str, set[str]]] = OrderedDict()


def _load_schema(username: str | None = None, project_root: str | None = None) -> dict[str, set[str]]:
    """Parse parameter names and allowed value types from booksim_config.cpp."""
    root = project_root or get_project_root()
    candidates = []
    if username:
        candidates.append(os.path.join(root, "logs", username, "booksim", "src", "booksim_config.cpp"))
    candidates.append(os.path.join(root, "booksim", "src", "booksim_config.cpp"))

    config_cpp = next((p for p in candidates if os.path.isfile(p)), None)
    if not config_cpp:
        return {}

    key = (config_cpp, os.path.getmtime(config_cpp))
    if key in _SCHEMA_CACHE:
        _SCHEMA_CACHE.move_to_end(key)
        return _SCHEMA_CACHE[key]

    with open(config_cpp, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

    schema: dict[str, set[str]] = {}
    for match in _STR_FIELD_RE.finditer(text):
        schema.setdefault(match.group(1), set()).add("string")
    for match in _INT_FIELD_RE.finditer(text):
        schema.setdefault(match.group(1), set()).add("int")
    for match in _FLOAT_FIELD_RE.finditer(text):
        schema.setdefault(match.group(1), set()).add("float")

    while len(_SCHEMA_CACHE) >= _MAX_SCHEMA_CACHE:
        _SCHEMA_CACHE.popitem(last=False)
    _SCHEMA_CACHE[key] = schema
    return schema


def _classify_value(val: str) -> str | None:
    """Classify a raw value token matching booksim/src/config.l."""
    if _INT_VAL_RE.match(val):
        return "int"
    if _FLOAT_VAL_RE.match(val):
        return "float"
    if _BRACE_VAL_RE.match(val):
        return "string"
    if _STR_VAL_RE.match(val):
        return "string"
    return None


def _resolve_network_file(
    raw_name: str,
    config_path: str | None,
    username: str | None,
    session_name: str | None,
    project_root: str,
) -> bool:
    candidates: list[str] = []
    if config_path:
        candidates.append(os.path.join(os.path.dirname(config_path), raw_name))
    if username and session_name:
        candidates.append(os.path.join(project_root, "logs", username, session_name, "configs", raw_name))
        candidates.append(os.path.join(project_root, "logs", username, session_name, raw_name))
    candidates.append(os.path.join(project_root, "configs", raw_name))
    candidates.append(os.path.join(project_root, raw_name))
    return any(os.path.isfile(os.path.normpath(c)) for c in candidates)


def _issue(line: int | None, field: str | None, message: str) -> dict[str, Any]:
    return {"line": line, "field": field, "message": message}


def validate_booksim_config(
    config_text: str,
    *,
    config_path: str | None = None,
    username: str | None = None,
    session_name: str | None = None,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Validate a BookSim .cfg text for syntax, schema/types, and semantic constraints."""
    root = project_root or get_project_root()
    schema = _load_schema(username=username, project_root=root)

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    values: dict[str, tuple[str, str, int]] = {}  # field -> (raw_val, kind, lineno)

    # Strip // comments while preserving line numbers and split into ';'-terminated statements.
    buf = ""
    stmt_start_line: int | None = None
    for lineno, raw_line in enumerate(config_text.splitlines(), start=1):
        code = raw_line.split("//", 1)[0]
        if "%" in code and not buf.strip():
            # Catch MATLAB/TeX-style comments that BookSim's lexer rejects.
            idx = code.find("%")
            if code[:idx].strip() == "":
                errors.append(_issue(lineno, None, "BookSim only supports '//' comments, not '%'."))
                continue
        if "/*" in code or "*/" in code:
            errors.append(_issue(lineno, None, "BookSim only supports '//' comments, not '/* ... */'."))
            continue

        remaining = code
        while ";" in remaining:
            before, remaining = remaining.split(";", 1)
            chunk = (buf + " " + before).strip() if buf else before.strip()
            line_for_stmt = stmt_start_line if stmt_start_line is not None else lineno
            buf = ""
            stmt_start_line = None
            if not chunk:
                continue

            if "=" not in chunk:
                errors.append(_issue(line_for_stmt, None, f"Invalid statement '{chunk}'; expected 'key = value;'."))
                continue

            key, raw_val = chunk.split("=", 1)
            key = key.strip()
            raw_val = raw_val.strip()

            if not _KEY_RE.match(key):
                errors.append(_issue(line_for_stmt, key or None, f"Invalid parameter name '{key}'."))
                continue
            if not raw_val:
                errors.append(_issue(line_for_stmt, key, f"Missing value for parameter '{key}'."))
                continue

            # Reject trailing '%' inline comment inside value.
            if "%" in raw_val:
                errors.append(
                    _issue(line_for_stmt, key, f"Invalid inline '%' comment on '{key}'; use '//' instead.")
                )
                continue

            kind = _classify_value(raw_val)
            if kind is None:
                is_quoted = (
                    len(raw_val) >= 2
                    and raw_val[0] == raw_val[-1]
                    and raw_val[0] in ("'", '"')
                )
                if is_quoted and key == "network_file":
                    raw_val = raw_val[1:-1].strip()
                    kind = "string"
                    warnings.append(
                        _issue(line_for_stmt, key, "Remove quotes around 'network_file' (BookSim expects unquoted strings).")
                    )
                elif is_quoted:
                    errors.append(
                        _issue(line_for_stmt, key, f"BookSim does not support quoted string values ({key} = {raw_val};).")
                    )
                    continue
                else:
                    errors.append(
                        _issue(line_for_stmt, key, f"Invalid value '{raw_val}' for parameter '{key}'.")
                    )
                    continue

            if schema:
                allowed = schema.get(key)
                if not allowed:
                    errors.append(_issue(line_for_stmt, key, f"Unknown BookSim parameter '{key}'."))
                    continue
                if kind not in allowed:
                    allowed_str = " | ".join(sorted(allowed))
                    errors.append(
                        _issue(
                            line_for_stmt,
                            key,
                            f"Type mismatch for '{key}': got {kind} ('{raw_val}'), expected {allowed_str}.",
                        )
                    )
                    continue

            if key in values:
                warnings.append(
                    _issue(line_for_stmt, key, f"Duplicate assignment for '{key}' (overrides line {values[key][2]}).")
                )
            values[key] = (raw_val, kind, line_for_stmt)

        if remaining.strip():
            if stmt_start_line is None:
                stmt_start_line = lineno
            buf = (buf + " " + remaining.strip()).strip() if buf else remaining.strip()

    if buf.strip():
        errors.append(
            _issue(stmt_start_line, None, f"Missing trailing ';' on statement: '{buf.strip()}'.")
        )

    # --- Semantic & cross-field checks ---
    def _get_str(name: str) -> str | None:
        return values[name][0] if name in values else None

    def _get_num(name: str) -> float | None:
        if name not in values:
            return None
        try:
            return float(values[name][0])
        except ValueError:
            return None

    topo = _get_str("topology")
    routing = _get_str("routing_function")
    num_vcs = _get_num("num_vcs")
    n_dim = _get_num("n")
    c_val = _get_num("c")

    if topo is not None and topo not in VALID_TOPOLOGIES:
        errors.append(
            _issue(
                values["topology"][2],
                "topology",
                f"Unknown topology '{topo}'. Valid options: {', '.join(sorted(VALID_TOPOLOGIES))}.",
            )
        )

    if topo == "cmesh":
        if c_val is not None and c_val != 4:
            errors.append(_issue(values["c"][2], "c", f"cmesh requires c = 4 (got {int(c_val)})."))
        if n_dim is not None and n_dim > 2:
            errors.append(_issue(values["n"][2], "n", f"cmesh requires n <= 2 (got {int(n_dim)})."))

    if topo == "dragonflynew":
        if n_dim is not None and n_dim != 1:
            errors.append(_issue(values["n"][2], "n", f"dragonflynew requires n = 1 (got {int(n_dim)})."))
        if routing == "dim_order":
            warnings.append(
                _issue(values["routing_function"][2], "routing_function", "dragonflynew should use 'minimal' or 'ugal', not 'dim_order'.")
            )

    if topo == "torus" and routing == "dim_order" and num_vcs is not None and num_vcs < 2:
        errors.append(
            _issue(values["num_vcs"][2], "num_vcs", f"torus with dim_order requires num_vcs >= 2 to prevent deadlock (got {int(num_vcs)}).")
        )

    if topo == "fattree" and routing == "dest_tag":
        errors.append(
            _issue(values["routing_function"][2], "routing_function", "fattree does not support 'dest_tag'; use 'nca' or 'anca'.")
        )

    if topo == "anynet":
        net_file = _get_str("network_file")
        if not net_file:
            errors.append(_issue(values["topology"][2], "network_file", "topology 'anynet' requires 'network_file'."))
        elif not _resolve_network_file(net_file, config_path, username, session_name, root):
            errors.append(
                _issue(values["network_file"][2], "network_file", f"Network file '{net_file}' was not found.")
            )

    if routing == "min_adapt" and num_vcs is not None:
        if num_vcs < 2:
            errors.append(_issue(values["num_vcs"][2], "num_vcs", "Adaptive routing ('min_adapt') requires num_vcs >= 2."))
        elif num_vcs < 4:
            warnings.append(
                _issue(values["num_vcs"][2], "num_vcs", "Adaptive routing ('min_adapt') recommends num_vcs >= 4.")
            )

    for positive_int in ("k", "n", "num_vcs", "vc_buf_size", "packet_size", "sample_period"):
        val = _get_num(positive_int)
        if val is not None and val < 1:
            errors.append(_issue(values[positive_int][2], positive_int, f"'{positive_int}' must be >= 1 (got {values[positive_int][0]})."))

    inj = _get_num("injection_rate")
    if inj is not None:
        if inj <= 0 or inj > 1.0:
            errors.append(
                _issue(values["injection_rate"][2], "injection_rate", f"'injection_rate' must be in (0, 1.0] (got {values['injection_rate'][0]}).")
            )
        elif inj >= 0.8:
            warnings.append(
                _issue(values["injection_rate"][2], "injection_rate", f"High injection_rate ({values['injection_rate'][0]}) may saturate quickly.")
            )

    vcd_start = _get_num("vcd_trace_start")
    vcd_end = _get_num("vcd_trace_end")
    if vcd_start is not None and vcd_end is not None and vcd_end >= 0 and vcd_end < vcd_start:
        errors.append(
            _issue(values["vcd_trace_end"][2], "vcd_trace_end", "'vcd_trace_end' must be >= 'vcd_trace_start'.")
        )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
    }


def validate_booksim_config_file(
    config_path: str,
    *,
    username: str | None = None,
    session_name: str | None = None,
    project_root: str | None = None,
) -> dict[str, Any]:
    """Read and validate a BookSim .cfg file from disk."""
    with open(config_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    return validate_booksim_config(
        text,
        config_path=config_path,
        username=username,
        session_name=session_name,
        project_root=project_root,
    )

