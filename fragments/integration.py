#!/usr/bin/env python3
"""
Drogon Project Integration and Documentation Generator
=======================================================

Generates:
    README.md
    controllers/AboutCtrl.h
    controllers/AboutCtrl.cc
    views/About.csp
    static/about/about.css

Also generates:
    .drogon-admin/project-manifest.json
    .drogon-admin/documentation-report.json

Documentation is derived from files actually discovered in the
project. Unknown information is reported rather than invented.

This module does not connect to a live database.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# ================================================================
# Exceptions and data structures
# ================================================================

class IntegrationError(Exception):
    pass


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


# ================================================================
# Project configuration
# ================================================================

IGNORED_DIRECTORIES = {
    ".git",
    ".idea",
    ".vscode",
    "__pycache__",
    "build",
    "cmake-build-debug",
    "cmake-build-release",
    "node_modules",
    "venv",
    ".venv",
    "dist",
    "target",
    ".drogon-admin",
}

SOURCE_EXTENSIONS = {
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
}

DATABASE_KEYWORDS = {
    "sqlite": "SQLite",
    "postgres": "PostgreSQL",
    "mysql": "MySQL",
    "mariadb": "MariaDB",
    "mongodb": "MongoDB",
}


def read_text(path: Path) -> str:

    try:
        return path.read_text(
            encoding="utf-8",
            errors="replace",
        )

    except OSError:
        return ""


def relative_path(
    path: Path,
    root: Path,
) -> str:

    try:
        return str(path.relative_to(root)).replace("\\", "/")

    except ValueError:
        return str(path)


def discover_files(
    root: Path,
    extensions: set[str] | None = None,
) -> list[Path]:

    result = []

    for path in root.rglob("*"):

        if not path.is_file():
            continue

        if any(
            part in IGNORED_DIRECTORIES
            for part in path.parts
        ):
            continue

        if extensions and path.suffix.lower() not in extensions:
            continue

        result.append(path)

    return sorted(result)


# ================================================================
# C++ parsing
# ================================================================

def remove_cpp_comments(source: str) -> str:

    output = []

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


def extract_macro_calls(
    source: str,
    macro: str,
) -> list[str]:

    results = []

    pattern = re.compile(
        rf"\b{re.escape(macro)}\s*\("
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
                    results.append(source[opening + 1:i])
                    break

            i += 1

    return results


def split_cpp_arguments(source: str) -> list[str]:

    results = []
    current = []

    depth = 0
    in_string = False
    escaped = False

    for char in source:

        if in_string:

            current.append(char)

            if escaped:
                escaped = False

            elif char == "\\":
                escaped = True

            elif char == '"':
                in_string = False

            continue

        if char == '"':
            in_string = True
            current.append(char)
            continue

        if char in "([{<":
            depth += 1

        elif char in ")]}>":
            depth = max(0, depth - 1)

        if char == "," and depth == 0:

            results.append(
                "".join(current).strip()
            )

            current = []

        else:
            current.append(char)

    if current:
        results.append(
            "".join(current).strip()
        )

    return results


# ================================================================
# Model discovery
# ================================================================

def discover_models(root: Path) -> list[ModelRecord]:

    files = discover_files(
        root,
        SOURCE_EXTENSIONS,
    )

    headers = [
        path
        for path in files
        if path.suffix.lower() == ".h"
    ]

    sources = [
        path
        for path in files
        if path.suffix.lower() in {".cc", ".cpp", ".cxx"}
    ]

    records = []

    for header in headers:

        header_text = remove_cpp_comments(
            read_text(header)
        )

        # Identify actual generated Drogon ORM model declarations.
        class_match = re.search(
            r"namespace\s+drogon_model\s*"
            r"\{\s*namespace\s+\w+\s*\{"
            r"[\s\S]*?class\s+(\w+)\s*"
            r"(?:final\s*)?\{",
            header_text,
        )

        if not class_match:
            continue

        model_name = class_match.group(1)

        # Match the corresponding source by filename.
        source = next(
            (
                item
                for item in sources
                if item.stem == header.stem
            ),
            None,
        )

        source_text = remove_cpp_comments(
            read_text(source)
        ) if source else ""

        combined = header_text + "\n" + source_text

        table_match = re.search(
            r'tableName\s*=\s*"([^"]+)"',
            combined,
        )

        pk_match = re.search(
            r'primaryKeyName\s*=\s*"([^"]+)"',
            combined,
        )

        columns = discover_metadata_columns(
            combined
        )

        records.append(
            ModelRecord(
                name=model_name,
                header=relative_path(header, root),
                source=(
                    relative_path(source, root)
                    if source
                    else "Not found"
                ),
                table=(
                    table_match.group(1)
                    if table_match
                    else "Not detected"
                ),
                primary_key=(
                    pk_match.group(1)
                    if pk_match
                    else "Not detected"
                ),
                columns=columns,
            )
        )

    return records


def discover_metadata_columns(
    source: str,
) -> list[str]:

    """
    Extract column names from generated Drogon ORM metadata.

    This extracts names only. It intentionally does not infer
    SQL types or interpret metadata flags without verification.
    """

    columns = []

    patterns = [
        r'metaData_\s*\[\s*\]\s*=\s*\{([\s\S]*?)\};',
        r'metaData_\s*\[\s*\]\s*=\s*\{([\s\S]*?)\}',
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            source,
        )

        if not match:
            continue

        metadata = match.group(1)

        # Typical Drogon metadata entries begin with a column name.
        for entry in re.finditer(
            r'\{\s*"([^"]+)"',
            metadata,
        ):

            name = entry.group(1)

            if name not in columns:
                columns.append(name)

        if columns:
            break

    return columns


# ================================================================
# Route discovery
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


def discover_routes(root: Path) -> list[RouteRecord]:

    routes = []

    controller_dirs = [
        root / "controllers",
        root / "controller",
    ]

    headers = []

    for directory in controller_dirs:

        if directory.exists():
            headers.extend(directory.rglob("*.h"))

    for header in sorted(set(headers)):

        source = remove_cpp_comments(
            read_text(header)
        )

        class_match = re.search(
            r"class\s+(\w+)\s*:\s*public\s+"
            r"drogon::HttpController\s*<",
            source,
        )

        controller = (
            class_match.group(1)
            if class_match
            else header.stem
        )

        for declaration in extract_macro_calls(
            source,
            "ADD_METHOD_TO",
        ):

            parts = split_cpp_arguments(
                declaration
            )

            if len(parts) < 3:
                continue

            handler_match = re.search(
                r"(?:(\w+)\s*::\s*)?(\w+)\s*$",
                parts[0],
            )

            path_match = re.fullmatch(
                r'"((?:\\.|[^"\\])*)"',
                parts[1],
            )

            if not handler_match or not path_match:
                continue

            route_controller = (
                handler_match.group(1)
                or controller
            )

            handler = handler_match.group(2)
            path = path_match.group(1)

            method_expression = ",".join(parts[2:])

            for method, normalized in HTTP_METHODS.items():

                if re.search(
                    rf"(?:drogon::)?{method}\b",
                    method_expression,
                ):

                    routes.append(
                        RouteRecord(
                            controller=route_controller,
                            handler=handler,
                            method=normalized,
                            path=path,
                            source=relative_path(header, root),
                        )
                    )

    return routes


# ================================================================
# Technology discovery
# ================================================================

def discover_technologies(
    root: Path,
) -> dict[str, list[str]]:

    files = discover_files(root)

    cpp = []
    frontend = []
    python = []
    databases = []
    build_systems = []

    all_text = ""

    for path in files:

        if path.suffix.lower() in {
            ".h", ".cc", ".cpp", ".cxx",
            ".json", ".txt", ".cmake",
            ".py", ".js", ".jsx", ".ts", ".tsx",
        }:
            all_text += "\n" + read_text(path)

    if "drogon" in all_text.lower():
        cpp.append("Drogon")

    if any(
        path.name == "CMakeLists.txt"
        for path in files
    ):
        build_systems.append("CMake")

    if any(
        path.name == "package.json"
        for path in files
    ):
        frontend.append("Node.js ecosystem (package.json detected)")

    if any(
        path.suffix.lower() in {".jsx", ".tsx"}
        for path in files
    ):
        frontend.append("React-compatible JSX/TSX source detected")

    if any(
        path.suffix.lower() == ".js"
        for path in files
    ):
        frontend.append("JavaScript")

    if any(
        path.suffix.lower() == ".css"
        for path in files
    ):
        frontend.append("CSS")

    if any(
        path.suffix.lower() == ".py"
        for path in files
    ):
        python.append("Python")

    lowered = all_text.lower()

    for keyword, database in DATABASE_KEYWORDS.items():

        if keyword in lowered:
            databases.append(database)

    return {
        "backend": sorted(set(cpp)),
        "frontend": sorted(set(frontend)),
        "python": sorted(set(python)),
        "database_candidates": sorted(set(databases)),
        "build_system": sorted(set(build_systems)),
    }


# ================================================================
# Database and relationship configuration
# ================================================================

def discover_database_config(
    root: Path,
) -> dict[str, Any]:

    config_files = [
        root / "config.json",
        root / "config" / "config.json",
        root / "config" / "database.json",
    ]

    found = []

    for path in config_files:

        if path.exists():

            found.append(
                relative_path(path, root)
            )

    return {
        "configuration_files": found,
        "live_database_connection_checked": False,
        "schema_source": (
            "Drogon ORM generated model metadata and "
            "available project configuration"
        ),
    }


def discover_relationship_config(
    root: Path,
) -> dict[str, Any]:

    model_json = root / "models" / "model.json"

    if not model_json.exists():
        return {
            "detected": False,
            "source": None,
            "details": [],
        }

    try:

        data = json.loads(
            strip_json_comments(
                read_text(model_json)
            )
        )

    except (json.JSONDecodeError, IntegrationError):

        return {
            "detected": False,
            "source": relative_path(model_json, root),
            "details": [],
            "warning": "Relationship configuration could not be parsed.",
        }

    return {
        "detected": True,
        "source": relative_path(model_json, root),
        "details": data.get("relationships", {}),
    }


def strip_json_comments(source: str) -> str:

    output = []

    in_string = False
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

        if in_string:

            output.append(char)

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

    if block_comment:
        raise IntegrationError(
            "Unterminated block comment in model.json."
        )

    return "".join(output)


# ================================================================
# Project structure
# ================================================================

def discover_structure(
    root: Path,
    max_depth: int = 3,
) -> list[str]:

    lines = []

    def walk(directory: Path, depth: int):

        if depth > max_depth:
            return

        try:
            entries = sorted(
                directory.iterdir(),
                key=lambda item: (
                    not item.is_dir(),
                    item.name.lower(),
                ),
            )

        except OSError:
            return

        for entry in entries:

            if entry.name in IGNORED_DIRECTORIES:
                continue

            prefix = "    " * depth

            suffix = "/" if entry.is_dir() else ""

            lines.append(
                f"{prefix}{entry.name}{suffix}"
            )

            if entry.is_dir():
                walk(entry, depth + 1)

    walk(root, 0)

    return lines


# ================================================================
# Documentation data
# ================================================================

def discover_documentation_data(
    root: Path,
) -> dict[str, Any]:

    models = discover_models(root)
    routes = discover_routes(root)

    technologies = discover_technologies(root)

    relationship_config = discover_relationship_config(root)

    database_config = discover_database_config(root)

    filters_dir = root / "filters"
    controllers_dir = root / "controllers"

    filters = (
        [
            path.stem
            for path in filters_dir.glob("*.h")
        ]
        if filters_dir.exists()
        else []
    )

    controllers = (
        [
            path.stem
            for path in controllers_dir.glob("*.h")
        ]
        if controllers_dir.exists()
        else []
    )

    views = (
        [
            path.name
            for path in (root / "views").glob("*")
            if path.is_file()
        ]
        if (root / "views").exists()
        else []
    )

    return {
        "project": {
            "name": root.name,
            "root": str(root),
            "generated_at": datetime.now(
                timezone.utc
            ).isoformat(),
        },

        "technologies": technologies,

        "models": [
            asdict(model)
            for model in models
        ],

        "routes": [
            asdict(route)
            for route in routes
        ],

        "route_count": len(routes),

        "route_method_counts": dict(
            Counter(route.method for route in routes)
        ),

        "filters": sorted(filters),

        "controllers": sorted(controllers),

        "views": sorted(views),

        "database": database_config,

        "relationships": relationship_config,

        "directory_structure": discover_structure(root),

        "warnings": [
            "Live database schema was not inspected.",
            "Only routes declared through discovered ADD_METHOD_TO macros are listed.",
            "Model column types and constraints are not inferred unless independently verified.",
        ],
    }


# ================================================================
# README generation
# ================================================================

def markdown_list(
    items: list[str],
    empty: str = "Not detected.",
) -> str:

    if not items:
        return f"- {empty}"

    return "\n".join(
        f"- `{item}`"
        for item in items
    )


def generate_model_documentation(
    models: list[dict[str, Any]],
) -> str:

    if not models:
        return (
            "No Drogon ORM model declarations were detected.\n"
        )

    sections = []

    for model in models:

        columns = model.get("columns") or []

        column_text = (
            ", ".join(f"`{column}`" for column in columns)
            if columns
            else "Not detected"
        )

        sections.append(
            f"""### {model['name']}

| Property | Value |
|---|---|
| ORM class | `{model['name']}` |
| Table | `{model['table']}` |
| Primary key | `{model['primary_key']}` |
| Header | `{model['header']}` |
| Source | `{model['source']}` |
| Detected columns | {column_text} |

"""
        )

    return "\n".join(sections)


def generate_route_documentation(
    routes: list[dict[str, Any]],
) -> str:

    if not routes:
        return "No static `ADD_METHOD_TO` routes were detected.\n"

    lines = [
        "| Method | Path | Controller | Handler | Source |",
        "|---|---|---|---|---|",
    ]

    for route in routes:

        lines.append(
            f"| `{route['method']}` "
            f"| `{route['path']}` "
            f"| `{route['controller']}` "
            f"| `{route['handler']}` "
            f"| `{route['source']}` |"
        )

    return "\n".join(lines)

# def generate_readme(report: dict) -> str:
#     project_name = report.get("project_name", "Drogon Project")
#     technologies = report.get("technologies", [])
#     models = report.get("models", [])
#     routes = report.get("routes", [])
#     structure = report.get("structure", [])
#     database = report.get("database", {})
#     relationships = report.get("relationships", [])

#     lines = [
#         f"# {project_name}",
#         "",
#         "## Project overview",
#         "",
#         "This project is built using the Drogon C++ web framework.",
#         "This document describes the detected technologies, project structure,",
#         "data models, database configuration, and HTTP routes.",
#         "",
#         "## Technologies",
#         "",
#     ]

#     if technologies:
#         lines.extend(f"- {technology}" for technology in technologies)
#     else:
#         lines.append("- Drogon (detected from project configuration)")

#     lines.extend([
#         "",
#         "## Project structure",
#         "",
#         "The following directories and files were detected:",
#         "",
#         "```text",
#     ])

#     lines.extend(structure)

#     lines.extend([
#         "```",
#         "",
#         "## Data models",
#         "",
#     ])

#     if models:
#         for model in models:
#             lines.extend([
#                 f"### {model.get('name', 'Unknown model')}",
#                 "",
#                 f"- **Table:** `{model.get('table', 'Unknown')}`",
#                 f"- **Primary key:** `{model.get('primary_key', 'Not identified')}`",
#                 "",
#                 "| Field | Type |",
#                 "|---|---|",
#             ])

#             fields = model.get("fields", [])

#             if fields:
#                 for field in fields:
#                     lines.append(
#                         f"| `{field.get('name', '')}` "
#                         f"| `{field.get('type', 'Unknown')}` |"
#                     )
#             else:
#                 lines.append("| No fields detected | — |")

#             lines.append("")
#     else:
#         lines.append("No Drogon ORM models were detected.")
#         lines.append("")

#     lines.extend([
#         "## Database configuration",
#         "",
#     ])

#     if database:
#         for key, value in database.items():
#             lines.append(f"- **{key}:** `{value}`")
#     else:
#         lines.append(
#             "No database configuration could be reliably identified."
#         )

#     lines.extend([
#         "",
#         "Database configuration values are based on detected project "
#         "configuration files. They do not necessarily represent the "
#         "currently active database connection.",
#         "",
#         "## Model relationships",
#         "",
#     ])

#     if relationships:
#         for relationship in relationships:
#             lines.append(f"- {relationship}")
#     else:
#         lines.append(
#             "No model relationships were identified from the available "
#             "relationship configuration."
#         )

#     lines.extend([
#         "",
#         "## HTTP API routes",
#         "",
#         "| Method | Route | Controller |",
#         "|---|---|---|",
#     ])

#     if routes:
#         for route in routes:
#             methods = route.get("methods", [])
#             method_text = ", ".join(methods) if methods else "Unknown"

#             lines.append(
#                 f"| {method_text} "
#                 f"| `{route.get('path', '')}` "
#                 f"| `{route.get('controller', '')}` |"
#             )
#     else:
#         lines.append("| — | No routes detected | — |")

#     lines.extend([
#         "",
#         "## Building the project",
#         "",
#         "This project uses Drogon. Ensure that Drogon and the dependencies "
#         "required by your application are installed.",
#         "",
#         "If the project uses CMake, configure and build it using:",
#         "",
#         "```bash",
#         "cmake -S . -B build",
#         "cmake --build build",
#         "```",
#         "",
#         "The exact executable target and runtime configuration depend on "
#         "the project's CMake configuration.",
#         "",
#         "## Running the application",
#         "",
#         "Run the executable produced by your build system. Ensure that the "
#         "application configuration file points to the intended database "
#         "and that the required database service is running.",
#         "",
#         "## Admin interface",
#         "",
#         "If the API-backed Admin generator has been installed and compiled, "
#         "the administration interface is available at:",
#         "",
#         "```text",
#         "/admin/",
#         "```",
#         "",
#         "The Admin interface communicates with the existing REST API. "
#         "It does not create a second database CRUD implementation.",
#         "",
#         "## About page",
#         "",
#         "If the generated About controller has been compiled and registered, "
#         "the project information page is available at:",
#         "",
#         "```text",
#         "/about",
#         "```",
#         "",
#         "## Documentation notes",
#         "",
#         "- Model and route information is extracted from source files.",
#         "- Database schema details may be incomplete if they are not "
#         "represented in the available ORM metadata.",
#         "- Relationships are documented only when their configuration "
#         "is available.",
#         "- This README is generated documentation and should be reviewed "
#         "after major project changes.",
#         "",
#         "---",
#         "",
#         "Generated by the Drogon project integration generator.",
#         "",
#     ])

#     return "\n".join(lines)


# def generate_about_controller() -> tuple[str, str]:
#     header = r'''#pragma once

# #include <drogon/HttpController.h>

# class AboutCtrl : public drogon::HttpController<AboutCtrl>
# {
# public:
#     METHOD_LIST_BEGIN
#     ADD_METHOD_TO(AboutCtrl::about, "/about", drogon::Get);
#     METHOD_LIST_END

#     void about(
#         const drogon::HttpRequestPtr &req,
#         std::function<void(const drogon::HttpResponsePtr &)> &&callback
#     );
# };
# '''

#     source = r'''#include "AboutCtrl.h"

# #include <drogon/HttpResponse.h>
# #include <drogon/drogon.h>

# void AboutCtrl::about(
#     const drogon::HttpRequestPtr &req,
#     std::function<void(const drogon::HttpResponsePtr &)> &&callback
# )
# {
#     auto response = drogon::HttpResponse::newHttpViewResponse("About");
#     callback(response);
# }
# '''

#     return header, source


# def generate_about_view(report: dict) -> str:
#     project_name = html.escape(
#         str(report.get("project_name", "Drogon Project"))
#     )

#     model_count = len(report.get("models", []))
#     route_count = len(report.get("routes", []))
#     technologies = report.get("technologies", [])

#     technology_items = "\n".join(
#         f"<span class='technology'>{html.escape(str(item))}</span>"
#         for item in technologies
#     )

#     if not technology_items:
#         technology_items = (
#             "<span class='technology'>Drogon C++ Framework</span>"
#         )

#     return f'''<!DOCTYPE html>
# <html lang="en">
# <head>
#     <meta charset="UTF-8">
#     <meta name="viewport" content="width=device-width, initial-scale=1.0">
#     <title>About {project_name}</title>
#     <link rel="stylesheet" href="/static/about/about.css">
# </head>
# <body>
#     <main class="page">
#         <nav class="topbar">
#             <a class="brand" href="/">PROJECT<span>.</span></a>
#             <div class="nav-links">
#                 <a href="/">Home</a>
#                 <a href="/admin/">Admin</a>
#             </div>
#         </nav>

#         <section class="hero">
#             <div class="eyebrow">PROJECT INFORMATION</div>
#             <h1>About <span>{project_name}</span></h1>
#             <p>
#                 An overview of the technologies, architecture and
#                 components that power this application.
#             </p>
#         </section>

#         <section class="stats">
#             <article class="stat-card">
#                 <span class="stat-value">{model_count}</span>
#                 <span class="stat-label">Detected models</span>
#             </article>

#             <article class="stat-card">
#                 <span class="stat-value">{route_count}</span>
#                 <span class="stat-label">Detected API routes</span>
#             </article>

#             <article class="stat-card">
#                 <span class="stat-value">{len(technologies)}</span>
#                 <span class="stat-label">Technologies</span>
#             </article>
#         </section>

#         <section class="content-card">
#             <div class="section-heading">
#                 <span class="section-index">01</span>
#                 <h2>Technology stack</h2>
#             </div>

#             <div class="technology-list">
#                 {technology_items}
#             </div>
#         </section>

#         <section class="content-card">
#             <div class="section-heading">
#                 <span class="section-index">02</span>
#                 <h2>Architecture</h2>
#             </div>

#             <p>
#                 This application uses the Drogon C++ web framework.
#                 Its controllers expose HTTP endpoints, while the
#                 application models and configured database provide
#                 the data layer.
#             </p>

#             <p>
#                 The administration interface, where installed,
#                 communicates with the application's existing API
#                 rather than introducing a separate persistence layer.
#             </p>
#         </section>

#         <footer>
#             <span>{project_name}</span>
#             <span>Powered by Drogon</span>
#         </footer>
#     </main>
# </body>
# </html>
# '''


# def generate_about_css() -> str:
#     return r'''* {
#     box-sizing: border-box;
# }

# :root {
#     color-scheme: dark;
#     --background: #07111f;
#     --surface: #0d1b2d;
#     --surface-light: #13243a;
#     --border: rgba(148, 163, 184, 0.15);
#     --text: #e8eef7;
#     --muted: #91a1b7;
#     --accent: #48a9ff;
#     --accent-secondary: #8b7cff;
# }

# body {
#     margin: 0;
#     min-height: 100vh;
#     background:
#         radial-gradient(
#             circle at 15% 10%,
#             rgba(37, 99, 235, 0.16),
#             transparent 35%
#         ),
#         radial-gradient(
#             circle at 85% 30%,
#             rgba(124, 58, 237, 0.12),
#             transparent 30%
#         ),
#         var(--background);
#     color: var(--text);
#     font-family: Inter, "Segoe UI", Arial, sans-serif;
#     line-height: 1.7;
# }

# a {
#     color: inherit;
#     text-decoration: none;
# }

# .page {
#     width: min(1080px, calc(100% - 40px));
#     margin: auto;
# }

# .topbar {
#     display: flex;
#     align-items: center;
#     justify-content: space-between;
#     padding: 26px 0;
#     border-bottom: 1px solid var(--border);
# }

# .brand {
#     font-size: 20px;
#     font-weight: 900;
#     letter-spacing: 1px;
# }

# .brand span {
#     color: var(--accent);
# }

# .nav-links {
#     display: flex;
#     gap: 26px;
#     color: var(--muted);
#     font-size: 14px;
# }

# .nav-links a:hover {
#     color: var(--accent);
# }

# .hero {
#     padding: 90px 0 55px;
#     max-width: 760px;
# }

# .eyebrow {
#     color: var(--accent);
#     font-size: 12px;
#     font-weight: 800;
#     letter-spacing: 3px;
# }

# .hero h1 {
#     margin: 15px 0;
#     font-size: clamp(38px, 7vw, 68px);
#     line-height: 1.12;
#     letter-spacing: -2px;
# }

# .hero h1 span {
#     color: var(--accent);
# }

# .hero p {
#     max-width: 620px;
#     color: var(--muted);
#     font-size: 17px;
# }

# .stats {
#     display: grid;
#     grid-template-columns: repeat(3, 1fr);
#     gap: 18px;
#     margin-bottom: 28px;
# }

# .stat-card,
# .content-card {
#     border: 1px solid var(--border);
#     border-radius: 18px;
#     background: linear-gradient(
#         145deg,
#         rgba(19, 36, 58, 0.94),
#         rgba(10, 24, 41, 0.94)
#     );
# }

# .stat-card {
#     display: flex;
#     flex-direction: column;
#     padding: 25px;
# }

# .stat-value {
#     font-size: 36px;
#     font-weight: 800;
#     color: var(--accent);
# }

# .stat-label {
#     color: var(--muted);
#     font-size: 13px;
# }

# .content-card {
#     margin: 18px 0;
#     padding: 30px;
# }

# .section-heading {
#     display: flex;
#     align-items: center;
#     gap: 14px;
#     margin-bottom: 20px;
# }

# .section-index {
#     color: var(--accent);
#     font-size: 12px;
#     font-weight: 900;
#     letter-spacing: 1px;
# }

# .section-heading h2 {
#     margin: 0;
#     font-size: 21px;
# }

# .content-card p {
#     color: var(--muted);
# }

# .technology-list {
#     display: flex;
#     flex-wrap: wrap;
#     gap: 10px;
# }

# .technology {
#     padding: 8px 14px;
#     border: 1px solid rgba(72, 169, 255, 0.22);
#     border-radius: 30px;
#     background: rgba(72, 169, 255, 0.08);
#     color: #a8d8ff;
#     font-size: 13px;
# }

# footer {
#     display: flex;
#     justify-content: space-between;
#     gap: 15px;
#     padding: 35px 0;
#     margin-top: 45px;
#     border-top: 1px solid var(--border);
#     color: var(--muted);
#     font-size: 12px;
# }

# @media (max-width: 650px) {
#     .stats {
#         grid-template-columns: 1fr;
#     }

#     .hero {
#         padding-top: 60px;
#     }

#     .content-card {
#         padding: 22px;
#     }

#     footer {
#         flex-direction: column;
#     }
# }
# '''


# def build_manifest(report: dict) -> dict:
#     return {
#         "generator": "Drogon Project Integration Generator",
#         "version": "1.0",
#         "project": report.get("project_name"),
#         "generated_at": datetime.now(timezone.utc).isoformat(),
#         "documentation": {
#             "readme": "README.md",
#             "about_route": "/about",
#             "about_controller": "controllers/AboutCtrl.cc",
#             "about_view": "views/About.csp",
#             "about_stylesheet": "static/about/about.css",
#         },
#         "detected": {
#             "models": len(report.get("models", [])),
#             "routes": len(report.get("routes", [])),
#             "technologies": report.get("technologies", []),
#         },
#         "generators": {
#             "admin": {
#                 "file": "admin.py",
#                 "status": (
#                     "available" if Path("admin.py").exists()
#                     else "not detected"
#                 ),
#             },
#             "filter": {
#                 "file": "filter_gen.py",
#                 "status": (
#                     "available" if Path("filter_gen.py").exists()
#                     else "not detected"
#                 ),
#             },
#             "authentication": {
#                 "file": "auth_gen.py",
#                 "status": (
#                     "available" if Path("auth_gen.py").exists()
#                     else "not detected"
#                 ),
#             },
#         },
#     }


# def write_json(path: Path, data: dict, force: bool = False) -> bool:
#     if path.exists() and not force:
#         return False

#     path.parent.mkdir(parents=True, exist_ok=True)
#     path.write_text(
#         json.dumps(data, indent=4, ensure_ascii=False),
#         encoding="utf-8",
#     )
#     return True


# def generate_project_documentation(
#     root: Path,
#     force: bool = False,
#     generate_about: bool = True,
# ) -> dict:
#     report = build_project_report(root)

#     results = {
#         "readme": False,
#         "about_header": False,
#         "about_source": False,
#         "about_view": False,
#         "about_css": False,
#         "manifest": False,
#         "report": False,
#     }

#     readme_path = root / "README.md"

#     if not readme_path.exists() or force:
#         readme_path.write_text(
#             generate_readme(report),
#             encoding="utf-8",
#         )
#         results["readme"] = True

#     if generate_about:
#         header, source = generate_about_controller()

#         header_path = root / "controllers" / "AboutCtrl.h"
#         source_path = root / "controllers" / "AboutCtrl.cc"
#         view_path = root / "views" / "About.csp"
#         css_path = root / "static" / "about" / "about.css"

#         # Avoid overwriting existing application routes/files.
#         existing_about_route = any(
#             route.get("path") == "/about"
#             and "GET" in route.get("methods", [])
#             for route in report.get("routes", [])
#         )

#         if not existing_about_route:
#             results["about_header"] = write_text_file(
#                 header_path,
#                 header,
#                 force=force,
#             )
#             results["about_source"] = write_text_file(
#                 source_path,
#                 source,
#                 force=force,
#             )
#             results["about_view"] = write_text_file(
#                 view_path,
#                 generate_about_view(report),
#                 force=force,
#             )
#             results["about_css"] = write_text_file(
#                 css_path,
#                 generate_about_css(),
#                 force=force,
#             )
#         else:
#             results["about_route_conflict"] = True

#     manifest_path = root / ".drogon-admin" / "project-manifest.json"
#     results["manifest"] = write_json(
#         manifest_path,
#         build_manifest(report),
#         force=force,
#     )

#     report_path = root / ".drogon-admin" / "documentation-report.json"
#     results["report"] = write_json(
#         report_path,
#         report,
#         force=force,
#     )

#     return {
#         "project": report.get("project_name"),
#         "results": results,
#         "report": report,
#     }


# def print_summary(result: dict) -> None:
#     print()
#     print("=" * 65)
#     print("DROGON PROJECT DOCUMENTATION")
#     print("=" * 65)

#     print(f"Project: {result.get('project')}")

#     for name, created in result.get("results", {}).items():
#         if name == "about_route_conflict":
#             if created:
#                 print("WARNING: Existing GET /about route detected.")
#             continue

#         status = "CREATED/UPDATED" if created else "PRESERVED"
#         print(f"{name:20} {status}")

#     report = result.get("report", {})

#     print()
#     print(f"Models detected: {len(report.get('models', []))}")
#     print(f"Routes detected: {len(report.get('routes', []))}")
#     print(f"Technologies: {len(report.get('technologies', []))}")
#     print("=" * 65)


# def main() -> int:
#     parser = argparse.ArgumentParser(
#         description=(
#             "Generate project documentation, project manifest, "
#             "and an About page for a Drogon application."
#         )
#     )

#     parser.add_argument(
#         "--root",
#         default=".",
#         help="Drogon project root directory.",
#     )

#     parser.add_argument(
#         "--force",
#         action="store_true",
#         help="Overwrite existing generated files.",
#     )

#     parser.add_argument(
#         "--dry-run",
#         action="store_true",
#         help="Discover project information without writing files.",
#     )

#     parser.add_argument(
#         "--no-about",
#         action="store_true",
#         help="Generate documentation without the About page.",
#     )

#     parser.add_argument(
#         "--check",
#         action="store_true",
#         help="Check project documentation and detected metadata.",
#     )

#     parser.add_argument(
#         "--summary",
#         action="store_true",
#         help="Print a concise project summary.",
#     )

#     args = parser.parse_args()

#     root = Path(args.root).resolve()

#     if not root.exists() or not root.is_dir():
#         print(f"ERROR: Invalid project directory: {root}")
#         return 1

#     try:
#         report = build_project_report(root)

#         if args.summary:
#             print_summary({
#                 "project": report.get("project_name"),
#                 "results": {},
#                 "report": report,
#             })
#             return 0

#         if args.check:
#             print("Documentation check")
#             print("-------------------")
#             print(f"Project: {report.get('project_name')}")
#             print(f"Models: {len(report.get('models', []))}")
#             print(f"Routes: {len(report.get('routes', []))}")
#             print(f"Technologies: {len(report.get('technologies', []))}")

#             missing = []

#             if not (root / "README.md").exists():
#                 missing.append("README.md")

#             if not args.no_about:
#                 if not (root / "controllers" / "AboutCtrl.cc").exists():
#                     missing.append("controllers/AboutCtrl.cc")

#                 if not (root / "views" / "About.csp").exists():
#                     missing.append("views/About.csp")

#                 if not (root / "static" / "about" / "about.css").exists():
#                     missing.append("static/about/about.css")

#             if missing:
#                 print("\nMissing files:")
#                 for item in missing:
#                     print(f"- {item}")
#                 return 1

#             print("\nRequired documentation files are present.")
#             return 0

#         if args.dry_run:
#             print("DRY RUN - no files will be written.")
#             print(f"Project: {report.get('project_name')}")
#             print(f"Models detected: {len(report.get('models', []))}")
#             print(f"Routes detected: {len(report.get('routes', []))}")
#             print(f"Technologies: {', '.join(report.get('technologies', []))}")
#             return 0

#         result = generate_project_documentation(
#             root=root,
#             force=args.force,
#             generate_about=not args.no_about,
#         )

#         print_summary(result)

#         print()
#         print("IMPORTANT:")
#         print("1. Review the generated README.md.")
#         print("2. Add controllers/AboutCtrl.cc to your CMake target if needed.")
#         print("3. Ensure the /static/ directory is served by Drogon.")
#         print("4. Ensure views/About.csp is included in the view build.")
#         print("5. Verify that /about does not conflict with another route.")

#         return 0

#     except Exception as exc:
#         print(f"ERROR: {exc}")
#         return 1


# if __name__ == "__main__":
#     raise SystemExit(main())


def generate_readme(report: dict) -> str:
    project_name = report.get("project_name", "Drogon Project")
    technologies = report.get("technologies", [])
    models = report.get("models", [])
    routes = report.get("routes", [])
    structure = report.get("structure", [])
    database = report.get("database", {})
    relationships = report.get("relationships", [])

    lines = [
        f"# {project_name}",
        "",
        "## Project overview",
        "",
        "This project is built using the Drogon C++ web framework.",
        "This document describes the detected technologies, project structure,",
        "data models, database configuration, and HTTP routes.",
        "",
        "## Technologies",
        "",
    ]

    if technologies:
        lines.extend(f"- {technology}" for technology in technologies)
    else:
        lines.append("- Drogon (detected from project configuration)")

    lines.extend([
        "",
        "## Project structure",
        "",
        "The following directories and files were detected:",
        "",
        "```text",
    ])

    lines.extend(structure)

    lines.extend([
        "```",
        "",
        "## Data models",
        "",
    ])

    if models:
        for model in models:
            lines.extend([
                f"### {model.get('name', 'Unknown model')}",
                "",
                f"- **Table:** `{model.get('table', 'Unknown')}`",
                f"- **Primary key:** `{model.get('primary_key', 'Not identified')}`",
                "",
                "| Field | Type |",
                "|---|---|",
            ])

            fields = model.get("fields", [])

            if fields:
                for field in fields:
                    lines.append(
                        f"| `{field.get('name', '')}` "
                        f"| `{field.get('type', 'Unknown')}` |"
                    )
            else:
                lines.append("| No fields detected | — |")

            lines.append("")
    else:
        lines.append("No Drogon ORM models were detected.")
        lines.append("")

    lines.extend([
        "## Database configuration",
        "",
    ])

    if database:
        for key, value in database.items():
            lines.append(f"- **{key}:** `{value}`")
    else:
        lines.append(
            "No database configuration could be reliably identified."
        )

    lines.extend([
        "",
        "Database configuration values are based on detected project "
        "configuration files. They do not necessarily represent the "
        "currently active database connection.",
        "",
        "## Model relationships",
        "",
    ])

    if relationships:
        for relationship in relationships:
            lines.append(f"- {relationship}")
    else:
        lines.append(
            "No model relationships were identified from the available "
            "relationship configuration."
        )

    lines.extend([
        "",
        "## HTTP API routes",
        "",
        "| Method | Route | Controller |",
        "|---|---|---|",
    ])

    if routes:
        for route in routes:
            methods = route.get("methods", [])
            method_text = ", ".join(methods) if methods else "Unknown"

            lines.append(
                f"| {method_text} "
                f"| `{route.get('path', '')}` "
                f"| `{route.get('controller', '')}` |"
            )
    else:
        lines.append("| — | No routes detected | — |")

    lines.extend([
        "",
        "## Building the project",
        "",
        "This project uses Drogon. Ensure that Drogon and the dependencies "
        "required by your application are installed.",
        "",
        "If the project uses CMake, configure and build it using:",
        "",
        "```bash",
        "cmake -S . -B build",
        "cmake --build build",
        "```",
        "",
        "The exact executable target and runtime configuration depend on "
        "the project's CMake configuration.",
        "",
        "## Running the application",
        "",
        "Run the executable produced by your build system. Ensure that the "
        "application configuration file points to the intended database "
        "and that the required database service is running.",
        "",
        "## Admin interface",
        "",
        "If the API-backed Admin generator has been installed and compiled, "
        "the administration interface is available at:",
        "",
        "```text",
        "/admin/",
        "```",
        "",
        "The Admin interface communicates with the existing REST API. "
        "It does not create a second database CRUD implementation.",
        "",
        "## About page",
        "",
        "If the generated About controller has been compiled and registered, "
        "the project information page is available at:",
        "",
        "```text",
        "/about",
        "```",
        "",
        "## Documentation notes",
        "",
        "- Model and route information is extracted from source files.",
        "- Database schema details may be incomplete if they are not "
        "represented in the available ORM metadata.",
        "- Relationships are documented only when their configuration "
        "is available.",
        "- This README is generated documentation and should be reviewed "
        "after major project changes.",
        "",
        "---",
        "",
        "Generated by the Drogon project integration generator.",
        "",
    ])

    return "\n".join(lines)


def generate_about_controller() -> tuple[str, str]:
    header = r'''#pragma once

#include <drogon/HttpController.h>

class AboutCtrl : public drogon::HttpController<AboutCtrl>
{
public:
    METHOD_LIST_BEGIN
    ADD_METHOD_TO(AboutCtrl::about, "/about", drogon::Get);
    METHOD_LIST_END

    void about(
        const drogon::HttpRequestPtr &req,
        std::function<void(const drogon::HttpResponsePtr &)> &&callback
    );
};
'''

    source = r'''#include "AboutCtrl.h"

#include <drogon/HttpResponse.h>
#include <drogon/drogon.h>

void AboutCtrl::about(
    const drogon::HttpRequestPtr &req,
    std::function<void(const drogon::HttpResponsePtr &)> &&callback
)
{
    auto response = drogon::HttpResponse::newHttpViewResponse("About");
    callback(response);
}
'''

    return header, source


def generate_about_view(report: dict) -> str:
    project_name = html.escape(
        str(report.get("project_name", "Drogon Project"))
    )

    model_count = len(report.get("models", []))
    route_count = len(report.get("routes", []))
    technologies = report.get("technologies", [])

    technology_items = "\n".join(
        f"<span class='technology'>{html.escape(str(item))}</span>"
        for item in technologies
    )

    if not technology_items:
        technology_items = (
            "<span class='technology'>Drogon C++ Framework</span>"
        )

    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>About {project_name}</title>
    <link rel="stylesheet" href="/static/about/about.css">
</head>
<body>
    <main class="page">
        <nav class="topbar">
            <a class="brand" href="/">PROJECT<span>.</span></a>
            <div class="nav-links">
                <a href="/">Home</a>
                <a href="/admin/">Admin</a>
            </div>
        </nav>

        <section class="hero">
            <div class="eyebrow">PROJECT INFORMATION</div>
            <h1>About <span>{project_name}</span></h1>
            <p>
                An overview of the technologies, architecture and
                components that power this application.
            </p>
        </section>

        <section class="stats">
            <article class="stat-card">
                <span class="stat-value">{model_count}</span>
                <span class="stat-label">Detected models</span>
            </article>

            <article class="stat-card">
                <span class="stat-value">{route_count}</span>
                <span class="stat-label">Detected API routes</span>
            </article>

            <article class="stat-card">
                <span class="stat-value">{len(technologies)}</span>
                <span class="stat-label">Technologies</span>
            </article>
        </section>

        <section class="content-card">
            <div class="section-heading">
                <span class="section-index">01</span>
                <h2>Technology stack</h2>
            </div>

            <div class="technology-list">
                {technology_items}
            </div>
        </section>

        <section class="content-card">
            <div class="section-heading">
                <span class="section-index">02</span>
                <h2>Architecture</h2>
            </div>

            <p>
                This application uses the Drogon C++ web framework.
                Its controllers expose HTTP endpoints, while the
                application models and configured database provide
                the data layer.
            </p>

            <p>
                The administration interface, where installed,
                communicates with the application's existing API
                rather than introducing a separate persistence layer.
            </p>
        </section>

        <footer>
            <span>{project_name}</span>
            <span>Powered by Drogon</span>
        </footer>
    </main>
</body>
</html>
'''


def generate_about_css() -> str:
    return r'''* {
    box-sizing: border-box;
}

:root {
    color-scheme: dark;
    --background: #07111f;
    --surface: #0d1b2d;
    --surface-light: #13243a;
    --border: rgba(148, 163, 184, 0.15);
    --text: #e8eef7;
    --muted: #91a1b7;
    --accent: #48a9ff;
    --accent-secondary: #8b7cff;
}

body {
    margin: 0;
    min-height: 100vh;
    background:
        radial-gradient(
            circle at 15% 10%,
            rgba(37, 99, 235, 0.16),
            transparent 35%
        ),
        radial-gradient(
            circle at 85% 30%,
            rgba(124, 58, 237, 0.12),
            transparent 30%
        ),
        var(--background);
    color: var(--text);
    font-family: Inter, "Segoe UI", Arial, sans-serif;
    line-height: 1.7;
}

a {
    color: inherit;
    text-decoration: none;
}

.page {
    width: min(1080px, calc(100% - 40px));
    margin: auto;
}

.topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 26px 0;
    border-bottom: 1px solid var(--border);
}

.brand {
    font-size: 20px;
    font-weight: 900;
    letter-spacing: 1px;
}

.brand span {
    color: var(--accent);
}

.nav-links {
    display: flex;
    gap: 26px;
    color: var(--muted);
    font-size: 14px;
}

.nav-links a:hover {
    color: var(--accent);
}

.hero {
    padding: 90px 0 55px;
    max-width: 760px;
}

.eyebrow {
    color: var(--accent);
    font-size: 12px;
    font-weight: 800;
    letter-spacing: 3px;
}

.hero h1 {
    margin: 15px 0;
    font-size: clamp(38px, 7vw, 68px);
    line-height: 1.12;
    letter-spacing: -2px;
}

.hero h1 span {
    color: var(--accent);
}

.hero p {
    max-width: 620px;
    color: var(--muted);
    font-size: 17px;
}

.stats {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 18px;
    margin-bottom: 28px;
}

.stat-card,
.content-card {
    border: 1px solid var(--border);
    border-radius: 18px;
    background: linear-gradient(
        145deg,
        rgba(19, 36, 58, 0.94),
        rgba(10, 24, 41, 0.94)
    );
}

.stat-card {
    display: flex;
    flex-direction: column;
    padding: 25px;
}

.stat-value {
    font-size: 36px;
    font-weight: 800;
    color: var(--accent);
}

.stat-label {
    color: var(--muted);
    font-size: 13px;
}

.content-card {
    margin: 18px 0;
    padding: 30px;
}

.section-heading {
    display: flex;
    align-items: center;
    gap: 14px;
    margin-bottom: 20px;
}

.section-index {
    color: var(--accent);
    font-size: 12px;
    font-weight: 900;
    letter-spacing: 1px;
}

.section-heading h2 {
    margin: 0;
    font-size: 21px;
}

.content-card p {
    color: var(--muted);
}

.technology-list {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
}

.technology {
    padding: 8px 14px;
    border: 1px solid rgba(72, 169, 255, 0.22);
    border-radius: 30px;
    background: rgba(72, 169, 255, 0.08);
    color: #a8d8ff;
    font-size: 13px;
}

footer {
    display: flex;
    justify-content: space-between;
    gap: 15px;
    padding: 35px 0;
    margin-top: 45px;
    border-top: 1px solid var(--border);
    color: var(--muted);
    font-size: 12px;
}

@media (max-width: 650px) {
    .stats {
        grid-template-columns: 1fr;
    }

    .hero {
        padding-top: 60px;
    }

    .content-card {
        padding: 22px;
    }

    footer {
        flex-direction: column;
    }
}
'''


def build_manifest(report: dict) -> dict:
    return {
        "generator": "Drogon Project Integration Generator",
        "version": "1.0",
        "project": report.get("project_name"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "documentation": {
            "readme": "README.md",
            "about_route": "/about",
            "about_controller": "controllers/AboutCtrl.cc",
            "about_view": "views/About.csp",
            "about_stylesheet": "static/about/about.css",
        },
        "detected": {
            "models": len(report.get("models", [])),
            "routes": len(report.get("routes", [])),
            "technologies": report.get("technologies", []),
        },
        "generators": {
            "admin": {
                "file": "admin.py",
                "status": (
                    "available" if Path("admin.py").exists()
                    else "not detected"
                ),
            },
            "filter": {
                "file": "filter_gen.py",
                "status": (
                    "available" if Path("filter_gen.py").exists()
                    else "not detected"
                ),
            },
            "authentication": {
                "file": "auth_gen.py",
                "status": (
                    "available" if Path("auth_gen.py").exists()
                    else "not detected"
                ),
            },
        },
    }


def write_json(path: Path, data: dict, force: bool = False) -> bool:
    if path.exists() and not force:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=4, ensure_ascii=False),
        encoding="utf-8",
    )
    return True


def generate_project_documentation(
    root: Path,
    force: bool = False,
    generate_about: bool = True,
) -> dict:
    report = build_project_report(root)

    results = {
        "readme": False,
        "about_header": False,
        "about_source": False,
        "about_view": False,
        "about_css": False,
        "manifest": False,
        "report": False,
    }

    readme_path = root / "README.md"

    if not readme_path.exists() or force:
        readme_path.write_text(
            generate_readme(report),
            encoding="utf-8",
        )
        results["readme"] = True

    if generate_about:
        header, source = generate_about_controller()

        header_path = root / "controllers" / "AboutCtrl.h"
        source_path = root / "controllers" / "AboutCtrl.cc"
        view_path = root / "views" / "About.csp"
        css_path = root / "static" / "about" / "about.css"

        # Avoid overwriting existing application routes/files.
        existing_about_route = any(
            route.get("path") == "/about"
            and "GET" in route.get("methods", [])
            for route in report.get("routes", [])
        )

        if not existing_about_route:
            results["about_header"] = write_text_file(
                header_path,
                header,
                force=force,
            )
            results["about_source"] = write_text_file(
                source_path,
                source,
                force=force,
            )
            results["about_view"] = write_text_file(
                view_path,
                generate_about_view(report),
                force=force,
            )
            results["about_css"] = write_text_file(
                css_path,
                generate_about_css(),
                force=force,
            )
        else:
            results["about_route_conflict"] = True

    manifest_path = root / ".drogon-admin" / "project-manifest.json"
    results["manifest"] = write_json(
        manifest_path,
        build_manifest(report),
        force=force,
    )

    report_path = root / ".drogon-admin" / "documentation-report.json"
    results["report"] = write_json(
        report_path,
        report,
        force=force,
    )

    return {
        "project": report.get("project_name"),
        "results": results,
        "report": report,
    }


def print_summary(result: dict) -> None:
    print()
    print("=" * 65)
    print("DROGON PROJECT DOCUMENTATION")
    print("=" * 65)

    print(f"Project: {result.get('project')}")

    for name, created in result.get("results", {}).items():
        if name == "about_route_conflict":
            if created:
                print("WARNING: Existing GET /about route detected.")
            continue

        status = "CREATED/UPDATED" if created else "PRESERVED"
        print(f"{name:20} {status}")

    report = result.get("report", {})

    print()
    print(f"Models detected: {len(report.get('models', []))}")
    print(f"Routes detected: {len(report.get('routes', []))}")
    print(f"Technologies: {len(report.get('technologies', []))}")
    print("=" * 65)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Generate project documentation, project manifest, "
            "and an About page for a Drogon application."
        )
    )

    parser.add_argument(
        "--root",
        default=".",
        help="Drogon project root directory.",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing generated files.",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover project information without writing files.",
    )

    parser.add_argument(
        "--no-about",
        action="store_true",
        help="Generate documentation without the About page.",
    )

    parser.add_argument(
        "--check",
        action="store_true",
        help="Check project documentation and detected metadata.",
    )

    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print a concise project summary.",
    )

    args = parser.parse_args()

    root = Path(args.root).resolve()

    if not root.exists() or not root.is_dir():
        print(f"ERROR: Invalid project directory: {root}")
        return 1

    try:
        report = build_project_report(root)

        if args.summary:
            print_summary({
                "project": report.get("project_name"),
                "results": {},
                "report": report,
            })
            return 0

        if args.check:
            print("Documentation check")
            print("-------------------")
            print(f"Project: {report.get('project_name')}")
            print(f"Models: {len(report.get('models', []))}")
            print(f"Routes: {len(report.get('routes', []))}")
            print(f"Technologies: {len(report.get('technologies', []))}")

            missing = []

            if not (root / "README.md").exists():
                missing.append("README.md")

            if not args.no_about:
                if not (root / "controllers" / "AboutCtrl.cc").exists():
                    missing.append("controllers/AboutCtrl.cc")

                if not (root / "views" / "About.csp").exists():
                    missing.append("views/About.csp")

                if not (root / "static" / "about" / "about.css").exists():
                    missing.append("static/about/about.css")

            if missing:
                print("\nMissing files:")
                for item in missing:
                    print(f"- {item}")
                return 1

            print("\nRequired documentation files are present.")
            return 0

        if args.dry_run:
            print("DRY RUN - no files will be written.")
            print(f"Project: {report.get('project_name')}")
            print(f"Models detected: {len(report.get('models', []))}")
            print(f"Routes detected: {len(report.get('routes', []))}")
            print(f"Technologies: {', '.join(report.get('technologies', []))}")
            return 0

        result = generate_project_documentation(
            root=root,
            force=args.force,
            generate_about=not args.no_about,
        )

        print_summary(result)

        print()
        print("IMPORTANT:")
        print("1. Review the generated README.md.")
        print("2. Add controllers/AboutCtrl.cc to your CMake target if needed.")
        print("3. Ensure the /static/ directory is served by Drogon.")
        print("4. Ensure views/About.csp is included in the view build.")
        print("5. Verify that /about does not conflict with another route.")

        return 0

    except Exception as exc:
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
