from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.global_module_library import GlobalLibraryCommit, GlobalLibraryView, GlobalLibraryWriteError
from ui import global_module_library_session as session


@pytest.fixture
def context(monkeypatch):
    state = {
        "settings": {"global_module_library_dir": "modules"},
        "project": object(),
        "history": ["keep"],
    }
    st = SimpleNamespace(session_state=state, warning=Mock(), error=Mock())
    snapshot = GlobalLibraryView({"old": {"body": "old"}}, {}, object())
    inspector = Mock(return_value=snapshot)
    monkeypatch.setattr(session, "st", st)
    monkeypatch.setattr(session, "inspect_global_module_library", inspector)
    return st, inspector


def test_cached_query_reruns_and_settings_changes_are_inspection_only(context, monkeypatch):
    st, inspect = context
    writer = Mock()
    monkeypatch.setattr(session, "write_global_module_library", writer)
    first = session.get_session_global_module_library()
    assert session.get_session_global_module_library() is first
    assert inspect.call_count == 1
    st.session_state["settings"]["global_module_library_dir"] = "next"
    second = session.get_session_global_module_library()
    assert second.path != first.path
    assert second.widget_key != first.widget_key
    assert inspect.call_count == 2
    writer.assert_not_called()


def test_only_verified_commit_view_is_cached_without_an_extra_read(context, monkeypatch):
    st, inspect = context
    first = session.get_session_global_module_library()
    persisted = GlobalLibraryView({"new": {"body": "checked"}}, {}, object())
    writer = Mock(return_value=GlobalLibraryCommit(persisted, None))
    monkeypatch.setattr(session, "write_global_module_library", writer)
    assert session.save_and_cache_global_module_library(first, "new", {"body": "value"})
    second = session.get_session_global_module_library()
    assert second.view is persisted
    assert second.widget_key != first.widget_key
    assert inspect.call_count == 1
    writer.assert_called_once_with(first.path, first.view.review, "new", {"body": "value"},
                                   overwrite=False, rename_from=None)


@pytest.mark.parametrize("unknown", [False, True])
def test_conflict_or_unknown_refreshes_without_blessing_a_write(context, monkeypatch, unknown):
    st, inspect = context
    project = st.session_state["project"]
    first = session.get_session_global_module_library()
    latest = GlobalLibraryView({"remote": {"body": "remote"}}, {}, object())
    inspect.return_value = latest
    failure = GlobalLibraryWriteError("publish_uncertain" if unknown else "library_changed", unknown=unknown)
    writer = Mock(side_effect=failure)
    monkeypatch.setattr(session, "write_global_module_library", writer)

    assert not session.save_and_cache_global_module_library(first, "add", {"body": "value"})
    refreshed = session.get_session_global_module_library()
    assert refreshed.view is latest and refreshed.widget_key != first.widget_key
    assert st.session_state["project"] is project and st.session_state["history"] == ["keep"]
    assert st.error.called is unknown
    assert st.warning.called is not unknown
    assert not session.save_and_cache_global_module_library(first, "add", {"body": "value"})
    assert writer.call_count == 1


def test_changing_configured_folder_refuses_stale_displayed_review(context, monkeypatch):
    st, _ = context
    first = session.get_session_global_module_library()
    st.session_state["settings"]["global_module_library_dir"] = "next"
    writer = Mock()
    monkeypatch.setattr(session, "write_global_module_library", writer)
    assert not session.save_and_cache_global_module_library(first, "new", {"body": "value"})
    writer.assert_not_called()
    assert session.get_session_global_module_library().path != first.path


def test_unsupported_location_keeps_compatibility_read_only(context, monkeypatch):
    st, inspect = context
    inspect.return_value = GlobalLibraryView({}, {}, None, "unsupported_location")
    read = Mock(return_value={"legacy": {"body": "visible"}})
    monkeypatch.setattr(session, "load_global_module_library", read)
    same_view = session.get_session_global_module_library()
    assert same_view.view.library == read.return_value
    assert same_view.view.review is None and same_view.view.problem == "unsupported_location"
    read.assert_called_once_with(st.session_state["settings"])
