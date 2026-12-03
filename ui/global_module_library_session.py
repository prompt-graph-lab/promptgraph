"""Bind Global Module Library UI drafts to the snapshot they were reviewed on."""

from dataclasses import dataclass, field
from uuid import uuid4

import streamlit as st

from core.global_module_library import (
    GlobalLibraryView,
    GlobalLibraryWriteError,
    inspect_global_module_library,
    write_global_module_library,
)
from core.io import get_global_module_library_path, load_global_module_library


_CACHE_KEY = "global_module_library_session_cache"
_MESSAGES = {
    "unsupported_platform": "Saving Global Modules requires a supported Windows runtime.",
    "unsupported_location": "Choose an ordinary folder on a local fixed NTFS volume.",
    "unsupported_library_file": "The Global Module Library must be a regular file without links.",
    "invalid_library_json": "The Global Module Library contains invalid UTF-8 or JSON.",
    "duplicate_json_key": "The Global Module Library contains a duplicate JSON key.",
    "library_read_failed": "The Global Module Library could not be read.",
    "legacy_reference_assets": (
        "This library contains old Project-local visual references. Review and resolve "
        "them in the source file before saving Global Modules."
    ),
    "lock_timeout": "Another application is saving this library. Review the reloaded library before trying again.",
    "library_changed": "The Global Module Library changed. Review the reloaded library before trying again.",
    "directory_changed": "The Global Module Library folder changed. Review the reloaded library before trying again.",
    "first_create_collision": "Another application created the library. Review it before trying again.",
    "library_too_large": "The Global Module Library exceeds the 16 MiB write limit.",
    "reserved_module_name": "The name 'module_library' is reserved for the legacy library wrapper.",
    "ambiguous_library_wrapper": "The library's legacy wrapper is ambiguous. Review its JSON before saving.",
    "graph_extension_conflict": "This body edit would remove node or edge metadata. Review the module graph before editing its body.",
}


def global_module_write_problem(code):
    return _MESSAGES.get(code, "The Global Module Library could not be validated or saved safely.")


@dataclass(frozen=True)
class SessionGlobalLibrary:
    path: str
    view: GlobalLibraryView
    widget_key: str = field(default_factory=lambda: uuid4().hex)


def reload_session_global_module_library():
    settings = st.session_state.get("settings", {})
    path = get_global_module_library_path(settings)
    view = inspect_global_module_library(path)
    if view.problem in {"unsupported_platform", "unsupported_location"}:
        # Preserve read-only browsing on locations that cannot supply the
        # native writer contract. No compatibility view carries a review.
        view = GlobalLibraryView(load_global_module_library(settings), {}, None, view.problem)
    cached = SessionGlobalLibrary(path, view)
    st.session_state[_CACHE_KEY] = cached
    st.session_state.pop("global_module_candidate_scan", None)
    return cached


def get_session_global_module_library():
    path = get_global_module_library_path(st.session_state.get("settings", {}))
    cached = st.session_state.get(_CACHE_KEY)
    if isinstance(cached, SessionGlobalLibrary) and cached.path == path:
        return cached
    return reload_session_global_module_library()


def save_and_cache_global_module_library(displayed, name, entry=None, *, overwrite=False, rename_from=None):
    """Dispatch one change and rotate review widgets after commit or refusal."""
    path = get_global_module_library_path(st.session_state.get("settings", {}))
    try:
        if st.session_state.get(_CACHE_KEY) is not displayed or displayed.path != path:
            raise GlobalLibraryWriteError("library_changed")
        result = write_global_module_library(
            path, displayed.view.review, name, entry, overwrite=overwrite, rename_from=rename_from
        )
    except GlobalLibraryWriteError as exc:
        reload_session_global_module_library()
        if exc.outcome == "outcome_unknown":
            st.error(
                "The save outcome could not be verified. Review the reloaded library and "
                "keep the backup if present before making another change."
            )
        else:
            st.warning(global_module_write_problem(exc.code))
        return False
    st.session_state[_CACHE_KEY] = SessionGlobalLibrary(path, result.view)
    st.session_state.pop("global_module_candidate_scan", None)
    return True
