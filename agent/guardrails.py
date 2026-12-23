"""Filesystem scope for synthetic data, not a general-purpose filesystem API."""
from __future__ import annotations
from pathlib import Path, PureWindowsPath

from agent.errors import ToolError
"""Filesystem scope for synthetic data, not a general-purpose filesystem API."""


def resolve_data_path(data_dir: str | Path, name: str | Path) -> Path:
    """Resolve symlinks/junctions BEFORE checking containment in the data root.

    The root is chosen by trusted startup code. Tool JSON never supplies it.
    Path.relative_to performs a path-component check, unlike string startswith
    which would accidentally accept a sibling named 'data-other'.
    """
    try:
        root, relative = Path(data_dir).resolve(), Path(name)
        windows_form = PureWindowsPath(name)
    except (TypeError, OSError, RuntimeError) as exc:
        raise ToolError("Invalid data path", code="path_outside_data") from exc
    # The container runs Linux, but callers can still supply Windows-shaped
    # paths. Reject drive-qualified/traversal names consistently on both OSes.
    if (relative.is_absolute() or relative.drive or ".." in relative.parts
            or windows_form.drive or windows_form.root or ".." in windows_form.parts):
        raise ToolError("Only relative paths inside data/ are permitted", code="path_outside_data")
    try:
        resolved = (root / relative).resolve()
    except (OSError, RuntimeError) as exc:
        raise ToolError("Cannot safely resolve data path", code="path_outside_data") from exc
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ToolError("Resolved path escapes data/", code="path_outside_data") from exc
    if resolved == root:
        raise ToolError("A data file path is required", code="path_outside_data")
    return resolved
