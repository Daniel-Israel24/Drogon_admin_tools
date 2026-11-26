#!/usr/bin/env python3
"""
Standalone Drogon project inspector/documentation generator.

Generates:
  README.md
  controllers/AboutCtrl.h and .cc
  views/About.csp
  static/about/about.css
  .drogon-admin/project-manifest.json
  .drogon-admin/documentation-report.json

No third-party Python dependencies. Does not connect to a live database.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from html import escape
from pathlib import Path
import re, html, sys
import shutil
import hashlib
from dataclasses import dataclass, asdict, field
from typing import Any, Iterable
from collections import Counter, defaultdict

# ============================================================
# Exceptions
# ============================================================
class GeneratorError(Exception):
    """Base exception for generator failures."""


class DiscoveryError(GeneratorError):
    """Raised when required project metadata cannot be discovered."""


class ConfigurationError(GeneratorError):
    """Raised when a configuration file is invalid."""
# ============================================================
# Data structures
# ============================================================
@dataclass
class ApiRoute:
    controller: str
    handler: str
    path: str
    methods: list[str]
    source_file: str

    @property
    def method(self) -> str | None:
        """Compatibility with code expecting a single HTTP method."""
        return self.methods[0].upper() if self.methods else None

    @property
    def http_method(self) -> str | None:
        return self.method

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

@dataclass
class ModelField:
    name: str
    cpp_type: str = ""
    sql_type: str = ""
    length: int = 0
    primary_key: bool = False
    auto_increment: bool = False
    not_null: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ModelInfo:
    name: str
    table_name: str
    primary_key: str
    fields: list[ModelField] = field(default_factory=list)
    model_header: str = ""
    model_source: str = ""
    controller: str = ""
    controller_header: str = ""
    controller_source: str = ""
    admin_slug: str = ""
    api_base: str = ""
    routes: list[ApiRoute] = field(default_factory=list)

    @property
    def api_routes(self) -> list[ApiRoute]:
        """Compatibility alias used by admin_gen.py."""
        return self.routes

    @api_routes.setter
    def api_routes(self, value: list[ApiRoute]) -> None:
        self.routes = value

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "table_name": self.table_name,
            "primary_key": self.primary_key,
            "fields": [item.to_dict() for item in self.fields],
            "model_header": self.model_header,
            "model_source": self.model_source,
            "controller": self.controller,
            "controller_header": self.controller_header,
            "controller_source": self.controller_source,
            "admin_slug": self.admin_slug,
            "api_base": self.api_base,
            "routes": [route.to_dict() for route in self.routes],
        }
# ============================================================
# General helpers
# ============================================================
def slugify(value: str) -> str:
    """
    Convert a model name to a URL-friendly admin slug.

    BookAuthors -> book_authors
    UserProfile -> user_profile
    HTTPRequests -> http_requests

    This function MUST NOT be used to construct REST API routes.
    """
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    value = re.sub(r"[^a-zA-Z0-9]+", "_", value)
    return value.strip("_").lower()


def unique_view_name(generator: str, component: str) -> str:
    """Produce globally unique CSP filenames."""
    generator = re.sub(r"[^A-Za-z0-9]", "", generator)
    component = re.sub(r"[^A-Za-z0-9]", "", component)

    if not generator or not component:
        raise GeneratorError("Invalid CSP view name.")

    return f"{generator}{component}View.csp"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
# ============================================================
# JSON configuration
# ============================================================
def strip_json_comments(source: str) -> str:
    """
    Remove // and /* */ comments while preserving quoted strings.

    Supports JSON files with C/C++-style comments.
    Does not treat // inside URLs or string values as comments.
    """
    result: list[str] = []
    i = 0
    in_string = False
    escaped = False

    while i < len(source):
        char = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""

        if in_string:
            result.append(char)

            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False

            i += 1
            continue

        if char == '"':
            in_string = True
            result.append(char)
            i += 1
            continue

        if char == "/" and nxt == "/":
            i += 2
            while i < len(source) and source[i] not in "\r\n":
                i += 1
            continue

        if char == "/" and nxt == "*":
            i += 2
            while i + 1 < len(source):
                if source[i] == "*" and source[i + 1] == "/":
                    i += 2
                    break
                i += 1
            else:
                raise ConfigurationError("Unterminated block comment.")

            continue

        result.append(char)
        i += 1

    return "".join(result)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default

    try:
        source = strip_json_comments(
            path.read_text(encoding="utf-8-sig")
        )
        return json.loads(source)
    except (json.JSONDecodeError, OSError) as exc:
        raise ConfigurationError(
            f"Cannot load JSON configuration {path}: {exc}"
        ) from exc


def save_json(
    path: Path,
    data: Any,
    *,
    dry_run: bool = False,
    backup: bool = True,
    force: bool = False,
) -> bool:
    content = json.dumps(
        data,
        indent=4,
        ensure_ascii=False,
    ) + "\n"

    return write_file(
        path,
        content,
        dry_run=dry_run,
        backup=backup,
        force=force,
    )
# ============================================================
# Safe file generation
# ============================================================
def write_file(
    path: Path,
    content: str,
    *,
    dry_run: bool = False,
    backup: bool = True,
    force: bool = False,
) -> bool:
    """
    Write generated content safely.

    Returns True if the file would be or was changed.

    Existing files are backed up before replacement.
    A caller can use force=False to avoid replacing customized files.
    """
    ensure_directory(path.parent)

    if path.exists():
        old_content = path.read_text(encoding="utf-8")

        if old_content == content:
            return False

        if not force:
            raise GeneratorError(
                f"Refusing to overwrite existing file: {path}. "
                "Use --force to replace it."
            )

        if dry_run:
            return True

        if backup:
            backup_path = path.with_suffix(path.suffix + ".bak")

            if not backup_path.exists():
                shutil.copy2(path, backup_path)

    if dry_run:
        return True

    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(path)

    return True


def copy_template(
    source: Path,
    destination: Path,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> bool:
    if not source.is_file():
        raise GeneratorError(f"Template not found: {source}")

    return write_file(
        destination,
        source.read_text(encoding="utf-8"),
        dry_run=dry_run,
        force=force,
    )
# ============================================================
# C++ parsing helpers
# ============================================================
def remove_cpp_comments(source: str) -> str:
    """
    Remove C++ comments while preserving string and character literals.
    """
    result: list[str] = []
    i = 0
    state = "normal"
    quote = ""

    while i < len(source):
        char = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""

        if state == "string":
            result.append(char)

            if char == "\\" and i + 1 < len(source):
                result.append(source[i + 1])
                i += 2
                continue

            if char == quote:
                state = "normal"

            i += 1
            continue

        if state == "line":
            if char in "\r\n":
                result.append(char)
                state = "normal"
            i += 1
            continue

        if state == "block":
            if char == "*" and nxt == "/":
                state = "normal"
                i += 2
            else:
                if char in "\r\n":
                    result.append(char)
                i += 1
            continue

        if char in ('"', "'"):
            state = "string"
            quote = char
            result.append(char)
            i += 1
            continue

        if char == "/" and nxt == "/":
            state = "line"
            i += 2
            continue

        if char == "/" and nxt == "*":
            state = "block"
            i += 2
            continue

        result.append(char)
        i += 1

    return "".join(result)


def split_cpp_arguments(source: str) -> list[str]:
    """
    Split a C++ macro argument list without splitting nested expressions.
    """
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    escaped = False

    for char in source:
        if quote:
            current.append(char)

            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""

            continue

        if char in ('"', "'"):
            quote = char
            current.append(char)
            continue

        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1

        if char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)

    if current:
        parts.append("".join(current).strip())

    return parts


def find_macro_calls(source: str, macro: str) -> list[list[str]]:
    """
    Find macro invocations such as ADD_METHOD_TO(...).

    Supports multiline invocations and nested parentheses.
    """
    clean = remove_cpp_comments(source)
    results: list[list[str]] = []
    pattern = re.compile(rf"\b{re.escape(macro)}\s*\(")

    for match in pattern.finditer(clean):
        start = match.end()
        depth = 1
        quote = ""
        escaped = False
        i = start

        while i < len(clean) and depth:
            char = clean[i]

            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = ""
                i += 1
                continue

            if char in ('"', "'"):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1

            i += 1

        if depth != 0:
            continue

        arguments = clean[start:i - 1]
        results.append(split_cpp_arguments(arguments))

    return results
# ============================================================
# REST controller discovery
# ============================================================
HTTP_METHODS = {
    "Get", "Post", "Put", "Delete", "Patch",
    "Options", "Head", "Any",
}


def discover_api_routes(controller_header: Path) -> list[ApiRoute]:
    """
    Read ADD_METHOD_TO declarations from a generated controller header.

    Route paths are copied from the controller. They are never inferred
    from model names or admin slugs.
    """
    source = controller_header.read_text(encoding="utf-8")
    class_match = re.search(
        r"\bclass\s+(Restful[A-Za-z0-9_]+Ctrl)\s*:",
        remove_cpp_comments(source),
    )

    if not class_match:
        return []

    controller = class_match.group(1)
    routes: list[ApiRoute] = []

    for args in find_macro_calls(source, "ADD_METHOD_TO"):
        if len(args) < 3:
            continue

        handler_match = re.search(
            rf"\b{re.escape(controller)}::([A-Za-z_]\w*)",
            args[0],
        )
        path_match = re.search(r'"((?:\\.|[^"\\])*)"', args[1])

        if not handler_match or not path_match:
            continue

        methods = [
            method for method in re.findall(r"\b[A-Za-z_]\w*\b", args[2])
            if method in HTTP_METHODS
        ]

        if not methods:
            continue

        routes.append(
            ApiRoute(
                controller=controller,
                handler=handler_match.group(1),
                path=bytes(path_match.group(1), "utf-8").decode(
                    "unicode_escape"
                ),
                methods=methods,
                source_file=str(controller_header),
            )
        )

    return routes


def infer_crud_routes(routes: Iterable[ApiRoute]) -> dict[str, Any]:
    """
    Map handler names to API operations.

    This is based on actual handler names and routes, not guessed slugs.
    """
    result: dict[str, Any] = {}

    for route in routes:
        handler = route.handler.lower()

        if handler == "get":
            result["list"] = route.path
        elif handler in ("create", "createone"):
            result["create"] = route.path
        elif handler in ("getone", "getbyid"):
            result["retrieve"] = route.path
        elif handler in ("update", "updateone"):
            result["update"] = route.path
        elif handler in ("delete", "deleteone"):
            result["delete"] = route.path

    return result
# ============================================================
# ORM model discovery
# ============================================================
def read_cpp_file(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""

    try:
        return remove_cpp_comments(
            path.read_text(encoding="utf-8-sig")
        )
    except OSError as exc:
        raise DiscoveryError(
            f"Cannot read C++ file {path}: {exc}"
        ) from exc


def matching_brace(source: str, opening_index: int) -> int:
    """
    Find the closing brace corresponding to an opening brace.

    Braces inside string and character literals are ignored.
    The source should already have C++ comments removed.
    """
    if opening_index >= len(source) or source[opening_index] != "{":
        raise ValueError("opening_index must point to '{'.")

    depth = 0
    quote = ""
    escaped = False

    for index in range(opening_index, len(source)):
        char = source[index]

        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue

        if char in ('"', "'"):
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1

            if depth == 0:
                return index

    raise DiscoveryError("Unmatched brace in C++ source.")


def extract_namespace_body(
    source: str,
    namespace_name: str,
) -> str | None:
    """
    Extract a namespace body, including its nested namespace contents.
    """
    pattern = re.compile(
        rf"\bnamespace\s+{re.escape(namespace_name)}\s*\{{"
    )

    match = pattern.search(source)

    if not match:
        return None

    opening_index = source.find("{", match.start())
    closing_index = matching_brace(source, opening_index)

    return source[opening_index + 1:closing_index]


def find_model_class_name(header_source: str) -> str | None:
    """
    Find a concrete class declared inside namespace drogon_model.

    Example accepted structure:

        namespace drogon_model {
            namespace sqlite3 {
                class Authors {
                    ...
                };
            }
        }

    The parser deliberately ignores classes outside drogon_model.
    """
    model_namespace = extract_namespace_body(
        header_source,
        "drogon_model",
    )

    if model_namespace is None:
        return None

    class_pattern = re.compile(
        r"\bclass\s+([A-Za-z_]\w*)\b[^;{}]*\{",
        re.DOTALL,
    )

    match = class_pattern.search(model_namespace)

    return match.group(1) if match else None


def discover_model_identity(
    model_header: Path,
    model_source: Path | None = None,
) -> dict[str, str]:
    """
    Identify a Drogon ORM model from its header and source.

    The model class must be declared inside namespace drogon_model.
    Table and primary-key definitions may be in either file.
    """
    header = read_cpp_file(model_header)

    if not header:
        raise DiscoveryError(
            f"Cannot read ORM model header: {model_header}"
        )

    name = find_model_class_name(header)

    if not name:
        raise DiscoveryError(
            f"No ORM class found inside namespace drogon_model "
            f"in {model_header}"
        )

    source = read_cpp_file(model_source)
    combined = header + "\n" + source

    table_match = re.search(
        r'\btableName\s*=\s*"([^"]+)"',
        combined,
    )

    primary_match = re.search(
        r'\bprimaryKeyName\s*=\s*"([^"]+)"',
        combined,
    )

    return {
        "name": name,
        "table_name": table_match.group(1) if table_match else "",
        "primary_key": primary_match.group(1) if primary_match else "",
    }


def discover_model_fields(
    model_source: Path,
    model_header: Path | None = None,
) -> list[ModelField]:
    """
    Parse Drogon ORM metaData_ entries from the model header and source.

    Expected conventional metadata entry:

        {
            "column",
            "cpp_type",
            "sql_type",
            length,
            flag1,
            flag2,
            flag3
        }
    """
    source = (
        read_cpp_file(model_header)
        + "\n"
        + read_cpp_file(model_source)
    )

    metadata_match = re.search(
        r"\bmetaData_\s*\[\s*\]\s*=\s*\{(.*?)\}\s*;",
        source,
        re.DOTALL,
    )

    if not metadata_match:
        return []

    fields: list[ModelField] = []

    # entry_pattern = re.compile(
    #     r'\{\s*"([^"]+)"\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,'
    #     r'\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\}'
    # )

    entry_pattern = re.compile(
        r'\{\s*"([^"]+)"\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,'
        r'\s*(\d+)\s*,\s*(true|false|[01])\s*,'
        r'\s*(true|false|[01])\s*,'
        r'\s*(true|false|[01])\s*\}',
        re.IGNORECASE,
    )

    def parse_flag(value: str) -> bool:
        return value.lower() in ("true", "1")

    for match in entry_pattern.finditer(metadata_match.group(1)):
        (
            name,
            cpp_type,
            sql_type,
            length,
            flag1,
            flag2,
            flag3,
        ) = match.groups()

        fields.append(
            ModelField(
                name=name,
                cpp_type=cpp_type,
                sql_type=sql_type,
                length=int(length),
                primary_key=parse_flag(flag1),
                auto_increment=parse_flag(flag2),
                not_null=parse_flag(flag3),
            )
        )

    return fields


def discover_model(
    model_header: Path,
    model_source: Path | None = None,
) -> ModelInfo:
    identity = discover_model_identity(
        model_header,
        model_source,
    )

    fields = discover_model_fields(
        model_source or Path("__missing_model_source__"),
        model_header,
    )

    primary_key = identity["primary_key"]

    if primary_key:
        for item in fields:
            if item.name == primary_key:
                item.primary_key = True

    return ModelInfo(
        name=identity["name"],
        table_name=identity["table_name"],
        primary_key=primary_key,
        fields=fields,
        model_header=str(model_header),
        model_source=str(model_source) if model_source else "",
        admin_slug=slugify(identity["name"]),
    )
# ============================================================
# Project discovery
# ============================================================
def find_model_source(header: Path) -> Path | None:
    """Find the source file paired with a model header."""
    for extension in (".cc", ".cpp", ".cxx"):
        candidate = header.with_suffix(extension)

        if candidate.is_file():
            return candidate

    return None


def find_project_files(
    project_root: Path,
    model_dir: Path | None = None,
) -> tuple[list[Path], list[Path]]:
    """
    Find ORM model headers under model_dir and REST controller headers
    throughout project_root.

    Restful*CtrlBase is excluded.
    """
    project_root = project_root.resolve()

    if model_dir is None:
        model_dir = project_root / "models"
    elif not model_dir.is_absolute():
        model_dir = project_root / model_dir

    model_dir = model_dir.resolve()

    if not model_dir.is_dir():
        raise DiscoveryError(
            f"ORM model directory does not exist: {model_dir}"
        )

    model_headers: list[Path] = []
    controller_headers: list[Path] = []

    # Search model headers only inside the configured model directory.
    for pattern in ("*.h", "*.hpp"):
        for header in model_dir.rglob(pattern):
            source = find_model_source(header)

            try:
                identity = discover_model_identity(header, source)
            except (DiscoveryError, OSError):
                continue

            model_headers.append(header)

    # Search REST controller headers throughout the project.
    for pattern in ("*.h", "*.hpp"):
        for header in project_root.rglob(pattern):
            name = header.stem

            if not (
                name.startswith("Restful")
                and name.endswith("Ctrl")
                and not name.endswith("CtrlBase")
            ):
                continue

            controller_headers.append(header)

    return (
        sorted(set(model_headers)),
        sorted(set(controller_headers)),
    )


def discover_project(
    project_root: Path,
    model_dir: Path | None = None,
    include_relationships: bool = True,
) -> list[ModelInfo]:
    """
    Discover ORM models and associate matching REST controllers.

    ORM discovery is restricted to model_dir.
    Controller discovery searches project_root.

    include_relationships is accepted for compatibility with admin_gen.py.
    Relationship parsing is not implemented in this discovery function;
    this function does not read model.json.
    """
    project_root = project_root.resolve()

    if model_dir is None:
        model_dir = project_root / "models"
    elif not model_dir.is_absolute():
        model_dir = project_root / model_dir

    model_dir = model_dir.resolve()

    model_headers, controller_headers = find_project_files(
        project_root,
        model_dir,
    )

    controllers: dict[
        str,
        tuple[Path, Path, list[ApiRoute]]
    ] = {}

    for header in controller_headers:
        match = re.fullmatch(
            r"Restful(.+)Ctrl",
            header.stem,
        )

        if not match:
            continue

        model_name = match.group(1)
        source = find_model_source(header)

        if source is None:
            continue

        controllers[model_name] = (
            header,
            source,
            discover_api_routes(header),
        )

    models: list[ModelInfo] = []

    for header in model_headers:
        source = find_model_source(header)

        model = discover_model(
            header,
            source,
        )

        controller_data = controllers.get(model.name)

        if controller_data:
            ctrl_header, ctrl_source, routes = controller_data

            model.controller = f"Restful{model.name}Ctrl"
            model.controller_header = str(ctrl_header)
            model.controller_source = str(ctrl_source)
            model.routes = routes

            crud = infer_crud_routes(routes)
            model.api_base = crud.get("list", "")

        models.append(model)

    return models
# ============================================================
# Generation manifest
# ============================================================
def load_manifest(path: Path) -> dict[str, Any]:
    return load_json(path, default={
        "version": 1,
        "generated_files": {},
        "models": {},
    })


def update_manifest(
    path: Path,
    generated_files: Iterable[Path],
    models: Iterable[ModelInfo],
    *,
    dry_run: bool = False,
    force: bool = False,
) -> None:
    manifest = load_manifest(path)

    for file_path in generated_files:
        if file_path.exists():
            manifest["generated_files"][str(file_path)] = {
                "sha256": sha256_file(file_path),
            }
        elif dry_run:
            manifest["generated_files"][str(file_path)] = {
                "sha256": None,
                "pending": True,
            }

    manifest["models"] = {
        model.name: model.to_dict()
        for model in models
    }

    save_json(
        path,
        manifest,
        dry_run=dry_run,
        backup=True,
        force=force,
    )
# ============================================================
# Validation
# ============================================================
def validate_unique_view_names(items: Iterable[Any]) -> None:
    """
    Validate generated CSP view names.

    Accepts either literal CSP filenames or ModelInfo objects.
    """
    seen: set[str] = set()

    for item in items:
        if isinstance(item, str):
            name = item
        else:
            model_name = getattr(item, "name", None)

            if not model_name:
                raise GeneratorError(
                    f"Cannot determine CSP view name from {item!r}"
                )

            name = unique_view_name(
                "AdminModel",
                model_name,
            )

        if not name.endswith(".csp"):
            raise GeneratorError(
                f"Invalid CSP filename: {name}"
            )

        if name in seen:
            raise GeneratorError(
                f"CSP filename collision: {name}"
            )

        seen.add(name)


def validate_model_api(model: ModelInfo) -> list[str]:
    """
    Return warnings rather than silently inventing missing endpoints.
    """
    warnings: list[str] = []

    if not model.controller:
        warnings.append("No matching generated REST controller.")

    if not model.api_base:
        warnings.append("No collection GET endpoint discovered.")

    if not model.primary_key:
        warnings.append("Primary key could not be discovered.")

    if not model.fields:
        warnings.append("No ORM metadata fields discovered.")

    crud = infer_crud_routes(model.routes)

    for operation in ("list", "create", "update", "delete"):
        if operation not in crud:
            warnings.append(f"Missing API operation: {operation}")

    return warnings

GENERATOR_NAME = "DrogonAdmin"
GENERATOR_VERSION = "2.0.0"
DEFAULT_CONFIG_NAME = "AdminConfig.json"
# ---------------------------------------------------------------------------
# Default configuration
# ---------------------------------------------------------------------------
def default_config() -> dict[str, Any]:
    """
    Return the default Admin configuration.

    The configuration is created only when it does not already exist.
    User modifications are never silently overwritten.
    """

    return {
        "generator": {
            "name": GENERATOR_NAME,
            "version": GENERATOR_VERSION,
        },

        "admin": {
            "enabled": True,
            "route_prefix": "/admin",
            "title": "Administration",
            "brand": "Drogon Admin",
            "theme": "dark",
            "items_per_page": 20,
            "search_enabled": True,
            "pagination_enabled": True,
            "show_dashboard": True,
        },

        "static": {
            "route": "/static",
            "directory": "static/admin",
            "url_prefix": "/static/admin",
        },

        "views": {
            "directory": "views/admin",
            "dashboard": "AdminDashboardView.csp",
            "model_prefix": "AdminModel",
        },

        "api": {
            "base_url": "",
            "request_timeout_seconds": 30,
            "credentials": "same-origin",
            "headers": {},
        },

        "models": {},

        "generation": {
            "generate_dashboard": True,
            "generate_model_pages": True,
            "generate_static_assets": True,
            "overwrite_generated_files": False,
        },
    }
# ---------------------------------------------------------------------------
# Configuration handling
# ---------------------------------------------------------------------------
def get_config_path(model_dir: Path) -> Path:
    return model_dir / DEFAULT_CONFIG_NAME


def create_config_if_missing(model_dir: Path) -> Path:
    """
    Create AdminConfig.json if absent.

    Existing configuration is deliberately left untouched.
    """

    model_dir.mkdir(parents=True, exist_ok=True)
    config_path = get_config_path(model_dir)

    if config_path.exists():
        print(f"[config] Preserving existing configuration: {config_path}")
        return config_path

    save_json(config_path, default_config())
    print(f"[config] Created default configuration: {config_path}")

    return config_path


def load_admin_config(
    model_dir: Path,
    *,
    no_relationships: bool = False,
) -> dict[str, Any]:
    """
    Load AdminConfig.json.

    This function does not read model.json.

    The no_relationships argument is accepted for a consistent generator
    interface. Relationship metadata is handled separately by discovery.
    """

    config_path = create_config_if_missing(model_dir)

    config = load_json(config_path)

    if not isinstance(config, dict):
        raise ConfigurationError(
            f"{config_path} must contain a JSON object."
        )

    return config


def ensure_config_sections(config: dict[str, Any]) -> dict[str, Any]:
    """
    Add missing default sections without replacing existing user settings.

    This allows newer generator versions to extend older configurations.
    """

    defaults = default_config()

    for section, default_values in defaults.items():
        if section not in config:
            config[section] = default_values
            continue

        if isinstance(default_values, dict):
            if not isinstance(config[section], dict):
                raise ConfigurationError(
                    f"Configuration section '{section}' must be an object."
                )

            for key, value in default_values.items():
                config[section].setdefault(key, value)

    return config
# ---------------------------------------------------------------------------
# Model configuration
# ---------------------------------------------------------------------------
def model_config_template(model: Any) -> dict[str, Any]:
    """
    Build the default Admin configuration for one discovered model.

    Expected model attributes from generators.common.ModelInfo:
        name
        table_name
        primary_key
        fields
        api_routes   ---> alias of routes
    """

    model_name = model.name
    model_slug = slugify(model_name)

    return {
        "enabled": True,
        "name": model_name,
        "label": model_name.replace("_", " "),
        "slug": model_slug,

        "table": model.table_name,
        "primary_key": model.primary_key,

        "admin_route": f"/admin/{model_slug}",

        # These are populated from discovered ADD_METHOD_TO declarations.
        # They must not be guessed from the model slug.
        "api": {
            "collection": None,
            "retrieve": None,
            "create": None,
            "update": None,
            "delete": None,
        },

        "display": {
            "list_fields": [],
            "detail_fields": [],
            "search_fields": [],
            "hidden_fields": (
                    [model.primary_key]
                    if model.primary_key
                    else []
                ),
        },

        "pagination": {
            "enabled": True,
            "limit": 20,
        },

        "filters": [],
        "relationships": [],
    }


def get_model_config(
    config: dict[str, Any],
    model: Any,
) -> dict[str, Any]:
    """
    Return or create configuration for a model.

    Existing user-defined values take precedence over defaults.
    """

    models_config = config.setdefault("models", {})

    if not isinstance(models_config, dict):
        raise ConfigurationError("'models' must be a JSON object.")

    model_name = model.name

    if model_name not in models_config:
        models_config[model_name] = model_config_template(model)

    model_config = models_config[model_name]

    if not isinstance(model_config, dict):
        raise ConfigurationError(
            f"Configuration for model '{model_name}' must be an object."
        )

    defaults = model_config_template(model)

    # Add missing top-level defaults.
    for key, value in defaults.items():
        model_config.setdefault(key, value)

    # Add missing API operation entries without overwriting user overrides.
    api_config = model_config.setdefault("api", {})

    if not isinstance(api_config, dict):
        raise ConfigurationError(
            f"models.{model_name}.api must be an object."
        )

    for operation, endpoint in defaults["api"].items():
        api_config.setdefault(operation, endpoint)

    return model_config
# ---------------------------------------------------------------------------
# REST route mapping
# ---------------------------------------------------------------------------
def route_methods(route: Any) -> list[str]:
    """Return all HTTP methods associated with a discovered route."""
    methods = getattr(route, "methods", None)

    if methods:
        return [str(method).upper() for method in methods]

    method = (
        getattr(route, "method", None)
        or getattr(route, "http_method", None)
    )

    if method:
        return [str(method).upper()]

    raise DiscoveryError(
        f"Discovered route has no HTTP method: {route!r}"
    )


def route_method(route: Any) -> str:
    """Compatibility helper returning the first available method."""
    methods = route_methods(route)
    return methods[0]


def route_path(route: Any) -> str:
    path = getattr(route, "path", None)

    if not path:
        raise DiscoveryError(
            f"Discovered route has no path: {route!r}"
        )

    return str(path)


def route_handler(route: Any) -> str:
    return str(
        getattr(route, "handler", None)
        or getattr(route, "function", None)
        or ""
    )



def identify_api_operations(
    routes: list[Any],
) -> dict[str, str | None]:
    """
    Identify CRUD endpoints from actual discovered controller declarations.

    A single route may expose multiple HTTP methods.
    Endpoint paths are never inferred from model slugs.
    """
    result: dict[str, str | None] = {
        "collection": None,
        "retrieve": None,
        "create": None,
        "update": None,
        "delete": None,
    }

    candidates: dict[str, list[tuple[int, str]]] = {
        key: [] for key in result
    }

    for route in routes:
        methods = route_methods(route)
        path = route_path(route)
        handler = route_handler(route).lower()

        for method in methods:

            if method == "GET" and "{" not in path:
                score = 10

                if "get" in handler or "list" in handler:
                    score += 5

                candidates["collection"].append((score, path))

            elif method == "GET" and "{" in path:
                score = 10

                if "getone" in handler or "get_one" in handler:
                    score += 10

                if "detail" in handler or "retrieve" in handler:
                    score += 5

                candidates["retrieve"].append((score, path))

            elif method == "POST":
                score = 10

                if "create" in handler or "new" in handler:
                    score += 10

                candidates["create"].append((score, path))

            elif method in ("PUT", "PATCH"):
                score = 10

                if "updateone" in handler or "update_one" in handler:
                    score += 15
                elif "update" in handler:
                    score += 10

                candidates["update"].append((score, path))

            elif method == "DELETE":
                score = 10

                if "deleteone" in handler or "delete_one" in handler:
                    score += 15
                elif "delete" in handler:
                    score += 10

                candidates["delete"].append((score, path))

    for operation, options in candidates.items():
        if options:
            options.sort(
                key=lambda item: item[0],
                reverse=True,
            )
            result[operation] = options[0][1]

    return result


def apply_api_discovery(
    model_config: dict[str, Any],
    model: Any,
) -> None:
    """
    Populate API configuration using discovered REST routes.

    Existing explicit endpoint overrides are preserved.
    """

    routes = list(getattr(model, "api_routes", []) or [])

    discovered = identify_api_operations(routes)

    api_config = model_config.setdefault("api", {})

    for operation, endpoint in discovered.items():
        if endpoint is None:
            continue

        # Only populate missing/empty configuration.
        # Explicit user endpoint overrides are preserved.
        if not api_config.get(operation):
            api_config[operation] = endpoint
# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def validate_admin_model(
    model: Any,
    model_config: dict[str, Any],
) -> list[str]:
    """
    Return warnings for incomplete model/API configuration.

    Missing CRUD operations are warnings rather than fatal errors.
    A read-only model can still be displayed in the Admin interface.
    """

    warnings: list[str] = []

    model_name = model.name
    api = model_config.get("api", {})

    if not api.get("collection"):
        warnings.append(
            f"{model_name}: no collection GET endpoint discovered."
        )

    if not api.get("retrieve"):
        warnings.append(
            f"{model_name}: no single-record GET endpoint discovered."
        )

    if not api.get("create"):
        warnings.append(
            f"{model_name}: no POST endpoint discovered; creation disabled."
        )

    if not api.get("update"):
        warnings.append(
            f"{model_name}: no PUT/PATCH endpoint discovered; editing disabled."
        )

    if not api.get("delete"):
        warnings.append(
            f"{model_name}: no DELETE endpoint discovered; deletion disabled."
        )

    if not getattr(model, "primary_key", None):
        warnings.append(
            f"{model_name}: primary key could not be determined."
        )

    return warnings


def validate_project_models(models: list[Any]) -> None:
    """
    Validate model metadata and ensure generated CSP filenames are unique.
    """

    validate_unique_view_names(models)

    for model in models:
        validate_model_api(model)
# ---------------------------------------------------------------------------
# Generation plan
# ---------------------------------------------------------------------------
def build_generation_plan(
    models: list[Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    """
    Build a deterministic plan for the controller and UI generators.

    No files other than AdminConfig.json are generated by this module.
    """

    plan: dict[str, Any] = {
        "generator": GENERATOR_NAME,
        "version": GENERATOR_VERSION,
        "dashboard": {
            "enabled": bool(
                config.get("generation", {}).get(
                    "generate_dashboard", True
                )
            ),
            "view": config.get("views", {}).get(
                "dashboard", "AdminDashboardView.csp"
            ),
        },
        "static": config.get("static", {}),
        "models": [],
    }

    for model in models:
        model_config = get_model_config(config, model)
        apply_api_discovery(model_config, model)

        model_slug = model_config.get("slug") or slugify(model.name)

        model_entry = {
            "name": model.name,
            "table": model.table_name,
            "primary_key": model.primary_key,
            "slug": model_slug,
            "admin_route": (
                config.get("admin", {}).get("route_prefix", "/admin").rstrip("/")
                + "/"
                + model_slug
            ),
            "view": unique_view_name(
                "AdminModel",
                model.name,
            ),
            "api": model_config.get("api", {}),
            "fields": [],
            "warnings": validate_admin_model(model, model_config),
        }

        # 
        for field in getattr(model, "fields", []) or []:
            model_entry["fields"].append({
                "name": field.name,
                "type": (
                    getattr(field, "cpp_type", None)
                    or getattr(field, "type", None)
                ),
                "column_type": (
                    getattr(field, "sql_type", None)
                    or getattr(field, "column_type", None)
                    or ""
                ),
                "length": getattr(field, "length", 0),
                "primary_key": bool(
                    getattr(field, "primary_key", False)
                ),
                "auto_increment": bool(
                    getattr(field, "auto_increment", False)
                ),
                "not_null": bool(
                    getattr(field, "not_null", False)
                ),
            })
        plan["models"].append(model_entry)

    return plan
# ---------------------------------------------------------------------------
# Configuration persistence
# ---------------------------------------------------------------------------
def save_updated_config(
    model_dir: Path,
    config: dict[str, Any],
) -> None:
    """
    Save discovered model and API metadata.

    Existing user configuration is backed up before replacement.
    """
    config_path = get_config_path(model_dir)

    save_json(
        config_path,
        config,
        backup=True,
        force=True,
    )
    static_path = model_dir.parent / "static" / "admin" / "config.json"
    save_json(static_path, config, force=True)

    print(
        f"[config] Updated discovered model/API metadata: {config_path}"
    )
# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate an API-backed Drogon Admin interface."
    )

    parser.add_argument(
        "--root",
        default=".",
        help="Drogon project root. Defaults to the current directory.",
    )

    parser.add_argument(
        "--model-dir",
        default="models",
        help="Model directory relative to project root.",
    )

    parser.add_argument(
        "--no-relationships",
        action="store_true",
        help=(
            "Disable relationship discovery. "
            "When enabled, model.json is not read or parsed."
        ),
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover models and print the generation plan without saving it.",
    )

    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List discovered models and their REST API endpoints.",
    )

    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return a non-zero exit code when a model has API warnings.",
    )

    return parser.parse_args()


def print_model_summary(plan: dict[str, Any]) -> None:
    print()
    print("=" * 72)
    print("DROGON ADMIN ÔÇö DISCOVERY SUMMARY")
    print("=" * 72)

    for model in plan["models"]:
        print()
        print(f"Model:       {model['name']}")
        print(f"Table:       {model['table']}")
        print(f"Primary key: {model['primary_key']}")
        print(f"Admin route: {model['admin_route']}")
        print(f"CSP view:    {model['view']}")

        print("API endpoints:")

        for operation, endpoint in model["api"].items():
            print(f"  {operation:12} {endpoint or '[not discovered]'}")

        if model["warnings"]:
            print("Warnings:")

            for warning in model["warnings"]:
                print(f"  - {warning}")

    print()
    print("=" * 72)


def main_admin_gen() -> int:
    args = parse_args()

    root = Path(args.root).resolve()
    model_dir = (root / args.model_dir).resolve()

    if not root.exists():
        print(f"[error] Project root does not exist: {root}", file=sys.stderr)
        return 1

    if not model_dir.exists():
        print(f"[error] Model directory does not exist: {model_dir}", file=sys.stderr)
        return 1

    try:
        # The relationship flag is passed to discovery. The discovery
        # implementation must not open model.json when it is False.
        models = discover_project(
            project_root=root,
            model_dir=model_dir,
            include_relationships=not args.no_relationships,
        )

        if not models:
            print("[warning] No Drogon ORM models were discovered.")
            return 0

        validate_project_models(models)

        config = load_admin_config(
            model_dir,
            no_relationships=args.no_relationships,
        )

        config = ensure_config_sections(config)

        plan = build_generation_plan(models, config)

        print_model_summary(plan)

        if args.list_models:
            return 0

        if args.dry_run:
            print("[dry-run] No generation files were written.")
            print(json.dumps(plan, indent=4))
            return 0

        save_updated_config(model_dir, config)

        print()
        print("[admin] Discovery and configuration completed.")
        print("[admin] Controller/UI generation is handled by the next stages.")

        has_warnings = any(
            model["warnings"] for model in plan["models"]
        )

        if args.strict and has_warnings:
            return 2

        return 0

    except (GeneratorError, DiscoveryError, ConfigurationError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    except Exception as exc:
        print(
            f"[unexpected error] {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1


HEADER_TEMPLATE = r'''#pragma once

#include <drogon/HttpController.h>
#include <drogon/HttpResponse.h>

#include <string>
#include <unordered_map>
#include <vector>

class AdminCtrl : public drogon::HttpController<AdminCtrl>
{
  public:
    METHOD_LIST_BEGIN
    ADD_METHOD_TO(AdminCtrl::dashboard, "/admin/", drogon::Get);
    ADD_METHOD_TO(AdminCtrl::modelPage, "/admin/{1}", drogon::Get);
    ADD_METHOD_TO(AdminCtrl::configuration, "/admin/config", drogon::Get);
    ADD_METHOD_TO(AdminCtrl::staticFile, "/static/admin/{1}", drogon::Get);
    METHOD_LIST_END

    void dashboard(
        const drogon::HttpRequestPtr &req,
        std::function<void(const drogon::HttpResponsePtr &)> &&callback);

    void modelPage(
        const drogon::HttpRequestPtr &req,
        std::function<void(const drogon::HttpResponsePtr &)> &&callback,
        const std::string &slug);

    void configuration(
        const drogon::HttpRequestPtr &req,
        std::function<void(const drogon::HttpResponsePtr &)> &&callback);

    void staticFile(
        const drogon::HttpRequestPtr &req,
        std::function<void(const drogon::HttpResponsePtr &)> &&callback,
        const std::string &filename);

  private:
    static const std::unordered_map<std::string, std::string> &modelViews();

    static const std::string &dashboardView();

    static const std::string &staticDirectory();

    static drogon::HttpResponsePtr notFound();

    static drogon::HttpResponsePtr badRequest(const std::string &message);
};
'''


def cpp_string(value: str) -> str:
    """Escape a Python string for a C++ string literal."""

    return json.dumps(str(value), ensure_ascii=False)


def make_model_view_map(models: list[dict[str, Any]]) -> str:
    lines = []

    for model in models:
        slug = model["slug"]
        view = model["view"]

        lines.append(
            f"        {{{cpp_string(slug)}, {cpp_string(view)}}}"
        )

    if not lines:
        return "{}"

    return "{\n" + ",\n".join(lines) + "\n    }"


def make_controller_source(
    config: dict[str, Any],
    models: list[dict[str, Any]],
) -> str:

    admin = config.get("admin", {})
    views = config.get("views", {})
    static_config = config.get("static", {})

    dashboard_view = views.get(
        "dashboard",
        "AdminDashboardView.csp",
    )

    static_directory = static_config.get(
        "directory",
        "static/admin",
    )

    route_prefix = admin.get("route_prefix", "/admin").rstrip("/")

    model_map = make_model_view_map(models)

    return r'''#include "AdminCtrl.h"

#include <drogon/drogon.h>

#include <algorithm>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <unordered_map>
#include <vector>

namespace
{
const std::string kDashboardView = ''' + cpp_string(dashboard_view) + r''';

const std::string kStaticDirectory = ''' + cpp_string(static_directory) + r''';

const std::string kRoutePrefix = ''' + cpp_string(route_prefix) + r''';

const std::string kAdminConfigPath = "models/AdminConfig.json";

std::string readFile(const std::filesystem::path &path)
{
    std::ifstream file(path, std::ios::binary);

    if (!file)
    {
        return {};
    }

    return std::string(
        std::istreambuf_iterator<char>(file),
        std::istreambuf_iterator<char>());
}

bool isSafeFilename(const std::string &filename)
{
    if (filename.empty())
    {
        return false;
    }

    if (filename == "." || filename == "..")
    {
        return false;
    }

    return filename.find('/') == std::string::npos &&
           filename.find('\\') == std::string::npos &&
           filename.find("..") == std::string::npos;
}

std::string mimeType(const std::string &filename)
{
    const auto dot = filename.find_last_of('.');

    if (dot == std::string::npos)
    {
        return "application/octet-stream";
    }

    std::string extension = filename.substr(dot);

    std::transform(
        extension.begin(),
        extension.end(),
        extension.begin(),
        [](unsigned char c)
        {
            return static_cast<char>(std::tolower(c));
        });

    if (extension == ".css")
        return "text/css; charset=utf-8";

    if (extension == ".js")
        return "application/javascript; charset=utf-8";

    if (extension == ".svg")
        return "image/svg+xml";

    if (extension == ".png")
        return "image/png";

    if (extension == ".jpg" || extension == ".jpeg")
        return "image/jpeg";

    if (extension == ".webp")
        return "image/webp";

    if (extension == ".ico")
        return "image/x-icon";

    if (extension == ".woff")
        return "font/woff";

    if (extension == ".woff2")
        return "font/woff2";

    return "application/octet-stream";
}
} // namespace


const std::unordered_map<std::string, std::string> &
AdminCtrl::modelViews()
{
    static const std::unordered_map<std::string, std::string> views =
        ''' + model_map + r''';

    return views;
}


const std::string &AdminCtrl::dashboardView()
{
    return kDashboardView;
}


const std::string &AdminCtrl::staticDirectory()
{
    return kStaticDirectory;
}


drogon::HttpResponsePtr AdminCtrl::notFound()
{
    auto response = drogon::HttpResponse::newHttpResponse();

    response->setStatusCode(drogon::k404NotFound);
    response->setContentTypeCode(drogon::CT_TEXT_HTML);
    response->setBody(
        "<!doctype html>"
        "<html><head><title>Not Found</title></head>"
        "<body><h1>404 - Admin resource not found</h1></body></html>");

    return response;
}


drogon::HttpResponsePtr AdminCtrl::badRequest(
    const std::string &message)
{
    Json::Value body;
    body["error"] = message;

    auto response = drogon::HttpResponse::newHttpJsonResponse(body);
    response->setStatusCode(drogon::k400BadRequest);

    return response;
}


void AdminCtrl::dashboard(
    const drogon::HttpRequestPtr &req,
    std::function<void(const drogon::HttpResponsePtr &)> &&callback)
{
    (void)req;

    callback(drogon::HttpResponse::newHttpViewResponse(
        dashboardView()));
}


void AdminCtrl::modelPage(
    const drogon::HttpRequestPtr &req,
    std::function<void(const drogon::HttpResponsePtr &)> &&callback,
    const std::string &slug)
{
    (void)req;

    const auto &views = modelViews();
    const auto iterator = views.find(slug);

    if (iterator == views.end())
    {
        callback(notFound());
        return;
    }

    callback(drogon::HttpResponse::newHttpViewResponse(
        iterator->second));
}


void AdminCtrl::configuration(
    const drogon::HttpRequestPtr &req,
    std::function<void(const drogon::HttpResponsePtr &)> &&callback)
{
    (void)req;

    const auto content = readFile(kAdminConfigPath);

    if (content.empty())
    {
        callback(notFound());
        return;
    }

    Json::Value parsed;
    Json::CharReaderBuilder builder;
    std::string errors;

    const auto *begin = content.data();
    const auto *end = begin + content.size();

    std::unique_ptr<Json::CharReader> reader(
        builder.newCharReader());

    if (!reader->parse(begin, end, &parsed, &errors))
    {
        callback(badRequest(
            "AdminConfig.json could not be parsed."));
        return;
    }

    callback(drogon::HttpResponse::newHttpJsonResponse(parsed));
}


void AdminCtrl::staticFile(
    const drogon::HttpRequestPtr &req,
    std::function<void(const drogon::HttpResponsePtr &)> &&callback,
    const std::string &filename)
{
    (void)req;

    if (!isSafeFilename(filename))
    {
        callback(badRequest("Invalid static filename."));
        return;
    }

    const std::filesystem::path base =
        std::filesystem::weakly_canonical(staticDirectory());

    const std::filesystem::path requested =
        std::filesystem::weakly_canonical(base / filename);

    // Ensure the requested file remains inside the static directory.
    const auto relative = requested.lexically_relative(base);

    if (relative.empty() ||
        relative.is_absolute() ||
        relative.string().find("..") == 0)
    {
        callback(badRequest("Invalid static file path."));
        return;
    }

    if (!std::filesystem::is_regular_file(requested))
    {
        callback(notFound());
        return;
    }

    const auto body = readFile(requested);

    if (body.empty() && std::filesystem::file_size(requested) > 0)
    {
        callback(notFound());
        return;
    }

    auto response = drogon::HttpResponse::newHttpResponse();

    response->setStatusCode(drogon::k200OK);
    response->setContentTypeString(mimeType(filename));
    response->setBody(body);

    callback(response);
}
'''


def generate_controller(
    root: Path,
    config: dict[str, Any],
    plan: dict[str, Any],
    *,
    force: bool = False,
) -> None:

    controller_dir = root / "controllers"

    header_path = controller_dir / "AdminCtrl.h"
    source_path = controller_dir / "AdminCtrl.cc"

    controller_dir.mkdir(parents=True, exist_ok=True)

    header = HEADER_TEMPLATE
    source = make_controller_source(config, plan["models"])

    write_file(
        header_path,
        header,
        force=force,
    )

    write_file(
        source_path,
        source,
        force=force,
    )

    print(f"[controller] Generated {header_path}")
    print(f"[controller] Generated {source_path}")


def main_admin_gen_ctrl() -> int:
    parser = argparse.ArgumentParser(
        description="Generate the Drogon Admin controller."
    )

    parser.add_argument("--root", default=".")
    parser.add_argument("--config", default="models/AdminConfig.json")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--force", action="store_true")

    args = parser.parse_args()

    root = Path(args.root).resolve()
    config_path = root / args.config
    plan_path = root / args.plan

    try:
        config = load_json(config_path)
        plan = load_json(plan_path)

        if not isinstance(config, dict):
            raise GeneratorError("Admin configuration must be an object.")

        if not isinstance(plan, dict):
            raise GeneratorError("Generation plan must be an object.")

        generate_controller(
            root,
            config,
            plan,
            force=args.force,
        )

        return 0

    except Exception as exc:
        print(f"[admin controller] Error: {exc}")
        return 1
# ---------------------------------------------------------------------------
# HTML utilities
# ---------------------------------------------------------------------------
def h(value: Any) -> str:
    """Escape a value for safe insertion into HTML."""
    return html.escape(str(value), quote=True)


def json_for_html(value: Any) -> str:
    """Serialize JSON safely for embedding in an HTML attribute."""
    return h(json.dumps(value, ensure_ascii=False))
# ---------------------------------------------------------------------------
# Shared page layout
# ---------------------------------------------------------------------------
def page_shell(
    title: str,
    body: str,
    *,
    page_type: str,
    model_slug: str = "",
) -> str:
    """
    Generate a complete CSP-compatible HTML page.

    These files contain static HTML. Dynamic data is loaded by admin.js.
    """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="dark">
    <title>{h(title)}</title>
    <link rel="stylesheet" href="/static/admin/admin.css">
    <script src="/static/admin/admin.js" defer></script>
</head>
<body data-page="{h(page_type)}" data-model="{h(model_slug)}">

    <div class="app-shell">
        <aside class="sidebar" id="sidebar">
            <div class="brand">
                <div class="brand-mark">D</div>
                <div class="brand-copy">
                    <strong>DROGON</strong>
                    <span>ADMINISTRATION</span>
                </div>
            </div>

            <div class="sidebar-label">WORKSPACE</div>

            <nav class="navigation">
                <a class="nav-link" href="/admin/">
                    <span class="nav-icon">⌂</span>
                    <span>Dashboard</span>
                </a>
            </nav>

            <div class="sidebar-label">MANAGEMENT</div>
            <nav class="navigation" id="model-navigation">
                <div class="nav-loading">Loading models...</div>
            </nav>

            <div class="sidebar-footer">
                <span class="status-dot"></span>
                <span>Admin interface</span>
            </div>
        </aside>

        <main class="main-area">
            <header class="topbar">
                <button class="menu-button" id="menu-toggle"
                        aria-label="Toggle navigation">☰</button>

                <div class="breadcrumb">
                    <span>Administration</span>
                    <span class="breadcrumb-separator">/</span>
                    <strong>{h(title)}</strong>
                </div>

                <div class="topbar-right">
                    <span class="environment-label">API CONNECTED</span>
                    <div class="avatar">A</div>
                </div>
            </header>

            <section class="content-area">
                {body}
            </section>

            <footer class="page-footer">
                <span>Drogon Admin</span>
                <span>API-backed management interface</span>
            </footer>
        </main>
    </div>

    <div class="toast-container" id="toast-container"></div>
    <div class="modal-backdrop" id="modal-backdrop" hidden></div>
</body>
</html>
"""
# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
def generate_dashboard() -> str:
    body = """
<div class="page-heading">
    <div>
        <div class="eyebrow">OVERVIEW</div>
        <h1>Dashboard</h1>
        <p class="muted">Manage your application resources from one place.</p>
    </div>

    <div class="heading-actions">
        <button class="button button-secondary" id="refresh-dashboard">
            ↻ Refresh
        </button>
    </div>
</div>

<div class="stat-grid">
    <article class="stat-card">
        <div class="stat-label">AVAILABLE MODELS</div>
        <div class="stat-value" id="stat-models">—</div>
        <div class="stat-caption">Discovered resources</div>
    </article>

    <article class="stat-card">
        <div class="stat-label">API RESOURCES</div>
        <div class="stat-value" id="stat-apis">—</div>
        <div class="stat-caption">Collection endpoints</div>
    </article>

    <article class="stat-card">
        <div class="stat-label">ADMIN STATUS</div>
        <div class="stat-value stat-status">
            <span class="status-dot"></span>
            Active
        </div>
        <div class="stat-caption">Interface available</div>
    </article>
</div>

<div class="section-heading">
    <div>
        <h2>Application resources</h2>
        <p class="muted">Select a resource to manage its records.</p>
    </div>
</div>

<div class="resource-grid" id="resource-grid">
    <div class="loading-card">Loading available resources...</div>
</div>
"""

    return page_shell(
        "Dashboard",
        body,
        page_type="dashboard",
    )
# ---------------------------------------------------------------------------
# Model page
# ---------------------------------------------------------------------------
def generate_model_page(model: dict[str, Any]) -> str:
    model_name = model["name"]
    slug = model["slug"]

    body = f"""
<div class="page-heading">
    <div>
        <div class="eyebrow">RESOURCE MANAGEMENT</div>
        <h1 id="model-title">{h(model_name)}</h1>
        <p class="muted">
            Manage records associated with this application resource.
        </p>
    </div>

    <div class="heading-actions">
        <button class="button button-secondary" id="refresh-records">
            ↻ Refresh
        </button>

        <button class="button button-primary" id="create-record">
            + Create record
        </button>
    </div>
</div>

<div class="toolbar">
    <div class="search-box">
        <span class="search-icon">⌕</span>
        <input
            type="search"
            id="record-search"
            placeholder="Search loaded records..."
            autocomplete="off"
        >
    </div>

    <div class="toolbar-right">
        <span class="record-count" id="record-count">Loading records...</span>
    </div>
</div>

<div class="table-container">
    <div class="table-scroll">
        <table class="data-table">
            <thead id="table-head">
                <tr><th>Loading...</th></tr>
            </thead>
            <tbody id="table-body">
                <tr>
                    <td class="empty-cell">Loading records...</td>
                </tr>
            </tbody>
        </table>
    </div>
</div>

<div class="pagination">
    <div class="pagination-info" id="pagination-info"></div>

    <div class="pagination-actions">
        <button class="button button-secondary"
                id="previous-page" disabled>
            Previous
        </button>

        <button class="button button-secondary"
                id="next-page" disabled>
            Next
        </button>
    </div>
</div>

<div class="modal-backdrop" id="record-modal" hidden>
    <section class="modal">
        <div class="modal-header">
            <div>
                <div class="eyebrow">RECORD MANAGEMENT</div>
                <h2 id="modal-title">Create record</h2>
            </div>

            <button class="icon-button" id="close-modal"
                    aria-label="Close">×</button>
        </div>

        <form id="record-form">
            <div class="form-fields" id="form-fields"></div>

            <div class="modal-footer">
                <button type="button" class="button button-secondary"
                        id="cancel-modal">
                    Cancel
                </button>

                <button type="submit" class="button button-primary"
                        id="save-record">
                    Save record
                </button>
            </div>
        </form>
    </section>
</div>
"""

    return page_shell(
        model_name,
        body,
        page_type="model",
        model_slug=slug,
    )

# ---------------------------------------------------------------------------
# CSS
# ---------------------------------------------------------------------------
ADMIN_CSS = r"""
:root {
    color-scheme: dark;
    --bg: #08111f;
    --surface: #101c2d;
    --surface-2: #142238;
    --surface-3: #1a2a43;
    --border: #243650;
    --text: #e8eef8;
    --muted: #91a2ba;
    --accent: #5688ff;
    --accent-hover: #709aff;
    --danger: #ed6472;
    --success: #49c99b;
    --radius: 13px;
    --sidebar-width: 258px;
}

* {
    box-sizing: border-box;
}

html {
    min-height: 100%;
}

body {
    margin: 0;
    min-height: 100vh;
    background: var(--bg);
    color: var(--text);
    font-family: Inter, "Segoe UI", Arial, sans-serif;
    font-size: 14px;
}

button,
input,
textarea,
select {
    font: inherit;
}

button {
    cursor: pointer;
}

.app-shell {
    display: flex;
    min-height: 100vh;
}

.sidebar {
    position: fixed;
    inset: 0 auto 0 0;
    width: var(--sidebar-width);
    background: #0b1728;
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    padding: 25px 16px 17px;
    z-index: 20;
}

.brand {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 0 9px 30px;
}

.brand-mark {
    width: 40px;
    height: 40px;
    display: grid;
    place-items: center;
    border-radius: 12px;
    background: linear-gradient(145deg, #497eff, #284bb0);
    font-size: 20px;
    font-weight: 800;
    color: white;
}

.brand-copy strong,
.brand-copy span {
    display: block;
}

.brand-copy strong {
    font-size: 15px;
    letter-spacing: 2px;
}

.brand-copy span {
    margin-top: 4px;
    color: var(--muted);
    font-size: 9px;
    letter-spacing: 1.5px;
}

.sidebar-label {
    padding: 13px 10px 9px;
    color: #71839c;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1.5px;
}

.navigation {
    display: grid;
    gap: 5px;
}

.nav-link {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 11px 12px;
    border-radius: 9px;
    color: #aabbd1;
    text-decoration: none;
    transition: background .2s, color .2s;
}

.nav-link:hover,
.nav-link.active {
    background: #1b3152;
    color: white;
}

.nav-icon {
    width: 19px;
    text-align: center;
    font-size: 17px;
}

.nav-loading {
    padding: 10px;
    color: var(--muted);
    font-size: 12px;
}

.sidebar-footer {
    display: flex;
    align-items: center;
    gap: 9px;
    margin-top: auto;
    padding: 14px 10px 0;
    border-top: 1px solid var(--border);
    color: var(--muted);
    font-size: 12px;
}

.status-dot {
    width: 8px;
    height: 8px;
    display: inline-block;
    border-radius: 50%;
    background: var(--success);
    box-shadow: 0 0 10px #49c99b55;
}

.main-area {
    width: calc(100% - var(--sidebar-width));
    min-height: 100vh;
    margin-left: var(--sidebar-width);
    display: flex;
    flex-direction: column;
}

.topbar {
    height: 70px;
    padding: 0 34px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    border-bottom: 1px solid var(--border);
    background: #0b1626;
}

.breadcrumb {
    display: flex;
    align-items: center;
    gap: 11px;
    color: var(--muted);
    font-size: 13px;
}

.breadcrumb strong {
    color: var(--text);
}

.breadcrumb-separator {
    color: #53657d;
}

.topbar-right {
    display: flex;
    align-items: center;
    gap: 17px;
}

.environment-label {
    color: var(--success);
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1px;
}

.avatar {
    width: 34px;
    height: 34px;
    display: grid;
    place-items: center;
    border-radius: 50%;
    background: #253c60;
    color: white;
    font-weight: 700;
}

.menu-button {
    display: none;
    color: var(--text);
    border: 0;
    background: transparent;
    font-size: 20px;
}

.content-area {
    width: 100%;
    max-width: 1600px;
    padding: 34px;
    margin: 0 auto;
    flex: 1;
}

.page-heading {
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    gap: 20px;
    margin-bottom: 30px;
}

.eyebrow {
    color: var(--accent);
    font-size: 10px;
    font-weight: 800;
    letter-spacing: 1.7px;
    margin-bottom: 10px;
}

h1 {
    margin: 0;
    font-size: clamp(26px, 3vw, 34px);
    letter-spacing: -.8px;
}

h2 {
    margin: 0;
    font-size: 19px;
}

.muted {
    color: var(--muted);
    line-height: 1.6;
}

.heading-actions,
.toolbar-right,
.pagination-actions {
    display: flex;
    align-items: center;
    gap: 10px;
}

.button {
    min-height: 39px;
    padding: 0 15px;
    border: 1px solid transparent;
    border-radius: 8px;
    color: white;
    font-weight: 600;
    transition: background .2s, transform .2s;
}

.button:hover {
    transform: translateY(-1px);
}

.button:disabled {
    opacity: .4;
    cursor: not-allowed;
    transform: none;
}

.button-primary {
    background: var(--accent);
}

.button-primary:hover {
    background: var(--accent-hover);
}

.button-secondary {
    background: var(--surface-2);
    border-color: var(--border);
}

.button-secondary:hover {
    background: var(--surface-3);
}

.stat-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 17px;
    margin-bottom: 40px;
}

.stat-card {
    padding: 22px;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: linear-gradient(145deg, var(--surface), #0e192a);
}

.stat-label {
    color: var(--muted);
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1.1px;
}

.stat-value {
    margin: 14px 0 5px;
    font-size: 31px;
    font-weight: 750;
}

.stat-caption {
    color: var(--muted);
    font-size: 12px;
}

.stat-status {
    display: flex;
    align-items: center;
    gap: 10px;
    font-size: 22px;
}

.section-heading {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 17px;
}

.section-heading p {
    margin-bottom: 0;
}

.resource-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
    gap: 16px;
}

.resource-card {
    display: block;
    padding: 21px;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--surface);
    color: var(--text);
    text-decoration: none;
    transition: border-color .2s, transform .2s, background .2s;
}

.resource-card:hover {
    border-color: var(--accent);
    background: var(--surface-2);
    transform: translateY(-3px);
}

.resource-icon {
    width: 39px;
    height: 39px;
    display: grid;
    place-items: center;
    margin-bottom: 18px;
    border-radius: 11px;
    background: #20395e;
    color: #9bbaff;
    font-weight: 800;
}

.resource-card h3 {
    margin: 0 0 7px;
    font-size: 16px;
}

.resource-card p {
    margin: 0;
    color: var(--muted);
    font-size: 12px;
}

.resource-arrow {
    display: block;
    margin-top: 18px;
    color: var(--accent);
}

.loading-card {
    padding: 25px;
    border: 1px dashed var(--border);
    border-radius: var(--radius);
    color: var(--muted);
}

.toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 15px;
    margin: 25px 0 15px;
}

.search-box {
    width: min(420px, 100%);
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 0 13px;
    border: 1px solid var(--border);
    border-radius: 9px;
    background: var(--surface);
}

.search-icon {
    color: var(--muted);
    font-size: 20px;
}

.search-box input {
    width: 100%;
    height: 42px;
    border: 0;
    outline: 0;
    background: transparent;
    color: var(--text);
}

.record-count,
.pagination-info {
    color: var(--muted);
    font-size: 12px;
}

.table-container {
    overflow: hidden;
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--surface);
}

.table-scroll {
    width: 100%;
    overflow-x: auto;
}

.data-table {
    width: 100%;
    border-collapse: collapse;
    text-align: left;
}

.data-table th {
    padding: 15px 17px;
    background: #142238;
    color: #a9bad0;
    font-size: 10px;
    font-weight: 800;
    letter-spacing: 1px;
    text-transform: uppercase;
    white-space: nowrap;
}

.data-table td {
    padding: 15px 17px;
    border-top: 1px solid var(--border);
    color: #d5dfed;
    font-size: 13px;
    max-width: 320px;
    overflow-wrap: anywhere;
}

.data-table tbody tr:hover {
    background: #15243a;
}

.empty-cell {
    padding: 35px !important;
    color: var(--muted) !important;
    text-align: center;
}

.row-actions {
    display: flex;
    gap: 7px;
}

.action-button {
    padding: 6px 9px;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: #192a42;
    color: #dce7f6;
    font-size: 11px;
}

.action-button:hover {
    border-color: var(--accent);
}

.action-button.danger {
    color: #ff9aa3;
}

.pagination {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 15px;
    margin-top: 17px;
}

.modal-backdrop {
    position: fixed;
    inset: 0;
    z-index: 50;
    display: grid;
    place-items: center;
    padding: 20px;
    background: #030916cc;
    backdrop-filter: blur(5px);
}

.modal-backdrop[hidden] {
    display: none;
}

.modal {
    width: min(600px, 100%);
    max-height: 90vh;
    overflow-y: auto;
    border: 1px solid var(--border);
    border-radius: 15px;
    background: #101d30;
    box-shadow: 0 25px 80px #0008;
}

.modal-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    padding: 22px;
    border-bottom: 1px solid var(--border);
}

.icon-button {
    width: 33px;
    height: 33px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface-2);
    color: var(--text);
    font-size: 22px;
}

.form-fields {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 16px;
    padding: 22px;
}

.form-field {
    display: flex;
    flex-direction: column;
    gap: 8px;
}

.form-field.full-width {
    grid-column: 1 / -1;
}

.form-field label {
    color: #b7c6da;
    font-size: 12px;
    font-weight: 600;
}

.form-field input,
.form-field textarea,
.form-field select {
    width: 100%;
    min-height: 41px;
    padding: 10px;
    border: 1px solid var(--border);
    border-radius: 7px;
    outline: none;
    background: #0b1728;
    color: var(--text);
}

.form-field input:focus,
.form-field textarea:focus,
.form-field select:focus {
    border-color: var(--accent);
}

.form-field textarea {
    min-height: 90px;
    resize: vertical;
}

.modal-footer {
    display: flex;
    justify-content: flex-end;
    gap: 9px;
    padding: 17px 22px;
    border-top: 1px solid var(--border);
}

.toast-container {
    position: fixed;
    right: 22px;
    bottom: 22px;
    z-index: 100;
    display: grid;
    gap: 9px;
}

.toast {
    min-width: 230px;
    max-width: 380px;
    padding: 13px 17px;
    border: 1px solid var(--border);
    border-radius: 9px;
    background: #182a42;
    color: var(--text);
    box-shadow: 0 10px 35px #0006;
}

.toast.error {
    border-color: #a94756;
}

.toast.success {
    border-color: #287b62;
}

.page-footer {
    display: flex;
    justify-content: space-between;
    padding: 18px 34px;
    border-top: 1px solid var(--border);
    color: #7588a1;
    font-size: 11px;
}

@media (max-width: 950px) {
    .sidebar {
        transform: translateX(-100%);
        transition: transform .25s;
    }

    .sidebar.open {
        transform: translateX(0);
    }

    .main-area {
        width: 100%;
        margin-left: 0;
    }

    .menu-button {
        display: block;
        margin-right: 15px;
    }

    .topbar {
        justify-content: flex-start;
    }

    .topbar-right {
        margin-left: auto;
    }
}

@media (max-width: 650px) {
    .content-area {
        padding: 23px 16px;
    }

    .topbar {
        height: 61px;
        padding: 0 16px;
    }

    .page-heading {
        align-items: flex-start;
        flex-direction: column;
    }

    .heading-actions {
        width: 100%;
    }

    .stat-grid {
        grid-template-columns: 1fr;
    }

    .toolbar {
        align-items: stretch;
        flex-direction: column;
    }

    .search-box {
        width: 100%;
    }

    .form-fields {
        grid-template-columns: 1fr;
    }

    .form-field.full-width {
        grid-column: auto;
    }

    .pagination {
        align-items: flex-start;
        flex-direction: column;
    }

    .page-footer {
        padding: 15px;
        gap: 10px;
        flex-direction: column;
    }

    .environment-label {
        display: none;
    }
}
"""


# ---------------------------------------------------------------------------
# JavaScript
# ---------------------------------------------------------------------------

ADMIN_JS = r"""
"use strict";

const Admin = (() => {
    const state = {
        config: null,
        model: null,
        records: [],
        visibleRecords: [],
        offset: 0,
        limit: 20,
        hasNext: false,
        editingRecord: null,
        editing: false
    };

    const $ = (selector) => document.querySelector(selector);

    function escapeText(value) {
        if (value === null || value === undefined) return "";
        return String(value);
    }

    function notify(message, type = "success") {
        const container = $("#toast-container");
        if (!container) return;

        const toast = document.createElement("div");
        toast.className = `toast ${type}`;
        toast.textContent = message;
        container.appendChild(toast);

        window.setTimeout(() => toast.remove(), 3500);
    }

    function endpoint(path) {
        if (!path) {
            throw new Error("This API operation is not configured.");
        }

        const base = state.config?.api?.base_url || "";
        return base.replace(/\/$/, "") + path;
    }

    function substituteIdentifier(path, id) {
        if (!path) return null;

        const encoded = encodeURIComponent(String(id));

        // Replace the first route placeholder, e.g. /carts/{1}.
        return path.replace(/\{\d+\}/, encoded);
    }

    async function request(path, options = {}) {
        const headers = {
            "Accept": "application/json",
            ...(state.config?.api?.headers || {}),
            ...(options.headers || {})
        };

        const response = await fetch(endpoint(path), {
            ...options,
            headers,
            credentials: state.config?.api?.credentials || "same-origin"
        });

        if (!response.ok) {
            let message = `Request failed (${response.status})`;

            try {
                const body = await response.json();
                message = body.error || body.message || message;
            } catch (_) {
                // Response was not JSON.
            }

            throw new Error(message);
        }

        if (response.status === 204) return null;

        const contentType = response.headers.get("content-type") || "";

        if (contentType.includes("application/json")) {
            return response.json();
        }

        return response.text();
    }

    async function loadConfiguration() {
        const response = await fetch("/static/admin/config.json", {
            credentials: "same-origin",
            headers: { "Accept": "application/json" }
        });

        if (!response.ok) {
            throw new Error("Unable to load AdminConfig.json");
        }

        state.config = await response.json();
        return state.config;
    }

    function getModels() {
        const models = state.config?.models || {};

        return Object.entries(models)
            .filter(([, model]) => model.enabled !== false)
            .map(([name, model]) => ({
                name,
                ...model
            }));
    }

    function findModelBySlug(slug) {
        return getModels().find(model => model.slug === slug) || null;
    }

    function createNavigation() {
        const navigation = $("#model-navigation");
        if (!navigation) return;

        navigation.replaceChildren();

        for (const model of getModels()) {
            const link = document.createElement("a");
            link.className = "nav-link";
            link.href = model.admin_route ||
                `/admin/${encodeURIComponent(model.slug)}`;

            const icon = document.createElement("span");
            icon.className = "nav-icon";
            icon.textContent = "▦";

            const label = document.createElement("span");
            label.textContent = model.label || model.name;

            link.append(icon, label);

            if (document.body.dataset.model === model.slug) {
                link.classList.add("active");
            }

            navigation.appendChild(link);
        }
    }

    function renderDashboard() {
        const models = getModels();

        const modelCount = $("#stat-models");
        const apiCount = $("#stat-apis");
        const grid = $("#resource-grid");

        if (modelCount) modelCount.textContent = models.length;

        if (apiCount) {
            apiCount.textContent = models.filter(
                model => model.api?.collection
            ).length;
        }

        if (!grid) return;

        grid.replaceChildren();

        if (!models.length) {
            const empty = document.createElement("div");
            empty.className = "loading-card";
            empty.textContent = "No enabled models were configured.";
            grid.appendChild(empty);
            return;
        }

        models.forEach((model, index) => {
            const link = document.createElement("a");
            link.className = "resource-card";
            link.href = model.admin_route ||
                `/admin/${encodeURIComponent(model.slug)}`;

            const icon = document.createElement("div");
            icon.className = "resource-icon";
            icon.textContent = "▦";

            const title = document.createElement("h3");
            title.textContent = model.label || model.name;

            const description = document.createElement("p");
            description.textContent =
                `Table: ${model.table || "Not specified"}`;

            const arrow = document.createElement("span");
            arrow.className = "resource-arrow";
            arrow.textContent = "Open resource →";

            link.append(icon, title, description, arrow);
            grid.appendChild(link);
        });
    }

    function configuredFields() {
        const display = state.model?.display || {};
        const configured = display.list_fields || [];

        if (configured.length) return configured;

        return [];
    }

    function inferFields(records) {
        if (!Array.isArray(records) || records.length === 0) return [];

        const configured = configuredFields();

        if (configured.length) return configured;

        return Object.keys(records[0]).filter(
            key => key !== "__proto__"
        );
    }

    function renderTable(records) {
        const head = $("#table-head");
        const body = $("#table-body");

        if (!head || !body) return;

        const fields = inferFields(records);

        head.replaceChildren();
        body.replaceChildren();

        const headerRow = document.createElement("tr");

        fields.forEach(field => {
            const th = document.createElement("th");
            th.textContent = field.replaceAll("_", " ");
            headerRow.appendChild(th);
        });

        const actionsHeader = document.createElement("th");
        actionsHeader.textContent = "Actions";
        headerRow.appendChild(actionsHeader);

        head.appendChild(headerRow);

        if (!records.length) {
            const row = document.createElement("tr");
            const cell = document.createElement("td");

            cell.colSpan = Math.max(fields.length + 1, 1);
            cell.className = "empty-cell";
            cell.textContent = "No records found.";

            row.appendChild(cell);
            body.appendChild(row);
            return;
        }

        records.forEach(record => {
            const row = document.createElement("tr");

            fields.forEach(field => {
                const cell = document.createElement("td");
                const value = record[field];

                if (value && typeof value === "object") {
                    cell.textContent = JSON.stringify(value);
                } else {
                    cell.textContent = escapeText(value);
                }

                row.appendChild(cell);
            });

            const actionCell = document.createElement("td");
            const actions = document.createElement("div");
            actions.className = "row-actions";

            const edit = document.createElement("button");
            edit.className = "action-button";
            edit.textContent = "Edit";
            edit.addEventListener("click", () => openEdit(record));

            const remove = document.createElement("button");
            remove.className = "action-button danger";
            remove.textContent = "Delete";
            remove.addEventListener("click", () => deleteRecord(record));

            actions.append(edit, remove);
            actionCell.appendChild(actions);
            row.appendChild(actionCell);

            body.appendChild(row);
        });
    }

    function applyLocalSearch() {
        const input = $("#record-search");
        const query = (input?.value || "").trim().toLowerCase();

        if (!query) {
            state.visibleRecords = [...state.records];
        } else {
            state.visibleRecords = state.records.filter(record =>
                Object.values(record).some(value =>
                    String(value ?? "").toLowerCase().includes(query)
                )
            );
        }

        renderTable(state.visibleRecords);

        const count = $("#record-count");
        if (count) {
            count.textContent =
                `${state.visibleRecords.length} displayed on this page`;
        }
    }

    function updatePagination() {
        const previous = $("#previous-page");
        const next = $("#next-page");
        const info = $("#pagination-info");

        if (previous) previous.disabled = state.offset <= 0;
        if (next) next.disabled = !state.hasNext;

        if (info) {
            const start = state.records.length
                ? state.offset + 1
                : 0;

            const end = state.offset + state.records.length;

            info.textContent = `Showing ${start}–${end}`;
        }
    }

    function collectionQuery() {
        const api = state.model.api || {};
        const collection = api.collection;

        if (!collection) {
            throw new Error("No collection GET endpoint is configured.");
        }

        const pagination = state.model.pagination || {};
        const enabled = pagination.enabled !== false;
        const limit = Number(pagination.limit ?? state.limit);

        state.limit = limit;

        // A limit of zero disables pagination entirely.
        if (!enabled || limit <= 0) {
            return collection;
        }

        const separator = collection.includes("?") ? "&" : "?";

        return collection + separator +
            new URLSearchParams({
                offset: String(state.offset),
                limit: String(limit)
            }).toString();
    }

    async function loadRecords() {
        const body = $("#table-body");

        if (body) {
            body.innerHTML =
                '<tr><td class="empty-cell">Loading records...</td></tr>';
        }

        try {
            const pagination = state.model.pagination || {};
            const enabled = pagination.enabled !== false;
            const limit = Number(pagination.limit ?? state.limit);

            const data = await request(collectionQuery(), {
                method: "GET"
            });

            if (!Array.isArray(data)) {
                throw new Error(
                    "Expected the collection endpoint to return a JSON array."
                );
            }

            state.records = data;
            state.hasNext =
                enabled && limit > 0 && data.length === limit;

            applyLocalSearch();
            updatePagination();

        } catch (error) {
            notify(error.message, "error");

            if (body) {
                body.innerHTML =
                    '<tr><td class="empty-cell">Unable to load records.</td></tr>';
            }
        }
    }

    function fieldIsHidden(field) {
        const hidden = state.model?.display?.hidden_fields || [];
        return hidden.includes(field);
    }

    function makeFormField(field, value, isPrimaryKey) {
        const wrapper = document.createElement("div");
        wrapper.className = "form-field";

        const label = document.createElement("label");
        label.textContent = field.replaceAll("_", " ");
        wrapper.appendChild(label);

        const input = document.createElement("input");
        input.name = field;
        input.value = value === null || value === undefined
            ? ""
            : String(value);

        input.autocomplete = "off";

        if (isPrimaryKey && !state.editing) {
            input.readOnly = true;
        }

        // Primary keys are normally generated by the server during creation.
        if (isPrimaryKey && !state.editing) {
            wrapper.hidden = true;
        }

        wrapper.appendChild(input);
        return wrapper;
    }

    function openCreate() {
        state.editing = false;
        state.editingRecord = null;

        const title = $("#modal-title");
        const fieldsContainer = $("#form-fields");
        const modal = $("#record-modal");

        if (!title || !fieldsContainer || !modal) return;

        title.textContent = "Create record";
        fieldsContainer.replaceChildren();

        const fields = state.model?.fields || [];
        const primaryKey = state.model.primary_key;

        fields.forEach(field => {
            const name = typeof field === "string" ? field : field.name;

            if (!name || fieldIsHidden(name)) return;

            fieldsContainer.appendChild(
                makeFormField(name, "", name === primaryKey)
            );
        });

        modal.hidden = false;
    }

    function openEdit(record) {
        state.editing = true;
        state.editingRecord = record;

        const title = $("#modal-title");
        const fieldsContainer = $("#form-fields");
        const modal = $("#record-modal");

        if (!title || !fieldsContainer || !modal) return;

        title.textContent = "Edit record";
        fieldsContainer.replaceChildren();

        const fields = state.model?.fields || [];
        const primaryKey = state.model.primary_key;

        let fieldNames = fields.map(
            field => typeof field === "string" ? field : field.name
        ).filter(Boolean);

        if (!fieldNames.length) {
            fieldNames = Object.keys(record);
        }

        fieldNames.forEach(name => {
            if (fieldIsHidden(name) && name !== primaryKey) return;

            const wrapper = makeFormField(
                name,
                record[name],
                name === primaryKey
            );

            if (name === primaryKey) {
                const input = wrapper.querySelector("input");
                if (input) input.readOnly = true;
                wrapper.hidden = true;
            }

            fieldsContainer.appendChild(wrapper);
        });

        modal.hidden = false;
    }

    function closeModal() {
        const modal = $("#record-modal");
        if (modal) modal.hidden = true;
    }

    function collectFormData() {
        const form = $("#record-form");
        const data = {};

        if (!form) return data;

        new FormData(form).forEach((value, key) => {
            data[key] = value;
        });

        return data;
    }

    async function saveRecord(event) {
        event.preventDefault();

        const api = state.model.api || {};
        const primaryKey = state.model.primary_key;
        const data = collectFormData();

        const saveButton = $("#save-record");

        try {
            if (saveButton) saveButton.disabled = true;

            if (!state.editing) {
                if (!api.create) {
                    throw new Error("Creation is not configured.");
                }

                await request(api.create, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(data)
                });

                notify("Record created successfully.");
            } else {
                if (!api.update) {
                    throw new Error("Update is not configured.");
                }

                const record = state.editingRecord;

                const id = record?.[primaryKey];

                if (id === undefined || id === null) {
                    throw new Error(
                        `Cannot update: primary key '${primaryKey}' is missing.`
                    );
                }

                // IMPORTANT:
                // The primary key is explicitly included in the JSON body.
                data[primaryKey] = id;

                // If the discovered route contains {1}, substitute the key.
                const updatePath = substituteIdentifier(api.update, id);

                await request(updatePath, {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(data)
                });

                notify("Record updated successfully.");
            }

            closeModal();
            await loadRecords();

        } catch (error) {
            notify(error.message, "error");
        } finally {
            if (saveButton) saveButton.disabled = false;
        }
    }

    async function deleteRecord(record) {
        const api = state.model.api || {};
        const primaryKey = state.model.primary_key;
        const id = record?.[primaryKey];

        if (id === undefined || id === null) {
            notify("Cannot delete: primary key is missing.", "error");
            return;
        }

        if (!api.delete) {
            notify("Deletion is not configured.", "error");
            return;
        }

        if (!window.confirm(`Delete record ${id}? This cannot be undone.`)) {
            return;
        }

        try {
            const path = substituteIdentifier(api.delete, id);

            await request(path, {
                method: "DELETE"
            });

            notify("Record deleted.");
            await loadRecords();

        } catch (error) {
            notify(error.message, "error");
        }
    }

    function changePage(direction) {
        const pagination = state.model.pagination || {};
        const enabled = pagination.enabled !== false;
        const limit = Number(pagination.limit ?? state.limit);

        if (!enabled || limit <= 0) return;

        const nextOffset = state.offset + direction * limit;

        if (nextOffset < 0) return;
        if (direction > 0 && !state.hasNext) return;

        state.offset = nextOffset;
        loadRecords();
    }

    async function initialiseModelPage() {
        const slug = document.body.dataset.model;
        state.model = findModelBySlug(slug);

        if (!state.model) {
            notify("The requested model is not configured.", "error");
            return;
        }

        const title = $("#model-title");

        if (title) {
            title.textContent = state.model.label || state.model.name;
        }

        const createButton = $("#create-record");

        if (createButton && !state.model.api?.create) {
            createButton.hidden = true;
        }

        const updateButtonAvailability = !state.model.api?.update;
        if (updateButtonAvailability) {
            // Editing is disabled when no update endpoint is configured.
            document.querySelectorAll(".action-button").forEach(button => {
                if (button.textContent === "Edit") button.disabled = true;
            });
        }

        await loadRecords();
    }

    function bindEvents() {
        $("#menu-toggle")?.addEventListener("click", () => {
            $("#sidebar")?.classList.toggle("open");
        });

        $("#refresh-dashboard")?.addEventListener("click", () => {
            renderDashboard();
        });

        $("#refresh-records")?.addEventListener("click", loadRecords);

        $("#create-record")?.addEventListener("click", openCreate);
        $("#close-modal")?.addEventListener("click", closeModal);
        $("#cancel-modal")?.addEventListener("click", closeModal);

        $("#record-form")?.addEventListener("submit", saveRecord);

        $("#record-search")?.addEventListener(
            "input",
            applyLocalSearch
        );

        $("#previous-page")?.addEventListener(
            "click",
            () => changePage(-1)
        );

        $("#next-page")?.addEventListener(
            "click",
            () => changePage(1)
        );
    }

    async function start() {
        bindEvents();

        try {
            await loadConfiguration();
            createNavigation();

            if (document.body.dataset.page === "dashboard") {
                renderDashboard();
            } else if (document.body.dataset.page === "model") {
                await initialiseModelPage();
            }
        } catch (error) {
            notify(error.message, "error");
        }
    }

    return { start };
})();

document.addEventListener("DOMContentLoaded", Admin.start);
"""
# ---------------------------------------------------------------------------
# Model metadata normalization
# ---------------------------------------------------------------------------
def normalize_model_for_ui(model: dict[str, Any]) -> dict[str, Any]:
    """
    Ensure the model has the fields needed by the frontend.
    """

    result = dict(model)

    result.setdefault("slug", slugify(result.get("name", "model")))
    result.setdefault("fields", [])
    result.setdefault("primary_key", None)
    result.setdefault("api", {})
    result.setdefault("display", {})
    result.setdefault("pagination", {})

    return result
# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------
def generate_ui(
    root: Path,
    config: dict[str, Any],
    plan: dict[str, Any],
    *,
    force: bool = False,
) -> None:

    views_config = config.get("views", {})
    static_config = config.get("static", {})
    generation = config.get("generation", {})

    view_dir = root / views_config.get("directory", "views/admin")
    static_dir = root / static_config.get("directory", "static/admin")

    view_dir.mkdir(parents=True, exist_ok=True)
    static_dir.mkdir(parents=True, exist_ok=True)

    generated = []

    if generation.get("generate_dashboard", True):
        dashboard_name = views_config.get(
            "dashboard",
            "AdminDashboardView.csp",
        )

        dashboard_path = view_dir / dashboard_name

        write_file(
            dashboard_path,
            generate_dashboard(),
            force=force,
        )

        generated.append(dashboard_path)

    if generation.get("generate_model_pages", True):
        for raw_model in plan.get("models", []):
            model = normalize_model_for_ui(raw_model)

            view_name = model.get("view")

            if not view_name:
                raise GeneratorError(
                    f"No CSP view name for model {model.get('name')}."
                )

            view_path = view_dir / view_name

            write_file(
                view_path,
                generate_model_page(model),
                force=force,
            )

            generated.append(view_path)

    if generation.get("generate_static_assets", True):
        css_path = static_dir / "admin.css"
        js_path = static_dir / "admin.js"

        write_file(css_path, ADMIN_CSS, force=force)
        write_file(js_path, ADMIN_JS, force=force)

        generated.extend([css_path, js_path])

    print()
    print("[ui] Generated Admin UI files:")

    for path in generated:
        print(f"  {path.relative_to(root)}")
# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main_admin_gen_ui() -> int:
    parser = argparse.ArgumentParser(
        description="Generate the API-backed Drogon Admin frontend."
    )

    parser.add_argument("--root", default=".")
    parser.add_argument("--model-dir", default="models")
    parser.add_argument("--config", default=None)
    parser.add_argument("--plan", default=None)
    parser.add_argument("--no-relationships", action="store_true")
    parser.add_argument("--force", action="store_true")

    args = parser.parse_args()

    root = Path(args.root).resolve()
    model_dir = (root / args.model_dir).resolve()

    config_path = (
        root / args.config
        if args.config
        else model_dir / "AdminConfig.json"
    )

    try:
        config = load_admin_config(
            model_dir,
            no_relationships=args.no_relationships,
        )

        config = ensure_config_sections(config)

        if args.plan:
            plan = load_json(root / args.plan)

            if not isinstance(plan, dict):
                raise GeneratorError("Generation plan must be an object.")

        else:
            # Build the plan directly so this stage can be run independently.
            from generators.common import discover_project

            models = discover_project(
                project_root=root,
                model_dir=model_dir,
                include_relationships=not args.no_relationships,
            )

            plan = build_generation_plan(models, config)

        generate_ui(
            root,
            config,
            plan,
            force=args.force,
        )

        return 0

    except Exception as exc:
        print(f"[ui generator] Error: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1

"""
Drogon Admin Generator — Main Orchestrator

Usage:
    python admin.py
    python admin.py --root .
    python admin.py --no-relationships
    python admin.py --dry-run
    python admin.py --force
    python admin.py --list-models

Architecture:
    Drogon ORM models
          |
          v
    generators.common
          |
          v
    admin_gen.py
          |
          v
    Generation plan
          |
          +------> AdminCtrl.h / AdminCtrl.cc
          |
          +------> Dashboard CSP
          |
          +------> Model CSP pages
          |
          +------> CSS / JavaScript

Database operations are handled by existing REST API controllers.
"""
# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="admin.py",
        description=(
            "Generate a Drogon Admin interface backed by existing REST APIs."
        ),
    )

    parser.add_argument(
        "--root",
        default=".",
        help="Drogon project root.",
    )

    parser.add_argument(
        "--model-dir",
        default="models",
        help="Model directory relative to the project root.",
    )

    parser.add_argument(
        "--no-relationships",
        action="store_true",
        help=(
            "Disable relationship discovery. "
            "model.json will not be read or parsed."
        ),
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the generation plan without generating files.",
    )

    parser.add_argument(
        "--list-models",
        action="store_true",
        help="Discover and list models and their API routes.",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing generated files.",
    )

    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail when model/API warnings are detected.",
    )

    parser.add_argument(
        "--skip-controller",
        action="store_true",
        help="Skip C++ Admin controller generation.",
    )

    parser.add_argument(
        "--skip-ui",
        action="store_true",
        help="Skip CSP, CSS and JavaScript generation.",
    )

    parser.add_argument(
        "--print-plan",
        action="store_true",
        help="Print the complete JSON generation plan.",
    )

    return parser.parse_args()
# ---------------------------------------------------------------------------
# Project validation
# ---------------------------------------------------------------------------
def validate_directories(root: Path, model_dir: Path) -> None:
    if not root.exists():
        raise GeneratorError(
            f"Project root does not exist: {root}"
        )

    if not root.is_dir():
        raise GeneratorError(
            f"Project root is not a directory: {root}"
        )

    if not model_dir.exists():
        raise GeneratorError(
            f"Model directory does not exist: {model_dir}"
        )

    if not model_dir.is_dir():
        raise GeneratorError(
            f"Model path is not a directory: {model_dir}"
        )
# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
def discover_models(
    root: Path,
    model_dir: Path,
    *,
    no_relationships: bool,
) -> list[Any]:
    """
    Discover Drogon ORM models and their corresponding REST controllers.

    Relationship metadata is disabled completely when requested.
    """

    print()
    print("[1/5] Discovering ORM models and REST API controllers...")

    models = discover_project(
        project_root=root,
        model_dir=model_dir,
        include_relationships=not no_relationships,
    )

    if not models:
        raise DiscoveryError(
            "No Drogon ORM models were discovered. "
            "Check your model directory and generated model files."
        )

    print(f"[discovery] Found {len(models)} model(s).")

    for model in models:
        print(f"  - {model.name}")

    return models
# ---------------------------------------------------------------------------
# Configuration and generation plan
# ---------------------------------------------------------------------------
def prepare_plan(
    root: Path,
    model_dir: Path,
    models: list[Any],
    *,
    no_relationships: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    print()
    print("[2/5] Loading Admin configuration...")

    config = load_admin_config(
        model_dir,
        no_relationships=no_relationships,
    )

    config = ensure_config_sections(config)

    print("[config] Configuration loaded.")

    print()
    print("[3/5] Building generation plan...")

    validate_project_models(models)

    plan = build_generation_plan(
        models,
        config,
    )

    plan["project"] = {
        "root": str(root),
        "model_directory": str(model_dir),
    }

    plan["generator"] = GENERATOR_NAME
    plan["version"] = GENERATOR_VERSION

    print("[plan] Generation plan created.")

    return config, plan
# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def collect_warnings(
    plan: dict[str, Any],
) -> list[str]:
    warnings: list[str] = []

    for model in plan.get("models", []):
        for warning in model.get("warnings", []):
            warnings.append(warning)

    return warnings


def print_warnings(warnings: list[str]) -> None:
    if not warnings:
        print("[validation] No model/API warnings.")
        return

    print()
    print("[validation] Warnings:")

    for warning in warnings:
        print(f"  [!] {warning}")


def validate_strict(
    warnings: list[str],
    strict: bool,
) -> None:
    if strict and warnings:
        raise GeneratorError(
            "Strict validation failed because model/API warnings exist."
        )
# ---------------------------------------------------------------------------
# Plan serialization
# ---------------------------------------------------------------------------
def save_generation_plan(
    root: Path,
    plan: dict[str, Any],
) -> Path:
    """
    Save a diagnostic generation plan.

    This is useful when troubleshooting discovery and configuration.
    """

    plan_dir = root / ".drogon-admin"
    plan_dir.mkdir(parents=True, exist_ok=True)

    plan_path = plan_dir / "generation-plan.json"

    plan_path.write_text(
        json.dumps(plan, indent=4, ensure_ascii=False),
        encoding="utf-8",
    )

    print(f"[plan] Saved: {plan_path}")

    return plan_path
# ---------------------------------------------------------------------------
# Generation stages
# ---------------------------------------------------------------------------
def generate_controller_stage(
    root: Path,
    config: dict[str, Any],
    plan: dict[str, Any],
    *,
    force: bool,
) -> None:
    print()
    print("[4/5] Generating Drogon Admin controller...")

    generate_controller(
        root,
        config,
        plan,
        force=force,
    )


def generate_ui_stage(
    root: Path,
    config: dict[str, Any],
    plan: dict[str, Any],
    *,
    force: bool,
) -> None:
    print()
    print("[5/5] Generating Admin frontend...")

    generate_ui(
        root,
        config,
        plan,
        force=force,
    )
# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
def print_final_summary(
    root: Path,
    plan: dict[str, Any],
    warnings: list[str],
) -> None:
    print()
    print("=" * 72)
    print("DROGON ADMIN GENERATION COMPLETED")
    print("=" * 72)

    print(f"Project:       {root}")
    print(f"Models:        {len(plan.get('models', []))}")
    print(f"Warnings:      {len(warnings)}")

    print()
    print("Generated components:")
    print("  - Admin C++ controller")
    print("  - Dashboard CSP view")
    print("  - Model CSP views")
    print("  - Admin CSS")
    print("  - Admin JavaScript")
    print("  - Generation plan")

    print()
    print("Admin dashboard:")
    print("  /admin/")

    print("Static assets:")
    print("  /static/admin/")

    print()
    print("IMPORTANT:")
    print("  Add controllers/AdminCtrl.cc to your CMake target if")
    print("  your project does not automatically compile controller files.")

    print("=" * 72)
# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def route_gen():
    
    # ================================================================
    # Exceptions
    # ================================================================

    class RouteGeneratorError(Exception):
        pass


    class RouteDiscoveryError(RouteGeneratorError):
        pass


    # ================================================================
    # Data structures
    # ================================================================

    @dataclass
    class RouteInfo:
        controller: str
        handler: str
        path: str
        method: str
        source_file: str
        category: str = "other"

        @property
        def route_id(self) -> str:
            return f"{self.method}:{self.path}"


    # ================================================================
    # C++ source helpers
    # ================================================================

    def remove_cpp_comments(source: str) -> str:
        """
        Remove C++ comments while preserving strings and character literals.
        """

        output: list[str] = []

        in_string = False
        in_char = False
        escaped = False
        line_comment = False
        block_comment = False

        i = 0

        while i < len(source):

            char = source[i]

            next_char = (
                source[i + 1]
                if i + 1 < len(source)
                else ""
            )

            if line_comment:

                if char == "\n":
                    line_comment = False
                    output.append("\n")

                i += 1
                continue

            if block_comment:

                if char == "*" and next_char == "/":
                    block_comment = False
                    i += 2
                    continue

                if char == "\n":
                    output.append("\n")

                i += 1
                continue

            if in_string or in_char:

                output.append(char)

                if escaped:
                    escaped = False

                elif char == "\\":
                    escaped = True

                elif in_string and char == '"':
                    in_string = False

                elif in_char and char == "'":
                    in_char = False

                i += 1
                continue

            if char == '"':
                in_string = True
                output.append(char)
                i += 1
                continue

            if char == "'":
                in_char = True
                output.append(char)
                i += 1
                continue

            if char == "/" and next_char == "/":
                line_comment = True
                i += 2
                continue

            if char == "/" and next_char == "*":
                block_comment = True
                i += 2
                continue

            output.append(char)
            i += 1

        return "".join(output)


    def split_cpp_arguments(source: str) -> list[str]:
        """
        Split macro arguments while respecting nested parentheses,
        strings, braces and templates.

        Example:
            Controller::handler, "/path", drogon::Get
        """

        arguments = []

        current = []

        paren = 0
        brace = 0
        bracket = 0
        angle = 0

        in_string = False
        in_char = False
        escaped = False

        for char in source:

            if in_string or in_char:

                current.append(char)

                if escaped:
                    escaped = False

                elif char == "\\":
                    escaped = True

                elif in_string and char == '"':
                    in_string = False

                elif in_char and char == "'":
                    in_char = False

                continue

            if char == '"':
                in_string = True
                current.append(char)
                continue

            if char == "'":
                in_char = True
                current.append(char)
                continue

            if char == "(":
                paren += 1

            elif char == ")":
                paren -= 1

            elif char == "{":
                brace += 1

            elif char == "}":
                brace -= 1

            elif char == "[":
                bracket += 1

            elif char == "]":
                bracket -= 1

            elif char == "<":
                angle += 1

            elif char == ">" and angle > 0:
                angle -= 1

            if (
                char == ","
                and paren == 0
                and brace == 0
                and bracket == 0
                and angle == 0
            ):
                arguments.append(
                    "".join(current).strip()
                )

                current = []

            else:
                current.append(char)

        if current:
            arguments.append(
                "".join(current).strip()
            )

        return arguments


    def extract_macro_calls(
        source: str,
        macro_name: str,
    ) -> list[str]:
        """
        Extract balanced macro argument strings.

        Supports multiline declarations.
        """

        results = []

        pattern = re.compile(
            rf"\b{re.escape(macro_name)}\s*\("
        )

        for match in pattern.finditer(source):

            opening = source.find(
                "(",
                match.start(),
            )

            depth = 1
            in_string = False
            in_char = False
            escaped = False

            i = opening + 1

            while i < len(source):

                char = source[i]

                if in_string or in_char:

                    if escaped:
                        escaped = False

                    elif char == "\\":
                        escaped = True

                    elif in_string and char == '"':
                        in_string = False

                    elif in_char and char == "'":
                        in_char = False

                    i += 1
                    continue

                if char == '"':
                    in_string = True

                elif char == "'":
                    in_char = True

                elif char == "(":
                    depth += 1

                elif char == ")":
                    depth -= 1

                    if depth == 0:

                        results.append(
                            source[opening + 1:i]
                        )

                        break

                i += 1

        return results


    # ================================================================
    # Route classification
    # ================================================================

    def classify_route(
        path: str,
        controller: str,
        handler: str,
    ) -> str:

        text = (
            path + " " +
            controller + " " +
            handler
        ).lower()

        if any(
            word in text
            for word in (
                "login",
                "logout",
                "register",
                "auth",
                "token",
            )
        ):
            return "authentication"

        if any(
            word in text
            for word in (
                "admin",
                "dashboard",
                "management",
            )
        ):
            return "administration"

        if any(
            word in text
            for word in (
                "health",
                "status",
                "metrics",
            )
        ):
            return "monitoring"

        if any(
            word in text
            for word in (
                "upload",
                "download",
                "file",
            )
        ):
            return "files"

        if any(
            word in text
            for word in (
                "restful",
                "api",
            )
        ):
            return "api"

        return "other"


    # ================================================================
    # Method extraction
    # ================================================================

    HTTP_METHODS = {
        "Get": "GET",
        "Post": "POST",
        "Put": "PUT",
        "Patch": "PATCH",
        "Delete": "DELETE",
        "Options": "OPTIONS",
        "Head": "HEAD",
    }


    def extract_http_methods(
        expression: str,
    ) -> list[str]:

        found = []

        for method, normalized in HTTP_METHODS.items():

            pattern = (
                rf"(?:drogon::)?{method}\b"
            )

            if re.search(pattern, expression):
                found.append(normalized)

        return found


    # ================================================================
    # Controller discovery
    # ================================================================

    def discover_controller_name(
        source: str,
        fallback: str,
    ) -> str:

        patterns = [
            r"class\s+(\w+)\s*:\s*public\s+"
            r"drogon::HttpController\s*<",

            r"class\s+(\w+)\s*:\s*public\s+"
            r"drogon::HttpSimpleController\s*<",
        ]

        for pattern in patterns:

            match = re.search(
                pattern,
                source,
            )

            if match:
                return match.group(1)

        return fallback


    def parse_route_declaration(
        arguments: str,
        controller: str,
        source_file: Path,
    ) -> list[RouteInfo]:

        parts = split_cpp_arguments(arguments)

        if len(parts) < 3:
            return []

        handler_expression = parts[0]

        path_expression = parts[1]

        method_expression = ",".join(parts[2:])

        path_match = re.fullmatch(
            r'\s*"((?:\\.|[^"\\])*)"\s*',
            path_expression,
        )

        if not path_match:
            return []

        path = bytes(
            path_match.group(1),
            "utf-8",
        ).decode("unicode_escape")

        handler_match = re.search(
            r"(?:(\w+)\s*::\s*)?(\w+)\s*$",
            handler_expression,
        )

        if not handler_match:
            return []

        handler_controller = (
            handler_match.group(1)
            or controller
        )

        handler = handler_match.group(2)

        methods = extract_http_methods(
            method_expression
        )

        if not methods:
            return []

        routes = []

        for method in methods:

            routes.append(
                RouteInfo(
                    controller=handler_controller,
                    handler=handler,
                    path=path,
                    method=method,
                    source_file=str(source_file),
                    category=classify_route(
                        path,
                        handler_controller,
                        handler,
                    ),
                )
            )

        return routes


    # ================================================================
    # Project discovery
    # ================================================================

    def discover_controller_files(
        root: Path,
    ) -> list[Path]:

        directories = [
            root / "controllers",
            root / "controller",
        ]

        files = []

        for directory in directories:

            if not directory.exists():
                continue

            files.extend(
                directory.rglob("*.h")
            )

        return sorted(
            set(files)
        )


    def discover_routes(
        root: Path,
    ) -> list[RouteInfo]:

        routes: list[RouteInfo] = []

        for header in discover_controller_files(root):

            try:

                source = header.read_text(
                    encoding="utf-8"
                )

            except OSError as exc:

                raise RouteDiscoveryError(
                    f"Cannot read {header}: {exc}"
                ) from exc

            source = remove_cpp_comments(source)

            controller = discover_controller_name(
                source,
                header.stem,
            )

            declarations = extract_macro_calls(
                source,
                "ADD_METHOD_TO",
            )

            for declaration in declarations:

                routes.extend(
                    parse_route_declaration(
                        declaration,
                        controller,
                        header,
                    )
                )

        return sorted(
            routes,
            key=lambda item: (
                item.path,
                item.method,
                item.controller,
            ),
        )


    # ================================================================
    # Analysis
    # ================================================================

    def find_duplicates(
        routes: list[RouteInfo],
    ) -> dict[str, list[RouteInfo]]:

        grouped = defaultdict(list)

        for route in routes:
            grouped[route.route_id].append(route)

        return {
            key: values
            for key, values in grouped.items()
            if len(values) > 1
        }


    def build_route_document(
        routes: list[RouteInfo],
    ) -> dict[str, Any]:

        categories = Counter(
            route.category
            for route in routes
        )

        methods = Counter(
            route.method
            for route in routes
        )

        duplicates = find_duplicates(routes)

        return {
            "version": 1,

            "source": (
                "C++ ADD_METHOD_TO controller declarations"
            ),

            "route_count": len(routes),

            "method_counts": dict(methods),

            "category_counts": dict(categories),

            "duplicate_route_count": len(duplicates),

            "routes": [
                asdict(route)
                for route in routes
            ],
        }


    # ================================================================
    # Dashboard controller
    # ================================================================

    def generate_dashboard_header() -> str:

        return r'''#pragma once

    #include <drogon/HttpController.h>

    class RouteDashboardCtrl
        : public drogon::HttpController<RouteDashboardCtrl>
    {
    public:

        METHOD_LIST_BEGIN

        ADD_METHOD_TO(
            RouteDashboardCtrl::dashboard,
            "/dev/routes",
            drogon::Get
        );

        ADD_METHOD_TO(
            RouteDashboardCtrl::routeData,
            "/dev/routes.json",
            drogon::Get
        );

        ADD_METHOD_TO(
            RouteDashboardCtrl::notFound,
            "/dev/404",
            drogon::Get
        );

        METHOD_LIST_END

        void dashboard(
            const drogon::HttpRequestPtr &req,
            std::function<void(
                const drogon::HttpResponsePtr &
            )> &&callback
        );

        void routeData(
            const drogon::HttpRequestPtr &req,
            std::function<void(
                const drogon::HttpResponsePtr &
            )> &&callback
        );

        void notFound(
            const drogon::HttpRequestPtr &req,
            std::function<void(
                const drogon::HttpResponsePtr &
            )> &&callback
        );
    };
    '''


    def generate_dashboard_source() -> str:

        return r'''#include "RouteDashboardCtrl.h"

    #include <drogon/HttpResponse.h>

    #include <json/json.h>

    #include <fstream>
    #include <iterator>
    #include <string>

    using namespace drogon;

    namespace
    {

    constexpr const char *ROUTE_FILE =
        ".drogon-admin/routes/routes.json";

    std::string readRouteFile()
    {
        std::ifstream file(ROUTE_FILE);

        if (!file.is_open())
        {
            return R"({"routes":[],"route_count":0})";
        }

        return std::string(
            std::istreambuf_iterator<char>(file),
            std::istreambuf_iterator<char>()
        );
    }

    HttpResponsePtr jsonResponse(
        const std::string &content
    )
    {
        Json::Value data;

        Json::CharReaderBuilder builder;

        std::string errors;

        auto reader(
            builder.newCharReader()
        );

        const bool valid = reader->parse(
            content.data(),
            content.data() + content.size(),
            &data,
            &errors
        );

        if (!valid)
        {
            data = Json::Value(
                Json::objectValue
            );

            data["error"] =
                "Unable to read route inventory.";
        }

        return HttpResponse::newHttpJsonResponse(data);
    }

    }

    void RouteDashboardCtrl::dashboard(
        const HttpRequestPtr &req,
        std::function<void(
            const HttpResponsePtr &
        )> &&callback
    )
    {
        (void)req;

        callback(
            HttpResponse::newHttpViewResponse(
                "RouteDashboard.csp"
            )
        );
    }

    void RouteDashboardCtrl::routeData(
        const HttpRequestPtr &req,
        std::function<void(
            const HttpResponsePtr &
        )> &&callback
    )
    {
        (void)req;

        callback(
            jsonResponse(
                readRouteFile()
            )
        );
    }

    void RouteDashboardCtrl::notFound(
        const HttpRequestPtr &req,
        std::function<void(
            const HttpResponsePtr &
        )> &&callback
    )
    {
        (void)req;

        auto response =
            HttpResponse::newHttpViewResponse(
                "RouteNotFound.csp"
            );

        response->setStatusCode(
            k404NotFound
        );

        callback(response);
    }
    '''


    # ================================================================
    # Dashboard view
    # ================================================================

    def generate_dashboard_view() -> str:

        return r'''<!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">

        <meta
            name="viewport"
            content="width=device-width, initial-scale=1.0"
        >

        <title>Drogon Route Dashboard</title>

        <link
            rel="stylesheet"
            href="/static/routes/routes.css"
        >
    </head>

    <body>

    <header class="topbar">

        <div>
            <span class="brand-mark">D</span>
            <strong>Drogon Route Inventory</strong>
        </div>

        <span class="environment">
            DEVELOPMENT
        </span>

    </header>

    <main class="container">

        <section class="hero">

            <div>
                <p class="eyebrow">APPLICATION INSPECTOR</p>

                <h1>Route Dashboard</h1>

                <p class="muted">
                    Discover and inspect your registered
                    application routes.
                </p>
            </div>

            <button id="refresh">
                Refresh
            </button>

        </section>

        <section class="stats">

            <article class="stat-card">
                <span>Total routes</span>
                <strong id="total-routes">0</strong>
            </article>

            <article class="stat-card">
                <span>GET</span>
                <strong id="get-routes">0</strong>
            </article>

            <article class="stat-card">
                <span>POST</span>
                <strong id="post-routes">0</strong>
            </article>

            <article class="stat-card">
                <span>PUT</span>
                <strong id="put-routes">0</strong>
            </article>

            <article class="stat-card">
                <span>DELETE</span>
                <strong id="delete-routes">0</strong>
            </article>

        </section>

        <section class="toolbar">

            <input
                id="search"
                type="search"
                placeholder="Search route, controller or handler..."
            >

            <select id="method-filter">
                <option value="">All methods</option>
                <option>GET</option>
                <option>POST</option>
                <option>PUT</option>
                <option>PATCH</option>
                <option>DELETE</option>
                <option>OPTIONS</option>
                <option>HEAD</option>
            </select>

            <select id="category-filter">
                <option value="">All categories</option>
                <option value="api">API</option>
                <option value="authentication">Authentication</option>
                <option value="administration">Administration</option>
                <option value="monitoring">Monitoring</option>
                <option value="files">Files</option>
                <option value="other">Other</option>
            </select>

        </section>

        <section class="table-wrapper">

            <table>

                <thead>
                    <tr>
                        <th>Method</th>
                        <th>Path</th>
                        <th>Controller</th>
                        <th>Handler</th>
                        <th>Category</th>
                    </tr>
                </thead>

                <tbody id="route-table">
                    <tr>
                        <td colspan="5">
                            Loading routes...
                        </td>
                    </tr>
                </tbody>

            </table>

        </section>

        <p id="route-count" class="muted"></p>

    </main>

    <script src="/static/routes/routes.js"></script>

    </body>
    </html>
    '''


    # ================================================================
    # 404 view
    # ================================================================

    def generate_not_found_view() -> str:

        return r'''<!DOCTYPE html>
    <html lang="en">

    <head>

        <meta charset="UTF-8">

        <meta
            name="viewport"
            content="width=device-width, initial-scale=1.0"
        >

        <title>404 - Route not found</title>

        <link
            rel="stylesheet"
            href="/static/routes/routes.css"
        >

    </head>

    <body>

    <main class="not-found">

        <div class="error-code">404</div>

        <h1>Route not found</h1>

        <p>
            The requested endpoint could not be found.
        </p>

        <a href="/dev/routes">
            Open route dashboard
        </a>

    </main>

    </body>
    </html>
    '''


    # ================================================================
    # CSS
    # ================================================================

    def generate_css() -> str:

        return r'''* {
        box-sizing: border-box;
    }

    :root {
        color-scheme: dark;

        --background: #07111f;
        --surface: #101e32;
        --border: #25374e;
        --text: #edf3fb;
        --muted: #91a4bc;
        --accent: #4e8cff;
    }

    body {
        margin: 0;
        min-height: 100vh;

        font-family:
            Inter,
            "Segoe UI",
            Arial,
            sans-serif;

        background: var(--background);
        color: var(--text);
    }

    .topbar {
        height: 70px;

        display: flex;
        align-items: center;
        justify-content: space-between;

        padding: 0 5%;

        background: #0d1a2d;
        border-bottom: 1px solid var(--border);
    }

    .brand-mark {
        display: inline-grid;
        place-items: center;

        width: 35px;
        height: 35px;

        margin-right: 12px;

        background: var(--accent);
        border-radius: 10px;

        font-weight: 800;
    }

    .environment {
        color: #91c4ff;
        font-size: 11px;
        font-weight: 800;
        letter-spacing: 1.5px;
    }

    .container {
        width: min(1400px, 92%);
        margin: 45px auto;
    }

    .hero {
        display: flex;
        align-items: center;
        justify-content: space-between;

        gap: 20px;
        margin-bottom: 30px;
    }

    .hero h1 {
        margin: 8px 0;
        font-size: clamp(27px, 4vw, 38px);
    }

    .eyebrow {
        color: #7baaff;
        font-size: 11px;
        font-weight: 800;
        letter-spacing: 2px;
    }

    .muted {
        color: var(--muted);
    }

    button {
        padding: 12px 20px;

        border: 0;
        border-radius: 9px;

        background: var(--accent);
        color: white;

        cursor: pointer;
        font-weight: 700;
    }

    .stats {
        display: grid;
        grid-template-columns: repeat(5, 1fr);

        gap: 14px;
        margin-bottom: 25px;
    }

    .stat-card {
        padding: 20px;

        background: var(--surface);
        border: 1px solid var(--border);
        border-radius: 13px;
    }

    .stat-card span {
        display: block;
        color: var(--muted);
        font-size: 12px;
    }

    .stat-card strong {
        display: block;
        margin-top: 10px;
        font-size: 28px;
    }

    .toolbar {
        display: flex;
        gap: 12px;
        margin-bottom: 20px;
    }

    input,
    select {
        min-width: 0;
        padding: 13px;

        background: var(--surface);
        color: var(--text);

        border: 1px solid var(--border);
        border-radius: 9px;
    }

    input {
        flex: 1;
    }

    .table-wrapper {
        overflow-x: auto;

        border: 1px solid var(--border);
        border-radius: 13px;
    }

    table {
        width: 100%;
        border-collapse: collapse;
        min-width: 850px;
    }

    th,
    td {
        text-align: left;
        padding: 15px;

        border-bottom: 1px solid var(--border);
    }

    th {
        color: var(--muted);
        background: #0e1b2e;

        font-size: 12px;
        text-transform: uppercase;
    }

    td {
        font-size: 13px;
    }

    tbody tr:hover {
        background: #14253c;
    }

    .method {
        display: inline-block;

        padding: 5px 8px;
        border-radius: 6px;

        font-size: 10px;
        font-weight: 800;
    }

    .method-get {
        background: #123c35;
        color: #76e2bd;
    }

    .method-post {
        background: #19365b;
        color: #8bbcff;
    }

    .method-put,
    .method-patch {
        background: #483719;
        color: #f4ca78;
    }

    .method-delete {
        background: #4b2029;
        color: #ff9aa7;
    }

    .method-options,
    .method-head {
        background: #33304d;
        color: #c7b9ff;
    }

    .path {
        font-family: Consolas, monospace;
        overflow-wrap: anywhere;
    }

    .not-found {
        min-height: 100vh;

        display: flex;
        align-items: center;
        justify-content: center;
        flex-direction: column;

        text-align: center;
        padding: 25px;
    }

    .error-code {
        font-size: clamp(90px, 18vw, 170px);
        font-weight: 900;
        color: var(--accent);
    }

    .not-found a {
        color: #8bbcff;
        text-decoration: none;
    }

    @media (max-width: 850px) {
        .stats {
            grid-template-columns: repeat(2, 1fr);
        }

        .toolbar {
            flex-direction: column;
        }

        .hero {
            align-items: flex-start;
            flex-direction: column;
        }
    }
    '''


    # ================================================================
    # JavaScript
    # ================================================================

    def generate_js() -> str:

        return r'''let allRoutes = [];

    const $ = selector =>
        document.querySelector(selector);

    function updateStats(documentData) {

        const methods = documentData.method_counts || {};

        $("#total-routes").textContent =
            documentData.route_count || 0;

        $("#get-routes").textContent =
            methods.GET || 0;

        $("#post-routes").textContent =
            methods.POST || 0;

        $("#put-routes").textContent =
            methods.PUT || 0;

        $("#delete-routes").textContent =
            methods.DELETE || 0;
    }

    function createCell(value, className = "") {

        const cell = document.createElement("td");

        cell.textContent = value ?? "";

        if (className) {
            cell.className = className;
        }

        return cell;
    }

    function renderRoutes() {

        const tbody = $("#route-table");

        const query = $("#search").value.toLowerCase();

        const method = $("#method-filter").value;

        const category = $("#category-filter").value;

        const filtered = allRoutes.filter(route => {

            const text = [
                route.path,
                route.controller,
                route.handler,
                route.category,
            ].join(" ").toLowerCase();

            return (
                text.includes(query) &&
                (!method || route.method === method) &&
                (!category || route.category === category)
            );
        });

        tbody.replaceChildren();

        if (!filtered.length) {

            const row = document.createElement("tr");

            row.appendChild(
                createCell(
                    "No matching routes found.",
                )
            );

            tbody.appendChild(row);

        } else {

            for (const route of filtered) {

                const row = document.createElement("tr");

                const methodCell = createCell(
                    route.method,
                    "method method-" +
                    route.method.toLowerCase()
                );

                const pathCell = createCell(
                    route.path,
                    "path"
                );

                row.appendChild(methodCell);

                row.appendChild(pathCell);

                row.appendChild(
                    createCell(route.controller)
                );

                row.appendChild(
                    createCell(route.handler)
                );

                row.appendChild(
                    createCell(route.category)
                );

                tbody.appendChild(row);
            }
        }

        $("#route-count").textContent =
            `${filtered.length} of ${allRoutes.length} routes`;
    }

    async function loadRoutes() {

        const tbody = $("#route-table");

        try {

            const response = await fetch(
                "/dev/routes.json",
                {
                    cache: "no-store",
                    credentials: "same-origin"
                }
            );

            if (!response.ok) {
                throw new Error("Unable to retrieve route inventory.");
            }

            const data = await response.json();

            allRoutes = data.routes || [];

            updateStats(data);

            renderRoutes();

        } catch (error) {

            tbody.replaceChildren();

            const row = document.createElement("tr");

            row.appendChild(
                createCell(error.message)
            );

            tbody.appendChild(row);
        }
    }

    $("#search").addEventListener(
        "input",
        renderRoutes
    );

    $("#method-filter").addEventListener(
        "change",
        renderRoutes
    );

    $("#category-filter").addEventListener(
        "change",
        renderRoutes
    );

    $("#refresh").addEventListener(
        "click",
        loadRoutes
    );

    loadRoutes();
    '''


    # ================================================================
    # Report generation
    # ================================================================

    def generate_report(
        routes: list[RouteInfo],
        duplicates: dict[str, list[RouteInfo]],
    ) -> str:

        lines = [
            "DROGON ROUTE DISCOVERY REPORT",
            "=============================",
            "",
            f"Total discovered routes: {len(routes)}",
            f"Duplicate method/path combinations: {len(duplicates)}",
            "",
        ]

        if duplicates:

            lines.extend([
                "DUPLICATE ROUTES",
                "----------------",
            ])

            for key, entries in duplicates.items():

                lines.append(key)

                for route in entries:

                    lines.append(
                        f"    {route.controller}::{route.handler}"
                    )

            lines.append("")

        lines.extend([
            "DISCOVERED ROUTES",
            "-----------------",
            "",
        ])

        for route in routes:

            lines.append(
                f"{route.method:8} "
                f"{route.path:40} "
                f"{route.controller}::{route.handler}"
            )

            lines.append(
                f"         Source: {route.source_file}"
            )

        return "\n".join(lines) + "\n"


    # ================================================================
    # Main generator
    # ================================================================

    def generate(
        root: Path,
        force: bool = False,
        dry_run: bool = False,
    ) -> list[RouteInfo]:

        root = root.resolve()

        routes = discover_routes(root)

        duplicates = find_duplicates(routes)

        document = build_route_document(routes)

        report = generate_report(
            routes,
            duplicates,
        )

        outputs = {

            root / ".drogon-admin" / "routes" / "routes.json":
                json.dumps(
                    document,
                    indent=4,
                ) + "\n",

            root / ".drogon-admin" / "routes" /
            "registration-report.txt":
                report,

            root / "controllers" / "RouteDashboardCtrl.h":
                generate_dashboard_header(),

            root / "controllers" / "RouteDashboardCtrl.cc":
                generate_dashboard_source(),

            root / "views" / "RouteDashboard.csp":
                generate_dashboard_view(),

            root / "views" / "RouteNotFound.csp":
                generate_not_found_view(),

            root / "static" / "routes" / "routes.css":
                generate_css(),

            root / "static" / "routes" / "routes.js":
                generate_js(),
        }

        print()
        print("DROGON ROUTE GENERATOR")
        print("======================")
        print(f"Routes discovered: {len(routes)}")
        print(f"Duplicate routes: {len(duplicates)}")
        print()

        for path, content in outputs.items():

            if dry_run:

                print(
                    f"[DRY-RUN] Would generate: {path}"
                )

                continue

            if path.exists() and not force:

                print(
                    f"[SKIP] Existing file preserved: {path}"
                )

                continue

            path.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            path.write_text(
                content,
                encoding="utf-8",
            )

            print(
                f"[GENERATED] {path}"
            )

        return routes


    # ================================================================
    # CLI
    # ================================================================

    def build_parser() -> argparse.ArgumentParser:

        parser = argparse.ArgumentParser(
            description=(
                "Discover Drogon routes and generate "
                "a development route dashboard."
            )
        )

        parser.add_argument(
            "--root",
            type=Path,
            default=Path.cwd(),
        )

        parser.add_argument(
            "--dry-run",
            action="store_true",
        )

        parser.add_argument(
            "--force",
            action="store_true",
        )

        parser.add_argument(
            "--list",
            action="store_true",
            help="Print discovered routes without generating files.",
        )

        parser.add_argument(
            "--strict",
            action="store_true",
            help="Return an error if duplicate routes are discovered.",
        )

        return parser


    def main() -> int:

        parser = build_parser()

        args = parser.parse_args()

        try:

            root = args.root.resolve()

            routes = discover_routes(root)

            duplicates = find_duplicates(routes)

            if args.list:

                for route in routes:

                    print(
                        f"{route.method:8} "
                        f"{route.path:40} "
                        f"{route.controller}::{route.handler}"
                    )

                print()
                print(
                    f"Total: {len(routes)}"
                )

            else:

                generate(
                    root=root,
                    force=args.force,
                    dry_run=args.dry_run,
                )

            if args.strict and duplicates:

                print(
                    f"[ERROR] {len(duplicates)} duplicate route combinations found.",
                    file=sys.stderr,
                )

                return 1

            return 0

        except (
            RouteGeneratorError,
            OSError,
        ) as exc:

            print(
                f"[ERROR] {exc}",
                file=sys.stderr,
            )

            return 1
    main()


def documentation():
    #!/usr/bin/env python3
    """
    Standalone Drogon project inspector/documentation generator.

    Generates:
    README.md
    controllers/AboutCtrl.h and .cc
    views/About.csp
    static/about/about.css
    .drogon-admin/project-manifest.json
    .drogon-admin/documentation-report.json

    No third-party Python dependencies. Does not connect to a live database.
    """


    IGNORED_DIRS = {
        ".git", ".idea", ".vscode", "__pycache__", "build", "cmake-build-debug",
        "cmake-build-release", "node_modules", "venv", ".venv", "dist", "target",
        ".drogon-admin",
    }
    CPP_EXTENSIONS = {".h", ".hh", ".hpp", ".cc", ".cpp", ".cxx"}
    DB_KEYWORDS = {
        "sqlite": "SQLite", "postgres": "PostgreSQL", "mysql": "MySQL",
        "mariadb": "MariaDB", "mongodb": "MongoDB",
    }
    HTTP_METHODS = {
        "Get": "GET", "Post": "POST", "Put": "PUT", "Patch": "PATCH",
        "Delete": "DELETE", "Options": "OPTIONS", "Head": "HEAD",
    }

    class GeneratorError(Exception):
        """Expected generator failure."""

    @dataclass
    class ModelRecord:
        name: str
        header: str
        source: str
        table: str = "Not detected"
        primary_key: str = "Not detected"
        columns: list[str] | None = None

    @dataclass
    class RouteRecord:
        controller: str
        handler: str
        method: str
        path: str
        source: str

    def read_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def relpath(path: Path, root: Path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.as_posix()

    def discover_files(root: Path, extensions: set[str] | None = None) -> list[Path]:
        out = []
        for p in root.rglob("*"):
            if not p.is_file() or any(part in IGNORED_DIRS for part in p.parts):
                continue
            if extensions is not None and p.suffix.lower() not in extensions:
                continue
            out.append(p)
        return sorted(out)

    def strip_cpp_comments(text: str) -> str:
        """Remove C++ comments without damaging quoted strings/chars."""
        out, i = [], 0
        string = charlit = line = block = escaped = False
        while i < len(text):
            c = text[i]
            n = text[i + 1] if i + 1 < len(text) else ""
            if line:
                if c == "\n":
                    line = False
                    out.append(c)
                i += 1
                continue
            if block:
                if c == "*" and n == "/":
                    block = False
                    i += 2
                    continue
                if c == "\n":
                    out.append(c)
                i += 1
                continue
            if string or charlit:
                out.append(c)
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif string and c == '"':
                    string = False
                elif charlit and c == "'":
                    charlit = False
                i += 1
                continue
            if c == "/" and n == "/":
                line = True
                i += 2
                continue
            if c == "/" and n == "*":
                block = True
                i += 2
                continue
            if c == '"':
                string = True
            elif c == "'":
                charlit = True
            out.append(c)
            i += 1
        return "".join(out)

    def find_balanced(source: str, opening: int, left: str = "(", right: str = ")") -> str | None:
        """Return contents of a balanced delimiter pair; handles strings/chars."""
        if opening >= len(source) or source[opening] != left:
            return None
        depth = 0
        in_string = in_char = escaped = False
        for i in range(opening, len(source)):
            c = source[i]
            if in_string or in_char:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif in_string and c == '"':
                    in_string = False
                elif in_char and c == "'":
                    in_char = False
                continue
            if c == '"':
                in_string = True
            elif c == "'":
                in_char = True
            elif c == left:
                depth += 1
            elif c == right:
                depth -= 1
                if depth == 0:
                    return source[opening + 1:i]
        return None

    def split_cpp_args(source: str) -> list[str]:
        args, current = [], []
        depth = 0
        string = charlit = escaped = False
        for c in source:
            if string or charlit:
                current.append(c)
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif string and c == '"':
                    string = False
                elif charlit and c == "'":
                    charlit = False
                continue
            if c == '"':
                string = True
                current.append(c)
                continue
            if c == "'":
                charlit = True
                current.append(c)
                continue
            if c in "([{<":
                depth += 1
            elif c in ")]}>":
                depth = max(0, depth - 1)
            if c == "," and depth == 0:
                args.append("".join(current).strip())
                current = []
            else:
                current.append(c)
        if current or args:
            args.append("".join(current).strip())
        return args

    def macro_calls(source: str, macro: str) -> list[str]:
        calls = []
        pattern = re.compile(r"\b" + re.escape(macro) + r"\s*\(")
        for m in pattern.finditer(source):
            start = source.find("(", m.start())
            body = find_balanced(source, start)
            if body is not None:
                calls.append(body)
        return calls

    def discover_models(root: Path) -> list[ModelRecord]:
        files = discover_files(root, CPP_EXTENSIONS)
        headers = [p for p in files if p.suffix.lower() in {".h", ".hh", ".hpp"}]
        sources = [p for p in files if p.suffix.lower() in {".cc", ".cpp", ".cxx"}]
        records = []
        for header in headers:
            clean = strip_cpp_comments(read_text(header))
            # Supports Drogon generated models in namespace drogon_model::<db>.
            match = re.search(
                r"namespace\s+drogon_model\s*\{\s*namespace\s+\w+\s*\{[\s\S]*?"
                r"\bclass\s+(\w+)\s*(?:final\s*)?(?:\{|:)",
                clean,
            )
            if not match:
                continue
            model = match.group(1)
            src = next((p for p in sources if p.stem == header.stem), None)
            combined = clean + "\n" + strip_cpp_comments(read_text(src)) if src else clean
            table = re.search(r'\btableName\s*=\s*"([^"]+)"', combined)
            pk = re.search(r'\bprimaryKeyName\s*=\s*"([^"]+)"', combined)
            columns = []
            # Metadata often looks like: { "column", ... }. Keep conservative.
            meta = re.search(r"metaData_\s*\[\s*\]\s*=\s*\{([\s\S]*?)\}\s*;", combined)
            if meta:
                columns = list(dict.fromkeys(re.findall(r'\{\s*"([^"]+)"', meta.group(1))))
            records.append(ModelRecord(
                model, relpath(header, root), relpath(src, root) if src else "Not found",
                table.group(1) if table else "Not detected",
                pk.group(1) if pk else "Not detected",
                columns or None,
            ))
        return records

    def discover_routes(root: Path) -> list[RouteRecord]:
        dirs = [root / "controllers", root / "controller"]
        headers = []
        for d in dirs:
            if d.exists():
                headers.extend(d.rglob("*.h"))
        result = []
        for h in sorted(set(headers)):
            source = strip_cpp_comments(read_text(h))
            cls = re.search(r"\bclass\s+(\w+)\s*:\s*public\s+drogon::HttpController\s*<", source)
            controller = cls.group(1) if cls else h.stem
            for body in macro_calls(source, "ADD_METHOD_TO"):
                parts = split_cpp_args(body)
                if len(parts) < 3:
                    continue
                handler = re.search(r"(?:(\w+)\s*::\s*)?(\w+)\s*$", parts[0])
                path = re.fullmatch(r'"((?:\\.|[^"\\])*)"', parts[1])
                if not handler or not path:
                    continue
                route_controller = handler.group(1) or controller
                route_path = bytes(path.group(1), "utf-8").decode("unicode_escape")
                method_expr = ",".join(parts[2:])
                for name, verb in HTTP_METHODS.items():
                    if re.search(r"(?:drogon::)?\b" + name + r"\b", method_expr):
                        result.append(RouteRecord(route_controller, handler.group(2), verb, route_path, relpath(h, root)))
        # De-duplicate repeated macro/method detections.
        unique = {(r.controller, r.handler, r.method, r.path, r.source): r for r in result}
        return sorted(unique.values(), key=lambda r: (r.path, r.method, r.controller))

    def strip_json_comments(source: str) -> str:
        # JSON comment removal, preserving quoted strings.
        out, i = [], 0
        string = escaped = line = block = False
        while i < len(source):
            c = source[i]
            n = source[i + 1] if i + 1 < len(source) else ""
            if line:
                if c == "\n":
                    line = False
                    out.append(c)
                i += 1
                continue
            if block:
                if c == "*" and n == "/":
                    block = False
                    i += 2
                    continue
                if c == "\n":
                    out.append(c)
                i += 1
                continue
            if string:
                out.append(c)
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    string = False
                i += 1
                continue
            if c == '"':
                string = True
                out.append(c)
            elif c == "/" and n == "/":
                line = True
                i += 2
                continue
            elif c == "/" and n == "*":
                block = True
                i += 2
                continue
            else:
                out.append(c)
            i += 1
        if block:
            raise GeneratorError("Unterminated block comment in JSON-like config.")
        return "".join(out)

    def discover_relationships(root: Path) -> dict[str, Any]:
        candidates = [root / "models" / "model.json", root / "model.json"]
        p = next((x for x in candidates if x.is_file()), None)
        if not p:
            return {"detected": False, "source": None, "details": {}, "warning": None}
        try:
            obj = json.loads(strip_json_comments(read_text(p)))
            details = obj.get("relationships", {}) if isinstance(obj, dict) else {}
            return {"detected": True, "source": relpath(p, root), "details": details, "warning": None}
        except (json.JSONDecodeError, GeneratorError, OSError) as e:
            return {"detected": False, "source": relpath(p, root), "details": {}, "warning": str(e)}

    def discover_technologies(root: Path) -> dict[str, list[str]]:
        files = discover_files(root)
        texts = []
        for p in files:
            if p.suffix.lower() in CPP_EXTENSIONS | {".json", ".txt", ".cmake", ".py", ".js", ".jsx", ".ts", ".tsx"}:
                texts.append(read_text(p))
        all_text = "\n".join(texts).lower()
        backend = ["Drogon"] if "drogon" in all_text else []
        frontend, python, databases, build = [], [], [], []
        if any(p.name == "CMakeLists.txt" for p in files): build.append("CMake")
        if any(p.name == "package.json" for p in files): frontend.append("Node.js ecosystem")
        if any(p.suffix.lower() in {".jsx", ".tsx"} for p in files): frontend.append("JSX/TSX")
        if any(p.suffix.lower() == ".js" for p in files): frontend.append("JavaScript")
        if any(p.suffix.lower() == ".css" for p in files): frontend.append("CSS")
        if any(p.suffix.lower() == ".py" for p in files): python.append("Python")
        for key, value in DB_KEYWORDS.items():
            if key in all_text: databases.append(value)
        return {"backend": backend, "frontend": sorted(set(frontend)), "python": python,
                "database_candidates": sorted(set(databases)), "build_system": build}

    def discover_tree(root: Path, max_depth: int = 3) -> list[str]:
        lines = []
        def walk(folder: Path, depth: int):
            if depth > max_depth:
                return
            try:
                entries = sorted(folder.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            except OSError:
                return
            for e in entries:
                if e.name in IGNORED_DIRS:
                    continue
                lines.append("    " * depth + e.name + ("/" if e.is_dir() else ""))
                if e.is_dir():
                    walk(e, depth + 1)
        walk(root, 0)
        return lines

    def build_report(root: Path) -> dict[str, Any]:
        models = discover_models(root)
        routes = discover_routes(root)
        tech = discover_technologies(root)
        config_files = [relpath(p, root) for p in
                        (root / "config.json", root / "config" / "config.json", root / "config" / "database.json")
                        if p.exists()]
        controllers = sorted(p.stem for p in (root / "controllers").glob("*.h")) if (root / "controllers").exists() else []
        filters = sorted(p.stem for p in (root / "filters").glob("*.h")) if (root / "filters").exists() else []
        views = sorted(p.name for p in (root / "views").glob("*") if p.is_file()) if (root / "views").exists() else []
        return {
            "project_name": root.name,
            "project_root": str(root),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "technologies": tech,
            "models": [asdict(x) for x in models],
            "routes": [asdict(x) for x in routes],
            "route_count": len(routes),
            "route_method_counts": dict(Counter(r.method for r in routes)),
            "controllers": controllers,
            "filters": filters,
            "views": views,
            "database": {"configuration_files": config_files, "live_database_checked": False,
                        "note": "Configuration files are detected; no live connection was attempted."},
            "relationships": discover_relationships(root),
            "directory_structure": discover_tree(root),
            "warnings": [
                "No live database connection or schema inspection was performed.",
                "Route discovery recognizes ADD_METHOD_TO declarations; dynamic registration may be missed.",
                "Column metadata is reported only when safely extracted from generated ORM metadata.",
            ],
        }

    def tech_flat(report: dict[str, Any]) -> list[str]:
        t = report.get("technologies", {})
        return sorted({x for values in t.values() for x in values})

    def model_markdown(models: list[dict]) -> str:
        if not models:
            return "No Drogon ORM models were detected.\n"
        chunks = []
        for m in models:
            cols = ", ".join(f"`{x}`" for x in (m.get("columns") or [])) or "Not detected"
            chunks.append(f"""### {m['name']}

    | Property | Value |
    |---|---|
    | ORM class | `{m['name']}` |
    | Table | `{m['table']}` |
    | Primary key | `{m['primary_key']}` |
    | Header | `{m['header']}` |
    | Source | `{m['source']}` |
    | Columns | {cols} |
    """)
        return "\n".join(chunks)

    def route_markdown(routes: list[dict]) -> str:
        if not routes:
            return "No static `ADD_METHOD_TO` routes were detected.\n"
        rows = ["| Method | Path | Controller | Handler | Source |", "|---|---|---|---|---|"]
        for r in routes:
            rows.append(f"| `{r['method']}` | `{r['path']}` | `{r['controller']}` | `{r['handler']}` | `{r['source']}` |")
        return "\n".join(rows)

    def generate_readme(report: dict) -> str:
        name = report["project_name"]
        technologies = tech_flat(report)
        model_sections = model_markdown(report["models"])
        route_sections = route_markdown(report["routes"])
        tree = "\n".join(report["directory_structure"]) or "(empty)"
        rel = report["relationships"]
        relationships = json.dumps(rel.get("details", {}), indent=2, ensure_ascii=False) if rel.get("detected") else "No relationship configuration detected."
        db_files = report["database"]["configuration_files"]
        return f"""# {name}

    ## Overview
    Generated project documentation based on source files present in this project. This report does not connect to a live database.

    ## Technologies
    {chr(10).join('- ' + x for x in technologies) if technologies else '- Not detected'}

    ## Project structure
    ```text
    {tree}
    ```

    ## Data models
    {model_sections}

    ## Database configuration
    {chr(10).join('- `' + x + '`' for x in db_files) if db_files else 'No recognized database configuration file detected.'}

    ## Model relationships
    ```json
    {relationships}
    ```

    ## HTTP routes
    {route_sections}

    ## Building
    If the project uses CMake:
    ```bash
    cmake -S . -B build
    cmake --build build
    ```
    The required Drogon installation, targets, and database services depend on this project's configuration.

    ## Admin interface
    If an admin generator is installed and compiled, its route depends on that generator's configuration.

    ## Documentation limitations
    {chr(10).join('- ' + w for w in report['warnings'])}

    ---
    Generated by the standalone Drogon project inspector.
    """

    def about_controller() -> tuple[str, str]:
        header = """#pragma once
    #include <drogon/HttpController.h>

    class AboutCtrl : public drogon::HttpController<AboutCtrl>
    {
    public:
        METHOD_LIST_BEGIN
        ADD_METHOD_TO(AboutCtrl::about, "/about", drogon::Get);
        METHOD_LIST_END

        void about(const drogon::HttpRequestPtr &req,
                std::function<void(const drogon::HttpResponsePtr &)> &&callback);
    };
    """
        source = """#include "AboutCtrl.h"
    #include <drogon/HttpResponse.h>
    #include <drogon/drogon.h>

    void AboutCtrl::about(const drogon::HttpRequestPtr &req,
                        std::function<void(const drogon::HttpResponsePtr &)> &&callback)
    {
        auto response = drogon::HttpResponse::newHttpViewResponse("About");
        callback(response);
    }
    """
        return header, source

    def about_view(report: dict) -> str:
        name = escape(report["project_name"])
        technologies = tech_flat(report)
        tags = "\n".join(f'<span class="tag">{escape(t)}</span>' for t in technologies)
        if not tags:
            tags = '<span class="tag">Drogon C++ Framework</span>'
        return f"""<!DOCTYPE html>
    <html lang="en">
    <head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>About {name}</title>
    <link rel="stylesheet" href="/static/about/about.css">
    </head>
    <body>
    <main class="page">
    <header><a class="brand" href="/">PROJECT<span>.</span></a><nav><a href="/">Home</a><a href="/admin/">Admin</a></nav></header>
    <section class="hero"><small>PROJECT INFORMATION</small><h1>About <span>{name}</span></h1>
    <p>Overview of the technologies and components detected in this application.</p></section>
    <section class="stats"><article><b>{len(report['models'])}</b><span>Models</span></article><article><b>{len(report['routes'])}</b><span>Routes</span></article><article><b>{len(technologies)}</b><span>Technologies</span></article></section>
    <section class="card"><h2>Technology stack</h2><div class="tags">{tags}</div></section>
    <section class="card"><h2>Architecture</h2><p>This application uses the Drogon C++ framework. Controllers expose HTTP endpoints, while the application model and configured database form the data layer.</p><p>This generated page is informational and does not inspect a live database.</p></section>
    <footer><span>{name}</span><span>Powered by Drogon</span></footer>
    </main></body></html>
    """

    def about_css() -> str:
        return """*{box-sizing:border-box} :root{color-scheme:dark;--bg:#07111f;--surface:#0d1b2d;--border:rgba(148,163,184,.16);--text:#e8eef7;--muted:#91a1b7;--accent:#48a9ff}
    body{margin:0;min-height:100vh;background:radial-gradient(circle at 15% 10%,rgba(37,99,235,.16),transparent 35%),var(--bg);color:var(--text);font:16px/1.7 Inter,"Segoe UI",Arial,sans-serif}
    a{color:inherit;text-decoration:none}.page{width:min(1080px,calc(100% - 36px));margin:auto}
    header{display:flex;justify-content:space-between;align-items:center;padding:24px 0;border-bottom:1px solid var(--border)}
    .brand{font-weight:900;letter-spacing:1px}.brand span,small,h2{color:var(--accent)}nav{display:flex;gap:24px;color:var(--muted)}
    .hero{padding:72px 0 40px;max-width:760px}.hero h1{font-size:clamp(36px,6vw,64px);line-height:1.15;margin:12px 0}.hero h1 span{color:var(--accent)}.hero p{color:var(--muted)}
    .stats{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-bottom:22px}.stats article,.card{border:1px solid var(--border);border-radius:16px;background:var(--surface);padding:24px}.stats b{display:block;font-size:34px;color:var(--accent)}.stats span{color:var(--muted)}
    .card{margin:16px 0}.card h2{margin-top:0}.tags{display:flex;flex-wrap:wrap;gap:10px}.tag{padding:7px 12px;border:1px solid rgba(72,169,255,.25);border-radius:30px;background:rgba(72,169,255,.08);color:#a8d8ff}
    .card p{color:var(--muted)}footer{display:flex;justify-content:space-between;color:var(--muted);padding:30px 0;border-top:1px solid var(--border);margin-top:40px;font-size:13px}
    @media(max-width:600px){.stats{grid-template-columns:1fr}.hero{padding-top:48px}.card{padding:20px}footer{flex-direction:column}}
    """

    def write_file(path: Path, content: str, force: bool = False) -> bool:
        if path.exists() and not force:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return True

    def write_json(path: Path, obj: Any, force: bool = False) -> bool:
        return write_file(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n", force)

    def manifest(report: dict, root: Path) -> dict:
        return {
            "generator": "Standalone Drogon Project Inspector",
            "version": "2.0.0",
            "project": report["project_name"],
            "generated_at": report["generated_at"],
            "documentation": {
                "readme": "README.md",
                "about_route": "/about",
                "about_controller": "controllers/AboutCtrl.cc",
                "about_view": "views/About.csp",
                "about_stylesheet": "static/about/about.css",
            },
            "detected": {
                "models": len(report["models"]),
                "routes": len(report["routes"]),
                "technologies": tech_flat(report),
            },
            "generators": {
                "admin": {"file": "admin.py", "status": "available" if (root / "admin.py").is_file() else "not detected"},
                "filter": {"file": "filter_gen.py", "status": "available" if (root / "filter_gen.py").is_file() else "not detected"},
                "authentication": {"file": "auth_gen.py", "status": "available" if (root / "auth_gen.py").is_file() else "not detected"},
            },
        }

    def generate(root: Path, force: bool = False, no_about: bool = False) -> dict:
        report = build_report(root)
        outcomes = {}
        outcomes["README.md"] = write_file(root / "README.md", generate_readme(report), force)
        if not no_about:
            route_exists = any(r["path"] == "/about" and r["method"] == "GET" for r in report["routes"])
            if route_exists:
                outcomes["about"] = "skipped: GET /about route already detected"
            else:
                h, c = about_controller()
                outcomes["controllers/AboutCtrl.h"] = write_file(root / "controllers/AboutCtrl.h", h, force)
                outcomes["controllers/AboutCtrl.cc"] = write_file(root / "controllers/AboutCtrl.cc", c, force)
                outcomes["views/About.csp"] = write_file(root / "views/About.csp", about_view(report), force)
                outcomes["static/about/about.css"] = write_file(root / "static/about/about.css", about_css(), force)
        outcomes["manifest"] = write_json(root / ".drogon-admin/project-manifest.json", manifest(report, root), force)
        outcomes["report"] = write_json(root / ".drogon-admin/documentation-report.json", report, force)
        return {"report": report, "outcomes": outcomes}

    def print_summary(result: dict) -> None:
        report, outcomes = result["report"], result["outcomes"]
        print("=" * 64)
        print("DROGON PROJECT INSPECTOR")
        print("=" * 64)
        print(f"Project: {report['project_name']}")
        print(f"Models: {len(report['models'])}")
        print(f"Routes: {len(report['routes'])}")
        print(f"Technologies: {', '.join(tech_flat(report)) or 'Not detected'}")
        print("\nGenerated files:")
        for name, status in outcomes.items():
            if isinstance(status, bool):
                print(f"  {name}: {'WRITTEN' if status else 'PRESERVED (exists)'}")
            else:
                print(f"  {name}: {status}")
        print("=" * 64)

    def main(argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(description="Standalone Drogon project documentation/inspection generator.")
        parser.add_argument("--root", default=".", help="Drogon project root (default: current directory)")
        parser.add_argument("--force", action="store_true", help="Overwrite generated files")
        parser.add_argument("--dry-run", action="store_true", help="Inspect only; write no files")
        parser.add_argument("--no-about", action="store_true", help="Do not generate About controller/view/CSS")
        parser.add_argument("--check", action="store_true", help="Inspect and report required documentation files")
        parser.add_argument("--summary", action="store_true", help="Print project summary only")
        args = parser.parse_args(argv)
        root = Path(args.root).expanduser().resolve()
        if not root.is_dir():
            print(f"ERROR: Project directory not found: {root}", file=sys.stderr)
            return 2
        try:
            report = build_report(root)
            if args.summary or args.dry_run:
                print_summary({"report": report, "outcomes": {}})
                if args.dry_run:
                    print("DRY RUN: no files written.")
                return 0
            if args.check:
                required = [root / "README.md"]
                if not args.no_about:
                    required += [root / "controllers/AboutCtrl.cc", root / "views/About.csp", root / "static/about/about.css"]
                missing = [str(p.relative_to(root)) for p in required if not p.exists()]
                print_summary({"report": report, "outcomes": {}})
                if missing:
                    print("Missing: " + ", ".join(missing))
                    return 1
                print("Required documentation files are present.")
                return 0
            result = generate(root, args.force, args.no_about)
            print_summary(result)
            print("\nReview generated files. Ensure AboutCtrl.cc is part of your build target,")
            print("and that Drogon is configured to serve /static and compile views.")
            return 0
        except (OSError, GeneratorError, json.JSONDecodeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    main()




def main() -> int:
    args = parse_arguments()

    root = Path(args.root).resolve()
    model_dir = (root / args.model_dir).resolve()

    try:
        validate_directories(root, model_dir)

        models = discover_models(
            root,
            model_dir,
            no_relationships=args.no_relationships,
        )

        config, plan = prepare_plan(
            root,
            model_dir,
            models,
            no_relationships=args.no_relationships,
        )

        print_model_summary(plan)

        warnings = collect_warnings(plan)
        print_warnings(warnings)

        validate_strict(warnings, args.strict)

        if args.list_models:
            return 0

        if args.print_plan:
            print()
            print(json.dumps(plan, indent=4, ensure_ascii=False))

        if args.dry_run:
            print()
            print("[dry-run] No controller or UI files were generated.")
            return 0

        # Persist discovered model and API information.
        print()
        print("[config] Saving Admin configuration...")

        save_updated_config(
            model_dir,
            config,
        )

        save_generation_plan(
            root,
            plan,
        )

        if not args.skip_controller:
            generate_controller_stage(
                root,
                config,
                plan,
                force=args.force,
            )

        if not args.skip_ui:
            generate_ui_stage(
                root,
                config,
                plan,
                force=args.force,
            )

        print_final_summary(
            root,
            plan,
            warnings,
        )
        try:
            print("Attempting to generate routes and 404 page ....")
            route_gen()
        except:
            print("Failed to generate the 404 page and routes dashboard")
        try:
            print("Attempting to build Documentations ....")
            documentation()
        except:
            print("Failed to build the project documentation!")
        return 0

    except (
        GeneratorError,
        DiscoveryError,
        ConfigurationError,
    ) as exc:
        print()
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    except KeyboardInterrupt:
        print("\n[interrupted] Generation cancelled.")
        return 130

    except Exception as exc:
        print()
        print(
            f"[UNEXPECTED ERROR] {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    

def fix_includes():
    
    SOURCE_EXTENSIONS = {".cc", ".h"}
    HEADER_EXTENSIONS = {".h", ".hh", ".hpp", ".hxx"}
    ALL_EXTENSIONS = HEADER_EXTENSIONS | {".cc", ".cpp", ".cxx", ".inc"}

    INCLUDE_RE = re.compile(
        r'^(\s*#\s*include\s*")([^"\r\n]*)(".*)$'
    )

    PLACEHOLDERS = re.compile(
        r"\[\[[^\]]*\]\]|\$\{[^}]*\}|\{\{[^}]*\}\}"
    )


    def scan_project(root):
        """Index existing files by their exact filename stem."""
        index = {}

        excluded = {
            ".git", "build", "node_modules", ".venv",
            "venv", ".include_backups",
        }

        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if any(part in excluded for part in path.relative_to(root).parts):
                continue
            if path.suffix.lower() not in ALL_EXTENSIONS:
                continue

            index.setdefault(path.stem.lower(), []).append(path)

        return index


    def expected_extension(include, source_file, index):
        """
        Infer the extension while preserving the original basename and path.
        Returns (extension, reason), or (None, reason).
        """
        cleaned = PLACEHOLDERS.sub("", include)
        cleaned = cleaned.replace("*", "").replace("?", "")

        # Remove only malformed trailing extension punctuation.
        cleaned = cleaned.rstrip(" .")

        basename = Path(cleaned).name
        if not basename:
            return None, "Filename is empty after removing placeholders"

        # Preserve the original filename stem, not a replacement filename.
        stem = Path(basename).stem if Path(basename).suffix else basename

        matches = index.get(stem.lower(), [])

        # Prefer a header if the include appears to be a generated header.
        headers = [
            p for p in matches
            if p.suffix.lower() in HEADER_EXTENSIONS
        ]

        if len(headers) == 1:
            return headers[0].suffix, "Matched existing header by stem"

        if len(headers) > 1:
            return None, "Multiple matching header extensions"

        if len(matches) == 1:
            return matches[0].suffix, "Matched unique existing file by stem"

        if len(matches) > 1:
            return None, "Multiple files share this stem"

        # If no matching file exists, don't guess.
        return None, "No existing file matches this filename stem"


    def repair_include(include, source_file, index):
        """Return a corrected include string, preserving its basename and path."""
        malformed = (
            include.endswith(".")
            or bool(PLACEHOLDERS.search(include))
            or "*" in include
            or "?" in include
        )

        if not malformed:
            return None, "Include does not appear malformed"

        extension, reason = expected_extension(include, source_file, index)

        if extension is None:
            return None, reason

        # Keep the original directory path and filename stem.
        # Only replace the malformed extension/template suffix.
        cleaned = PLACEHOLDERS.sub("", include)
        cleaned = cleaned.replace("*", "").replace("?", "")
        cleaned = cleaned.rstrip(" .")

        original_path = Path(cleaned)
        if original_path.suffix:
            corrected = str(original_path.with_suffix(extension))
        else:
            corrected = cleaned + extension

        return corrected, reason


    def main():
        parser = argparse.ArgumentParser()
        parser.add_argument("--root", default=".", help="Project root")
        parser.add_argument(
            "--apply", action="store_true",
            help="Apply repairs; default is dry-run"
        )
        args = parser.parse_args()

        root = Path(args.root).resolve()
        if not root.is_dir():
            parser.error(f"Not a directory: {root}")

        index = scan_project(root)
        backup_root = root / ".include_backups"
        report = []
        changed = 0

        for file in root.rglob("*"):
            if not file.is_file() or file.suffix.lower() not in SOURCE_EXTENSIONS:
                continue

            if ".include_backups" in file.parts:
                continue

            try:
                original = file.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue

            output = []
            file_changed = False

            for line_number, line in enumerate(original.splitlines(keepends=True), 1):
                match = INCLUDE_RE.match(line.rstrip("\r\n"))

                if not match:
                    output.append(line)
                    continue

                prefix, include, suffix = match.groups()
                corrected, reason = repair_include(include, file, index)

                if corrected is None or corrected == include:
                    if reason not in ("Include does not appear malformed",):
                        report.append({
                            "file": str(file.relative_to(root)),
                            "line": line_number,
                            "original": include,
                            "status": "unresolved",
                            "reason": reason,
                        })
                    output.append(line)
                    continue

                newline = "\r\n" if line.endswith("\r\n") else (
                    "\n" if line.endswith("\n") else ""
                )
                output.append(prefix + corrected + suffix + newline)
                file_changed = True
                changed += 1

                report.append({
                    "file": str(file.relative_to(root)),
                    "line": line_number,
                    "original": include,
                    "corrected": corrected,
                    "status": "fixed" if args.apply else "proposed",
                    "reason": reason,
                })

                print(
                    f"[{'FIX' if args.apply else 'CHECK'}] "
                    f"{file.relative_to(root)}:{line_number}\n"
                    f"    {include}\n"
                    f" -> {corrected}"
                )

            if file_changed: # and args.apply:
                relative = file.relative_to(root)
                backup = backup_root / relative
                backup.parent.mkdir(parents=True, exist_ok=True)

                if not backup.exists():
                    shutil.copy2(file, backup)

                file.write_text("".join(output), encoding="utf-8")

        report_path = root / "include_fix_report.json"
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        print("\nSummary")
        print(f"Repairs {'applied' if args.apply else 'proposed'}: {changed}")
        print(f"Report: {report_path}")
        if args.apply:
            print(f"Backups: {backup_root}")
        else:
            print("Dry-run only. Add --apply to make the changes.")
            print("The script has been hard coded to ignore this switch.\n please edit it in main function to restore!")


    main()


if __name__ == "__main__":
    fix_includes()
    raise SystemExit(main())
