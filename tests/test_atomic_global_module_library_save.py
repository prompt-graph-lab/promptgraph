import json
import os
import sys
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import pytest

from core import global_module_library as library
from core.io import load_global_module_library


native = pytest.mark.skipif(sys.platform != "win32", reason="Native Windows writer contract")


@pytest.fixture
def path(tmp_path):
    return tmp_path / library.LIBRARY_FILENAME


def put(path, name, body="replacement", **options):
    view = library.inspect_global_module_library(path)
    assert not view.problem, view.problem
    return library.write_global_module_library(path, view.review, name, {"body": body}, **options)


def assert_refused(path, view, code):
    before = path.read_bytes()
    with pytest.raises(library.GlobalLibraryWriteError) as refused:
        library.write_global_module_library(path, view.review, "other", {"body": "new"})
    assert (refused.value.outcome, refused.value.code) == ("refused", code)
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]


INVALID = [
    (b"", "invalid_library_json"),
    (b"[]", "invalid_library_shape"),
    (b'{"entry":42}', "invalid_library_shape"),
    (b'{"entry":{"body":false}}', "invalid_library_shape"),
    (b'{"entry":{"body":"x","core_tokens":"bad"}}', "invalid_library_shape"),
    (b'{"entry":{"body":"x","graph":{"version":2}}}', "library_normalization_failed"),
    (b'{"entry":{"graph":{"nodes":[null]}}}', "invalid_library_shape"),
    (b'{"entry":{"graph":{"nodes":[{"id":"n1","kind":"token","text":false}]}}}', "invalid_library_shape"),
    (b'{"entry":{"graph":{"nodes":[{"id":"n1","kind":"token","text":""}]}}}', "library_normalization_failed"),
    (b'{"entry":{"body":"x","attribute_groups":{"bad":{}}}}', "library_normalization_failed"),
    (b'{"entry":"one","entry":"two"}', "duplicate_json_key"),
    (b'{"entry":{"body":"x","meta":{"n":1,"\\u006e":2}}}', "duplicate_json_key"),
    (b'{"entry":{"body":"x","meta":[NaN]}}', "nonfinite_json_number"),
    (b'{"entry":{"body":"x","meta":[Infinity]}}', "nonfinite_json_number"),
    (b'{"entry":{"body":"x","meta":[-Infinity]}}', "nonfinite_json_number"),
    (b'{"entry":{"body":"x","meta":[1e900]}}', "nonfinite_json_number"),
    (b'{"entry":{"body":"x","meta":[1.234567890123456789]}}', "json_number_not_round_trippable"),
    (b'{"entry":"\xff"}', "invalid_library_json"),
    (b'\xef\xbb\xbf{}', "invalid_library_json"),
    (b'{"\\ud800":"x"}', "invalid_library_json"),
    (b'{"entry":{"body":"\\udfff"}}', "invalid_library_json"),
    (b'{"module_library":"legacy actual name","entry":"keep"}', "reserved_module_name"),
    (b'{"module_library":{"module_library":"inner actual name","entry":"keep"}}', "reserved_module_name"),
    (b'{"module_library":{"module_library":{"body":"inner name"},"entry":"keep"}}', "reserved_module_name"),
    (b'{"module_library":{"entry":"x"},"extra_metadata":{"future":true}}', "ambiguous_library_wrapper"),
    (b'{"module_library":{"body":"actual definition"}}', "ambiguous_library_wrapper"),
    (b'{"module_library":{"type":"generic","category":"Outfit"}}', "ambiguous_library_wrapper"),
    (b'{"module_library":{"graph":{"nodes":[],"edges":[]}}}', "ambiguous_library_wrapper"),
]


@pytest.mark.parametrize(("data", "code"), INVALID)
def test_strict_decoder_refuses_ambiguous_or_lossy_documents(data, code):
    with pytest.raises(library.GlobalLibraryWriteError, match=code):
        library._decode(data)


def test_depth_and_number_limits():
    with pytest.raises(library.GlobalLibraryWriteError, match="json_too_deep"):
        library._decode(b'{"A":{"body":"x","deep":' + b'[' * 65 + b'0' + b']' * 65 + b'}}')
    with pytest.raises(library.GlobalLibraryWriteError, match="json_number_out_of_bounds"):
        library._decode(b'{"A":{"body":"x","number":' + b'9' * 1025 + b'}}')


@native
@pytest.mark.parametrize(("data", "code"), INVALID)
def test_corruption_after_review_never_replaces_original(path, data, code):
    path.write_bytes(b'{"existing":"original"}')
    reviewed = library.inspect_global_module_library(path)
    path.write_bytes(data)
    assert library.inspect_global_module_library(path).problem == code
    assert_refused(path, reviewed, code)


@native
def test_bounded_read_and_candidate_size_both_refuse_before_staging(path, monkeypatch):
    path.write_bytes(b'{}')
    reviewed = library.inspect_global_module_library(path)
    monkeypatch.setattr(library, "MAX_LIBRARY_BYTES", 64)
    with pytest.raises(library.GlobalLibraryWriteError, match="library_too_large"):
        library.write_global_module_library(path, reviewed.review, "target", {"body": "x" * 65})
    assert path.read_bytes() == b'{}'
    path.write_bytes(b'{}' + b' ' * 63)
    assert_refused(path, reviewed, "library_too_large")


@native
@pytest.mark.parametrize("empty", [None, b"{}", b'{"module_library":{}}'])
def test_genuine_missing_and_empty_authorable_without_read_side_effects(tmp_path, empty):
    path = tmp_path / "new" / "module-box" / library.LIBRARY_FILENAME
    if empty is not None:
        path.parent.mkdir(parents=True)
        path.write_bytes(empty)
    before = list(tmp_path.rglob("*"))
    inspected = library.inspect_global_module_library(path)
    assert inspected.library == {}
    assert inspected.review is not None
    assert list(tmp_path.rglob("*")) == before
    saved = library.write_global_module_library(path, inspected.review, "M", {"body": "yellow ribbon"})
    assert saved.outcome == "committed_verified"
    raw = json.loads(path.read_bytes())
    expected = {"M": {"body": "yellow ribbon"}}
    assert raw == ({"module_library": expected} if empty and b"module_library" in empty else expected)
    if empty is None:
        assert saved.backup_name is None
    else:
        assert (path.parent / saved.backup_name).read_bytes() == empty


@native
def test_ordinary_legacy_wrapper_and_unknown_fields_survive(path):
    original = (
        '{"module_library":{"旧式":"青い髪","body":{"body":"red eyes"},'
        '"metadata":{"body":"keep","other":{"path":"ref/value","count":0.125}}}}'
    ).encode()
    path.write_bytes(original)
    foreign = path.parent / ".global_modules.json.unknown.tmp"
    foreign.write_bytes(b"do not touch")
    saved = put(path, "新規", "笑顔")
    before = json.loads(original)["module_library"]
    after = json.loads(path.read_bytes())["module_library"]
    assert after == {**before, "新規": {"body": "笑顔"}}
    assert saved.view.library["旧式"]["body"] == "青い髪"
    assert (path.parent / saved.backup_name).read_bytes() == original
    assert foreign.read_bytes() == b"do not touch"


@native
def test_add_requires_new_review_after_existing_library_disappears(path):
    original = b'{ "one": "first", "two": {"body": "second", "extra": true} }\r\n'
    path.write_bytes(original)
    reviewed = library.inspect_global_module_library(path)
    assert reviewed.review.revision is not None
    recovery = path.with_name("recovered-library.json")
    path.rename(recovery)

    with pytest.raises(library.GlobalLibraryWriteError, match="library_changed") as error:
        library.write_global_module_library(path, reviewed.review, "new", {"body": "added"})

    assert error.value.outcome == "refused"
    assert not path.exists()
    assert list(path.parent.iterdir()) == [recovery]
    assert recovery.read_bytes() == original

    fresh = library.inspect_global_module_library(path)
    assert fresh.review.revision is None
    result = library.write_global_module_library(path, fresh.review, "new", {"body": "added"})
    assert result.outcome == "committed_verified"
    assert result.backup_name is None
    assert json.loads(path.read_bytes()) == {"new": {"body": "added"}}
    assert recovery.read_bytes() == original


@native
def test_add_can_rebase_after_a_cooperating_writer_empties_the_existing_file(path):
    path.write_bytes(b'{"old":"original"}')
    reviewed = library.inspect_global_module_library(path)
    library.write_global_module_library(path, reviewed.review, "old")
    empty = path.read_bytes()
    assert json.loads(empty) == {}

    result = library.write_global_module_library(path, reviewed.review, "new", {"body": "added"})

    assert result.outcome == "committed_verified"
    assert json.loads(path.read_bytes()) == {"new": {"body": "added"}}
    assert (path.parent / result.backup_name).read_bytes() == empty


@native
def test_old_reference_assets_are_read_only_and_never_copied_to_backup(path):
    path.write_bytes(b'{"existing":{"body":"x"}}')
    reviewed = library.inspect_global_module_library(path)
    path.write_bytes(b'{"existing":{"body":"x","reference_assets":{"private":"opaque"}}}')
    current = library.inspect_global_module_library(path)
    assert current.problem == "legacy_reference_assets"
    assert current.review is None
    assert current.library["existing"]["body"] == "x"
    assert "reference_assets" not in current.library["existing"]
    assert_refused(path, reviewed, "legacy_reference_assets")


@native
def test_io_read_failure_cannot_be_treated_as_empty(path):
    path.write_bytes(b'{"existing":"original"}')
    reviewed = library.inspect_global_module_library(path)
    with patch.object(library.native, "read_file", side_effect=library.native.StorageError("library_read_failed")):
        assert_refused(path, reviewed, "library_read_failed")


@native
def test_file_not_found_error_after_open_is_a_failed_read(path):
    import pywintypes

    path.write_bytes(b'{"existing":"original"}')
    reviewed = library.inspect_global_module_library(path)
    failure = pywintypes.error(2, "GetFileInformationByHandle", "private detail")
    with patch.object(library.native, "_file_identity", side_effect=failure):
        assert_refused(path, reviewed, "library_read_failed")


@native
def test_rename_preserves_entry_extension_and_refuses_destination_collision(path):
    path.write_bytes(b'{"old":{"body":"old","future":{"keep":true}}}')
    view = library.inspect_global_module_library(path)
    put(path, "occupied", "other")
    with pytest.raises(library.GlobalLibraryWriteError, match="library_changed"):
        library.write_global_module_library(path, view.review, "occupied", {"body": "old"}, rename_from="old")
    fresh = library.inspect_global_module_library(path)
    assert fresh.raw_entries["old"]["future"] == {"keep": True}
    result = library.write_global_module_library(path, fresh.review, "renamed", fresh.raw_entries["old"],
                                                 rename_from="old")
    assert set(result.view.library) == {"renamed", "occupied"}
    assert result.view.raw_entries["renamed"]["future"] == {"keep": True}


@native
def test_same_bytes_in_replacement_file_do_not_authorize_a_delete(path):
    original = b'{"M":"same"}'
    path.write_bytes(original)
    reviewed = library.inspect_global_module_library(path)
    other = path.parent / "separate"
    other.write_bytes(original)
    os.replace(other, path)
    with pytest.raises(library.GlobalLibraryWriteError, match="library_changed"):
        library.write_global_module_library(path, reviewed.review, "M")
    assert path.read_bytes() == original


@native
def test_linked_library_refused_without_touching_link_or_target(path):
    original = path.parent / "other.json"
    original.write_bytes(b'{"other":"keep"}')
    os.link(original, path)
    view = library.inspect_global_module_library(path)
    assert view.problem == "unsupported_library_file"
    assert view.review is None
    assert original.read_bytes() == path.read_bytes() == b'{"other":"keep"}'


@native
def test_folder_binding_cannot_follow_replacement_review(path, tmp_path):
    selected = tmp_path / "selected"
    selected.mkdir()
    path = selected / path.name
    view = library.inspect_global_module_library(path)
    selected.rename(tmp_path / "moved")
    selected.mkdir()
    with pytest.raises(library.GlobalLibraryWriteError, match="directory_changed"):
        library.write_global_module_library(path, view.review, "M", {"body": "x"})
    assert not path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Unsupported non-Windows path")
def test_unverified_platform_cannot_create_library(path):
    view = library.inspect_global_module_library(path)
    assert view.review is None
    assert view.problem == "unsupported_platform"
    assert not path.exists()


@native
def test_before_publish_fsync_failure_preserves_bytes_and_removes_only_owned_temp(path):
    original = b'{"original":"keep"}'
    path.write_bytes(original)
    foreign = path.with_suffix(".foreign")
    foreign.write_bytes(b'keep')
    with patch.object(library.os, "fsync", side_effect=OSError("private fixture detail")):
        with pytest.raises(library.GlobalLibraryWriteError, match="staging_failed") as error:
            put(path, "new")
    assert error.value.outcome == "refused"
    assert path.read_bytes() == original
    assert sorted(path.parent.iterdir()) == sorted([foreign, path])


@native
def test_preexisting_backup_name_is_never_removed_or_adopted(path):
    original = b'{"original":"keep"}'
    path.write_bytes(original)
    identifier = "a" * 32
    foreign = path.parent / f".global_modules.json.{identifier}.bak"
    foreign.write_bytes(b"someone else's artifact")
    with patch.object(library, "uuid4", return_value=SimpleNamespace(hex=identifier)):
        with pytest.raises(library.GlobalLibraryWriteError, match="staging_failed"):
            put(path, "new")
    assert path.read_bytes() == original
    assert foreign.read_bytes() == b"someone else's artifact"
    assert sorted(path.parent.iterdir()) == sorted([foreign, path])


@native
def test_same_thread_reentrancy_is_refused_while_outer_write_remains_one_shot(path):
    view = library.inspect_global_module_library(path)
    stage = library._write_artifact

    def attempt_reentry(*args):
        with pytest.raises(library.GlobalLibraryWriteError, match="reentrant_write"):
            library.write_global_module_library(path, view.review, "nested", {"body": "uncalled"})
        return stage(*args)

    with patch.object(library, "_write_artifact", side_effect=attempt_reentry) as staged:
        assert put(path, "outer").outcome == "committed_verified"
    assert staged.call_count == 1
    assert json.loads(path.read_bytes()) == {"outer": {"body": "replacement"}}


@native
def test_windows_library_and_recovery_copy_are_created_under_the_writer_acl(path):
    import win32api
    import win32con
    import win32security

    path.write_bytes(b'{"old":"keep"}')
    original = path.read_bytes()
    result = put(path, "new")
    backup = path.parent / result.backup_name
    assert backup.read_bytes() == original
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        )
    finally:
        token.Close()
    for item in (path, backup):
        security = win32security.GetNamedSecurityInfo(
            str(item), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION
        )
        acl = security.GetSecurityDescriptorDacl()
        assert security.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
        assert acl.GetAceCount() == 2
        assert {
            win32security.ConvertSidToStringSid(acl.GetAce(idx)[2]) for idx in range(acl.GetAceCount())
        } == {sid, "S-1-5-18"}


@native
def test_first_publish_uses_no_replace_even_if_target_appears_at_boundary(path):
    rename = os.rename
    appeared = b'{"legacy":"keep"}'

    def collide(source, target):
        path.write_bytes(appeared)
        rename(source, target)

    with patch.object(library.os, "rename", side_effect=collide) as publish:
        with pytest.raises(library.GlobalLibraryWriteError, match="first_create_collision") as error:
            put(path, "new")
    assert error.value.outcome == "refused"
    assert publish.call_count == 1
    assert path.read_bytes() == appeared
    assert list(path.parent.iterdir()) == [path]


@native
@pytest.mark.parametrize("stage", ["replace", "readback"])
def test_possible_publish_is_unknown_retains_exact_backup_and_does_not_retry(path, stage):
    original = b'{ "old": "original" }\r\n'
    path.write_bytes(original)
    view = library.inspect_global_module_library(path)
    replace, read_file = os.replace, library.native.read_file
    published = False

    def publish_once(source, target):
        nonlocal published
        if stage == "replace":
            raise OSError("private detail")
        replace(source, target)
        published = True

    def read(path_value, limit):
        if published:
            raise library.native.StorageError("library_read_failed")
        return read_file(path_value, limit)

    with patch.object(library.os, "replace", side_effect=publish_once) as publish, \
         patch.object(library.native, "read_file", side_effect=read):
        with pytest.raises(library.GlobalLibraryWriteError, match="publish_uncertain") as error:
            library.write_global_module_library(path, view.review, "new", {"body": "value"})

    assert publish.call_count == 1
    assert error.value.outcome == "outcome_unknown"
    assert (path.parent / error.value.backup_name).read_bytes() == original
    assert len(list(path.parent.glob(".*.tmp"))) == (stage == "replace")
    assert ("new" in load_global_module_library({"global_module_library_dir": str(path.parent)})) == published
