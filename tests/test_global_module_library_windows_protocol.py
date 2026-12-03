from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
from threading import Event, Thread
from unittest.mock import patch

import pytest

from core import global_module_library as library


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Real Windows NTFS protocol")
PEER = Path(__file__).parent / "fixtures" / "global_library_v1_windows_peer.py"


@contextmanager
def peer(folder):
    with subprocess.Popen(
        [sys.executable, "-u", str(PEER), str(folder)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as process:
        replies = Queue()

        def listen():
            for line in process.stdout:
                replies.put(line.rstrip())
            replies.put("<peer exited>")

        reader = Thread(target=listen, daemon=True)
        reader.start()

        def read():
            return replies.get(timeout=10)

        def send(command):
            process.stdin.write(command + "\n")
            process.stdin.flush()

        try:
            yield read, send, process
        finally:
            if process.poll() is None:
                process.stdin.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            reader.join(timeout=5)


@pytest.fixture
def library_paths(tmp_path):
    import _winapi

    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    _winapi.CreateJunction(str(real), str(alias))
    return real / library.LIBRARY_FILENAME, alias / library.LIBRARY_FILENAME


@pytest.mark.parametrize("first", ["public", "peer"])
@pytest.mark.parametrize("existed", [True, False])
def test_two_real_processes_serialize_disjoint_commits_in_both_orders(library_paths, first, existed):
    path, alias = library_paths
    if existed:
        path.write_bytes(b'{}')
    reviewed = library.inspect_global_module_library(path)
    assert reviewed.review is not None
    lock_name = library.native.LOCK_PREFIX + reviewed.review.anchor_id
    call = library.write_global_module_library
    if first == "public":
        entered, proceed = Event(), Event()
        original_commit = library._commit

        def hold_public_commit(*args):
            entered.set()
            assert proceed.wait(10)
            return original_commit(*args)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(library, "_commit", side_effect=hold_public_commit):
            pending = pool.submit(call, path, reviewed.review, "public", {"body": "first"})
            assert entered.wait(10)
            with peer(alias.parent) as (read, send, process):
                assert read() == lock_name
                proceed.set()
                assert pending.result(timeout=10).outcome == "committed_verified"
                assert read() == "locked"
                send("put peer")
                assert read() == "done"
                assert process.wait(timeout=10) == 0
    else:
        entered = Event()
        wait = library.native.win32event.WaitForSingleObject

        def observe_wait(*args):
            entered.set()
            return wait(*args)

        with peer(alias.parent) as (read, send, process):
            assert read() == lock_name and read() == "locked"
            with ThreadPoolExecutor(max_workers=1) as pool, patch.object(
                library.native.win32event, "WaitForSingleObject", side_effect=observe_wait
            ):
                pending = pool.submit(call, path, reviewed.review, "public", {"body": "second"})
                assert entered.wait(10)
                send("put peer")
                assert read() == "done"
                assert pending.result(timeout=10).outcome == "committed_verified"
            assert process.wait(timeout=10) == 0
    assert list(json.loads(path.read_bytes())) == (
        ["public", "peer"] if first == "public" else ["peer", "public"]
    )
    assert len(list(path.parent.glob(".*.bak"))) == (2 if existed else 1)


@pytest.mark.parametrize("action", ["overwrite", "delete", "rename", "create"])
def test_peer_replacement_invalidates_reviewed_action(library_paths, action):
    path, alias = library_paths
    path.write_bytes(b'{"M":{"body":"reviewed"}}' if action != "create" else b'{}')
    reviewed = library.inspect_global_module_library(path)
    with peer(alias.parent) as (read, send, process):
        assert read().endswith(reviewed.review.anchor_id) and read() == "locked"
        send("put M")
        assert read() == "done"
        assert process.wait(timeout=10) == 0
    with pytest.raises(library.GlobalLibraryWriteError, match="library_changed"):
        if action == "overwrite":
            library.write_global_module_library(path, reviewed.review, "M", {"body": "ours"}, overwrite=True)
        elif action == "delete":
            library.write_global_module_library(path, reviewed.review, "M")
        elif action == "rename":
            library.write_global_module_library(path, reviewed.review, "renamed", {"body": "ours"}, rename_from="M")
        else:
            library.write_global_module_library(path, reviewed.review, "M", {"body": "ours"})
    assert json.loads(path.read_bytes()) == {"M": {"body": "written by peer"}}
    assert len(list(path.parent.glob(".*.bak"))) == 1


def test_case_alias_timeout_then_release(library_paths):
    path, _alias = library_paths
    alternate_case = path.parent.with_name(path.parent.name.upper())
    view = library.inspect_global_module_library(path)
    with peer(alternate_case) as (read, send, process):
        assert read() == library.native.LOCK_PREFIX + view.review.anchor_id
        assert read() == "locked"
        with pytest.raises(library.GlobalLibraryWriteError, match="lock_timeout") as error:
            library.write_global_module_library(path, view.review, "M", {"body": "value"})
        assert error.value.outcome == "refused"
        assert list(path.parent.iterdir()) == []
        send("release")
        assert read() == "done"
        assert process.wait(timeout=10) == 0
    assert library.write_global_module_library(path, view.review, "M", {"body": "value"}).view.library


def test_abandoned_mutex_requires_fresh_strict_read_and_ignores_orphan(library_paths):
    import win32con
    import win32event

    path, alias = library_paths
    path.write_bytes(b'{}')
    reviewed = library.inspect_global_module_library(path)
    orphan = path.parent / ".global_modules.json.orphan.tmp"
    orphan.write_bytes(b'{"interrupted":')
    with peer(alias.parent) as (read, send, process):
        name = read()
        assert read() == "locked"
        keep = win32event.OpenMutex(win32con.SYNCHRONIZE, False, name)
        try:
            send("abandon")
            assert process.wait(timeout=10) == 0
            wait = win32event.WaitForSingleObject
            observed = []

            def record_wait(*args):
                result = wait(*args)
                observed.append(result)
                return result

            with patch.object(win32event, "WaitForSingleObject", side_effect=record_wait):
                result = library.write_global_module_library(path, reviewed.review, "new", {"body": "safe"})
            assert observed == [win32event.WAIT_ABANDONED]
            assert result.outcome == "committed_verified"
        finally:
            keep.Close()
    assert orphan.read_bytes() == b'{"interrupted":'
    assert json.loads(path.read_bytes()) == {"new": {"body": "safe"}}


def test_legacy_writer_can_bypass_the_mutex_on_disposable_files(library_paths):
    path, _alias = library_paths
    path.write_bytes(b'{}')
    view = library.inspect_global_module_library(path)
    replace = os.replace

    def external_write_between_final_check_and_publish(source, target):
        subprocess.run(
            [sys.executable, "-c",
             "import os, sys; from pathlib import Path; p = Path(sys.argv[1]); "
             "s = p.with_suffix('.legacy'); s.write_bytes(b'{\"legacy\":\"updated\"}'); os.replace(s, p)",
             str(path)],
            check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        replace(source, target)

    with patch.object(library.os, "replace", side_effect=external_write_between_final_check_and_publish):
        result = library.write_global_module_library(path, view.review, "public", {"body": "updated"})
    assert result.outcome == "committed_verified"
    assert json.loads(path.read_bytes()) == {"public": {"body": "updated"}}
