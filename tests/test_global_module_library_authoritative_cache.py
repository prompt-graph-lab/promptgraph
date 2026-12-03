import copy
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from core import global_module_library as library, io, settings
from core.project import Project


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Native Windows UI writes")


def widget(elements, prefix):
    return next(element for element in elements if element.key and element.key.startswith(prefix))


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "DEFAULT_GLOBAL_MODULE_LIBRARY_DIR", str(tmp_path / "library"))
    path = tmp_path / "library" / library.LIBRARY_FILENAME
    path.parent.mkdir()
    path.write_text(json.dumps({
        "existing": {"body": "reviewed character", "category": "Character",
                     "notes": "keep", "extension": {"future": True},
                     "attribute_groups": {"original": {"tokens": ["blue eyes"], "future": "keep"}}},
        "look": {"body": "red dress", "category": "Outfit", "unknown": ["keep"]},
    }), encoding="utf-8")
    project = Project(source_directory=str(tmp_path))
    project.module_library = {"existing": {"body": "project definition"}}
    at = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30)
    at.session_state["settings"] = {"global_module_library_dir": str(path.parent)}
    at.session_state["project"] = project
    at.session_state["history"] = ["keep-history"]
    at.session_state["startup_project_open_attempted"] = True
    at.session_state["active_management_workspace"] = "module_attribute_authoring"
    return at.run(), path, project


def prepare(at, path, action):
    if action == "rename":
        widget(at.text_input, "global_module_manager_name_existing_").set_value("renamed").run()
        return "global_module_manager_save_existing_"
    if action == "delete":
        widget(at.text_input, "global_module_manager_delete_confirm_existing_").set_value("existing").run()
        return "global_module_manager_delete_existing_"
    if action == "outfit":
        at.selectbox(key="global_module_manager_selected").select("look").run()
        return "global_module_outfit_add_attribute_group_look_"
    if action == "project":
        widget(at.checkbox, "global_module_save_overwrite_existing_").check().run()
        return "global_module_save_btn_existing_"
    assert action == "animadex"
    source = path.parent.parent / "characters.csv"
    source.write_text("name,character,trigger\nFixture Hero,fixture_hero,fixture hero\n", encoding="utf-8")
    at.text_input(key="animadex_browser_path").set_value(str(source)).run()
    at.button(key="animadex_discover_btn").click().run()
    widget(at.text_input, "animadex_module_name_").set_value("existing").run()
    widget(at.checkbox, "animadex_overwrite_").check().run()
    return "animadex_import_global_module_"


def assert_no_project_publication(at, project, before):
    assert not list(at.exception)
    assert at.session_state["project"] is project
    assert project.module_library == before
    assert at.session_state["history"] == ["keep-history"]


@pytest.mark.parametrize("action", ["rename", "delete", "outfit", "project", "animadex"])
def test_each_global_writer_needs_fresh_review_and_succeeds_after_new_confirmation(app, action):
    at, path, project = app
    action_key = prepare(at, path, action)
    old_cache = at.session_state["global_module_library_session_cache"]
    assert not widget(at.button, action_key).disabled
    before_project = copy.deepcopy(project.module_library)
    previous = old_cache.view.raw_entries["existing"]
    review = library.inspect_global_module_library(path).review
    library.write_global_module_library(path, review, "existing",
                                        {**previous, "body": "peer replacement"}, overwrite=True)
    peer_bytes = path.read_bytes()

    widget(at.button, action_key).click().run()
    assert any("Library changed" in str(item.value) for item in at.warning)
    assert not list(at.success)
    assert path.read_bytes() == peer_bytes
    assert_no_project_publication(at, project, before_project)
    refreshed = at.session_state["global_module_library_session_cache"]
    assert refreshed.widget_key != old_cache.widget_key
    assert refreshed.view.library["existing"]["body"] == "peer replacement"

    at.run()
    if action == "project":
        assert not widget(at.checkbox, "global_module_save_overwrite_existing_").value
    elif action == "animadex":
        assert not widget(at.checkbox, "animadex_overwrite_").value
    elif action == "delete":
        assert not widget(at.text_input, "global_module_manager_delete_confirm_existing_").value
    action_key = prepare(at, path, action)
    widget(at.button, action_key).click().run()
    assert_no_project_publication(at, project, before_project)
    persisted = json.loads(path.read_bytes())
    if action == "rename":
        assert "existing" not in persisted
        assert persisted["renamed"]["body"] == "peer replacement"
        assert persisted["renamed"]["extension"] == {"future": True}
    elif action == "delete":
        assert "existing" not in persisted
    elif action == "outfit":
        assert persisted["existing"]["attribute_groups"]["look"]["tokens"] == ["red dress"]
        assert persisted["existing"]["attribute_groups"]["original"]["future"] == "keep"
        assert persisted["existing"]["body"] == "peer replacement"
    elif action == "project":
        assert persisted["existing"]["body"] == "project definition"
    else:
        assert "animadex_metadata" in persisted["existing"]
    assert persisted["look"]["unknown"] == ["keep"]
    if action not in {"delete", "rename"}:
        assert persisted["existing"]["extension"] == {"future": True}


def test_read_error_is_shown_as_unavailable_and_disables_writes(app):
    at, path, _ = app
    broken = b'{"broken": '
    path.write_bytes(broken)
    at.button(key="global_module_library_reload").click().run()
    assert not list(at.exception)
    assert any("contains invalid UTF-8 or JSON" in str(item.value) for item in at.warning)
    assert widget(at.button, "global_module_save_btn_existing_").disabled
    assert not any("Global Module Library is empty" in str(item.value) for item in at.info)
    assert path.read_bytes() == broken


def test_unknown_publication_warns_and_refreshes_without_automatic_retry(app):
    at, path, project = app
    action_key = prepare(at, path, "project")
    original = path.read_bytes()
    before_project = copy.deepcopy(project.module_library)

    with patch.object(library.os, "replace", side_effect=OSError("private detail")) as failure:
        widget(at.button, action_key).click().run()
        assert failure.call_count == 1
    assert any("outcome could not be verified" in str(item.value) for item in at.error)
    assert "private detail" not in str(at.error)
    assert not list(at.success)
    assert_no_project_publication(at, project, before_project)
    assert path.read_bytes() == original
    assert [item.read_bytes() for item in path.parent.glob(".*.bak")] == [original]


def test_core_io_exposes_no_plain_global_library_writer():
    assert not hasattr(io, "save_global_module_library")
