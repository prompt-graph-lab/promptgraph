"""Cooperative, reviewed writes to a prompt-only Global Module Library."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import math
import os
import threading
from uuid import uuid4

from core import _global_module_library_windows as native
from core.module_container_policy import (
    REFERENCE_ASSETS_FIELD,
    module_library_for_prompt_only_container,
)
from core.operations import normalize_module_library


LIBRARY_FILENAME = "global_modules.json"
MAX_LIBRARY_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_INTEGER_DIGITS = 1024
_WRAPPER = "module_library"
_ENTRY_FIELDS = {
    "body": str, "type": str, "category": str, "graph": dict,
    "core_tokens": list, "min_match_tokens": int, "attribute_groups": dict,
}
_active = threading.local()


class GlobalLibraryWriteError(Exception):
    def __init__(self, code, *, unknown=False, backup_name=None):
        super().__init__(code)
        self.code = code
        self.outcome = "outcome_unknown" if unknown else "refused"
        self.backup_name = backup_name


@dataclass(frozen=True)
class _Review:
    path: str
    anchor: str
    anchor_id: str
    missing: tuple[str, ...]
    revision: tuple[str, str] | None
    names: frozenset[str]


@dataclass(frozen=True)
class GlobalLibraryView:
    library: dict
    raw_entries: dict
    review: _Review | None
    problem: str = ""


@dataclass(frozen=True)
class GlobalLibraryCommit:
    view: GlobalLibraryView
    backup_name: str | None
    outcome: str = "committed_verified"


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise GlobalLibraryWriteError("duplicate_json_key")
        obj[key] = value
    return obj


def _integer(text):
    if len(text.lstrip("-")) > MAX_INTEGER_DIGITS:
        raise GlobalLibraryWriteError("json_number_out_of_bounds")
    return int(text)


def _real(text):
    value = float(text)
    if not math.isfinite(value):
        raise GlobalLibraryWriteError("nonfinite_json_number")
    try:
        if Decimal(text) != Decimal(str(value)):
            raise GlobalLibraryWriteError("json_number_not_round_trippable")
    except InvalidOperation:
        raise GlobalLibraryWriteError("json_number_out_of_bounds") from None
    return value


def _check_json(value, depth=0):
    if depth > MAX_JSON_DEPTH:
        raise GlobalLibraryWriteError("json_too_deep")
    kind = type(value)
    if kind is str:
        value.encode("utf-8")  # Refuse strings and keys with lone surrogates.
    elif kind is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise GlobalLibraryWriteError("invalid_library_json")
            key.encode("utf-8")
            _check_json(child, depth + 1)
    elif kind is list:
        for child in value:
            _check_json(child, depth + 1)
    elif kind is float:
        if not math.isfinite(value):
            raise GlobalLibraryWriteError("nonfinite_json_number")
    elif kind is int:
        if value.bit_length() > 3402 or len(str(abs(value))) > MAX_INTEGER_DIGITS:
            raise GlobalLibraryWriteError("json_number_out_of_bounds")
    elif kind is not bool and value is not None:
        raise GlobalLibraryWriteError("invalid_library_json")


def _entry_shape(entry):
    return type(entry) is dict and (
        type(entry.get("body")) is str or type(entry.get("graph")) is dict
    )


def _could_be_definition(entries):
    for field, kind in _ENTRY_FIELDS.items():
        value = entries.get(field)
        if type(value) is kind and (kind is not dict or not _entry_shape(value)):
            return True
    return False


def _check_entries(entries):
    for name, entry in entries.items():
        if name == _WRAPPER:
            raise GlobalLibraryWriteError("reserved_module_name")
        if not name.strip():
            raise GlobalLibraryWriteError("invalid_library_shape")
        if type(entry) is str:
            continue  # Old prompt-only shorthand.
        if not _entry_shape(entry) or any(
            field in entry and type(entry[field]) is not kind
            for field, kind in _ENTRY_FIELDS.items()
        ):
            raise GlobalLibraryWriteError("invalid_library_shape")
        if any(type(token) is not str for token in entry.get("core_tokens", [])):
            raise GlobalLibraryWriteError("invalid_library_shape")
        for group in entry.get("attribute_groups", {}).values():
            if type(group) is not dict or any(
                type(group.get(field, [])) is not list
                or any(type(token) is not str for token in group.get(field, []))
                for field in ("tokens", "core_tokens")
            ):
                raise GlobalLibraryWriteError("invalid_library_shape")
        graph = entry.get("graph", {})
        if any(type(graph.get(field, [])) is not list for field in ("nodes", "edges")):
            raise GlobalLibraryWriteError("invalid_library_shape")
        if "metadata" in graph and type(graph["metadata"]) is not dict:
            raise GlobalLibraryWriteError("invalid_library_shape")
        for node in graph.get("nodes", []):
            if type(node) is not dict or any(
                type(node[field]) is not str
                for field in ("id", "kind", "text", "module_name", "ref") if field in node
            ):
                raise GlobalLibraryWriteError("invalid_library_shape")
        for edge in graph.get("edges", []):
            if type(edge) is not dict or any(
                type(edge[field]) is not str for field in ("source", "target", "kind") if field in edge
            ):
                raise GlobalLibraryWriteError("invalid_library_shape")


def _normalize(entries):
    try:
        library = normalize_module_library(
            module_library_for_prompt_only_container(entries), strict_graphs=True
        )
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise GlobalLibraryWriteError("library_normalization_failed") from None
    # Do not accept a library whose supported input records were dropped or
    # collapsed by the tolerant normalizer. Default filling remains read-only.
    for name, raw in entries.items():
        if type(raw) is str:
            continue
        entry = library[name]
        if len(raw.get("attribute_groups", {})) != len(entry["attribute_groups"]):
            raise GlobalLibraryWriteError("library_normalization_failed")
        for field in ("nodes", "edges"):
            if len(raw.get("graph", {}).get(field, [])) > len(entry["graph"][field]):
                raise GlobalLibraryWriteError("library_normalization_failed")
    return library


def _decode(raw):
    if raw is None:  # Distinct from a present, empty or unreadable file.
        return {}, {}, False, ""
    if len(raw) > MAX_LIBRARY_BYTES:
        raise GlobalLibraryWriteError("library_too_large")
    try:
        document = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object,
            parse_float=_real, parse_constant=_real, parse_int=_integer,
        )
        _check_json(document)
    except (ValueError, RecursionError):
        raise GlobalLibraryWriteError("invalid_library_json") from None
    if type(document) is not dict:
        raise GlobalLibraryWriteError("invalid_library_shape")
    wrapped = _WRAPPER in document
    if wrapped:
        entries = document[_WRAPPER]
        if type(entries) is not dict:
            raise GlobalLibraryWriteError("reserved_module_name")
        if len(document) != 1 or _could_be_definition(entries):
            raise GlobalLibraryWriteError("ambiguous_library_wrapper")
    else:
        entries = document
    _check_entries(entries)
    library = _normalize(entries)
    problem = "legacy_reference_assets" if any(
        isinstance(entry, dict) and REFERENCE_ASSETS_FIELD in entry
        for entry in entries.values()
    ) else ""
    return entries, library, wrapped, problem


def _encode(entries, wrapped):
    document = {_WRAPPER: entries} if wrapped else entries
    try:
        _check_json(document)
        data = json.dumps(
            document, ensure_ascii=False, allow_nan=False, indent=2
        ).encode("utf-8")
    except (ValueError, RecursionError):
        raise GlobalLibraryWriteError("invalid_library_json") from None
    return data


def _read(path):
    identity, raw = native.read_file(path, MAX_LIBRARY_BYTES)
    if raw is None:
        return None, None
    if len(raw) > MAX_LIBRARY_BYTES:
        raise GlobalLibraryWriteError("library_too_large")
    return (identity, sha256(raw).hexdigest()), raw


def _view(path, anchor, anchor_id, missing, revision, raw):
    entries, library, _, problem = _decode(raw)
    if problem:
        return GlobalLibraryView(library, {}, None, problem)
    review = _Review(path, anchor, anchor_id, missing, revision, frozenset(entries))
    return GlobalLibraryView(library, entries, review)


def inspect_global_module_library(path):
    """Read a reviewable snapshot without taking a writer lock or creating files."""
    path = os.path.abspath(path)
    if os.path.basename(path) != LIBRARY_FILENAME:
        return GlobalLibraryView({}, {}, None, "unsupported_location")
    try:
        with native.locate_directory(os.path.dirname(path)) as (anchor, folder, missing):
            revision, raw = (None, None) if missing else _read(
                os.path.join(folder.path, LIBRARY_FILENAME)
            )
            return _view(path, anchor, folder.identity, missing, revision, raw)
    except (GlobalLibraryWriteError, native.StorageError) as exc:
        return GlobalLibraryView({}, {}, None, str(exc))
    except native.IO_ERRORS:
        return GlobalLibraryView({}, {}, None, "library_read_failed")


def global_module_import_entry(previous, incoming):
    """Retain unrelated extension fields when explicitly replacing a definition."""
    extensions = {
        key: value for key, value in previous.items() if key not in _ENTRY_FIELDS
    } if isinstance(previous, dict) else {}
    return {**extensions, **incoming}


def preserve_global_module_graph_fields(previous, edited, *, body_changed, renamed, type_changed):
    """Merge the flat editor's changes into the reviewed graph and its metadata."""
    if not body_changed and isinstance(previous, dict) and "body" in previous:
        edited = {**edited, "body": previous["body"]}
    old_graph = previous.get("graph") if isinstance(previous, dict) else None
    if old_graph is None:
        return edited
    generated = edited["graph"]
    graph = {**generated, **old_graph}
    if body_changed:
        for field, known in (
            ("nodes", {"id", "kind", "text", "role", "ref", "module_name"}),
            ("edges", {"source", "target", "kind"}),
        ):
            if any(node.keys() - known for node in old_graph.get(field, [])):
                raise GlobalLibraryWriteError("graph_extension_conflict")
        for field in ("nodes", "edges", "child_module_refs"):
            graph[field] = generated[field]
    if renamed:
        graph.update(id=generated["id"], name=generated["name"])
    if type_changed:
        graph["metadata"] = {**graph["metadata"], "role": edited["type"]}
    return {**edited, "graph": graph}


def _check_review(path, review, name, entry, overwrite, rename_from):
    if (type(review) is not _Review or review.path != path
            or os.path.basename(path) != LIBRARY_FILENAME):
        raise GlobalLibraryWriteError("review_required")
    if (
        type(name) is not str or not name.strip() or type(overwrite) is not bool
        or (entry is None and overwrite) or (entry is not None and type(entry) is not dict)
    ):
        raise GlobalLibraryWriteError("invalid_module_change")
    if name == _WRAPPER:
        raise GlobalLibraryWriteError("reserved_module_name")
    exists = name in review.names
    if rename_from is not None:
        if (
            type(rename_from) is not str or rename_from not in review.names
            or exists or overwrite or entry is None
        ):
            raise GlobalLibraryWriteError("review_required")
    elif (entry is None and not exists) or (entry is not None and exists != overwrite):
        raise GlobalLibraryWriteError("review_required")


def _write_artifact(path, data, owned):
    with native.create_artifact(path) as (identity, stream):
        owned.append((path, identity))
        if stream.write(data) != len(data):
            raise GlobalLibraryWriteError("staging_failed")
        stream.flush()
        os.fsync(stream.fileno())
    observed_id, observed = native.read_file(path, len(data))
    if observed_id != identity or observed != data:
        raise GlobalLibraryWriteError("staging_verification_failed")
    return identity


def _commit(folder, path, review, name, entry, rename_from):
    directory = os.path.dirname(path)
    native.verify_directory(directory, folder)
    target = os.path.join(folder.path, LIBRARY_FILENAME)
    revision, original = _read(target)
    if revision is None and review.revision is not None:
        # Cooperating deletes leave a valid empty file. A disappeared
        # library requires a fresh review before it can be created again.
        raise GlobalLibraryWriteError("library_changed")
    entries, _, wrapped, problem = _decode(original)
    if problem:
        raise GlobalLibraryWriteError(problem)
    if name in review.names or rename_from is not None:
        # Exact native file ID and raw bytes also catch an atomically replaced
        # file whose definition happens to look identical on screen.
        if (
            revision != review.revision or (name in entries) != (name in review.names)
            or (rename_from is not None and rename_from not in entries)
        ):
            raise GlobalLibraryWriteError("library_changed")
    elif name in entries:
        raise GlobalLibraryWriteError("library_changed")

    if entry is None:
        del entries[name]
    else:
        entries[name] = entry
        if rename_from is not None:
            del entries[rename_from]
    data = _encode(entries, wrapped)
    after_entries, after_library, _, problem = _decode(data)
    if problem:
        raise GlobalLibraryWriteError(problem)

    stem = f".{LIBRARY_FILENAME}.{uuid4().hex}"
    temporary = os.path.join(folder.path, stem + ".tmp")
    owned = []
    backup_name = None
    possibly_published = False
    try:
        staged_id = _write_artifact(temporary, data, owned)
        if original is not None:
            backup_name = stem + ".bak"
            _write_artifact(os.path.join(folder.path, backup_name), original, owned)
        native.verify_directory(directory, folder)
        if _read(target)[0] != revision:
            raise GlobalLibraryWriteError("library_changed")
        possibly_published = True
        if original is None:
            try:
                os.rename(temporary, target)  # Windows rename never replaces a file.
            except FileExistsError:
                possibly_published = False
                raise GlobalLibraryWriteError("first_create_collision") from None
        else:
            os.replace(temporary, target)
        observed_revision, observed = _read(target)
        native.verify_directory(directory, folder)
        if observed_revision is None or observed_revision[0] != staged_id or observed != data:
            raise GlobalLibraryWriteError("publish_verification_failed")
        reviewed = _Review(path, directory, folder.identity, (), observed_revision, frozenset(after_entries))
        view = GlobalLibraryView(after_library, after_entries, reviewed)
        return GlobalLibraryCommit(view, backup_name)
    except (GlobalLibraryWriteError, native.StorageError, *native.IO_ERRORS) as exc:
        if possibly_published:
            raise GlobalLibraryWriteError(
                "publish_uncertain", unknown=True, backup_name=backup_name
            ) from None
        for artifact, identity in reversed(owned):
            native.discard_owned_artifact(artifact, identity)
        if isinstance(exc, GlobalLibraryWriteError):
            raise
        code = str(exc) if isinstance(exc, native.StorageError) else "staging_failed"
        raise GlobalLibraryWriteError(code) from None


def write_global_module_library(path, review, name, entry=None, *, overwrite=False, rename_from=None):
    """Commit one explicit, reviewed change. There is no full-library save API."""
    if getattr(_active, "writing", False):
        raise GlobalLibraryWriteError("reentrant_write")
    path = os.path.abspath(path)
    _check_review(path, review, name, entry, overwrite, rename_from)
    _active.writing = True
    result = None
    try:
        if entry is not None:
            # A proposed Project copy can carry local visual references. Omit
            # that field before serialization and validate the draft before I/O.
            entry = {field: value for field, value in entry.items() if field != REFERENCE_ASSETS_FIELD}
            validated, _, _, _ = _decode(_encode({name: entry}, False))
            entry = validated[name]
        with native.prepare_directory(os.path.dirname(path), review.anchor,
                                      review.anchor_id, review.missing) as folder:
            with native.writer_mutex(folder):
                result = _commit(folder, path, review, name, entry, rename_from)
        return result
    except (native.StorageError, *native.IO_ERRORS) as exc:
        if result is not None:
            raise GlobalLibraryWriteError(
                "publish_uncertain", unknown=True, backup_name=result.backup_name
            ) from None
        code = str(exc) if isinstance(exc, native.StorageError) else "storage_io_failed"
        raise GlobalLibraryWriteError(code) from None
    finally:
        _active.writing = False
