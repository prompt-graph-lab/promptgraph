"""Independent Windows v1 fixture. It imports no PromptGraph modules."""

import ctypes
import json
import os
import sys
import uuid
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32security


class FileIdInfo(ctypes.Structure):
    _fields_ = [("volume_serial", ctypes.c_uint64), ("identifier", ctypes.c_ubyte * 16)]


def security():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        sid = win32security.ConvertSidToStringSid(user)
    finally:
        token.Close()
    descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;GA;;;{sid})(A;;GA;;;SY)", 1
    )
    result = pywintypes.SECURITY_ATTRIBUTES()
    result.SECURITY_DESCRIPTOR = descriptor
    result.bInheritHandle = False
    return result


def stage(path, payload, attributes):
    handle = win32file.CreateFile(
        str(path), win32con.GENERIC_WRITE, 0, attributes, win32con.CREATE_NEW, 0, None
    )
    try:
        code, count = win32file.WriteFile(handle, payload)
        assert code == 0 and count == len(payload)
        win32file.FlushFileBuffers(handle)
    finally:
        handle.Close()
    assert path.read_bytes() == payload


def run(folder):
    directory = win32file.CreateFile(
        folder, win32con.GENERIC_READ, win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
        None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_BACKUP_SEMANTICS, None
    )
    get_info = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(FileIdInfo), ctypes.c_uint32]
    get_info.restype = ctypes.c_int
    identity = FileIdInfo()
    try:
        assert get_info(int(directory), 18, ctypes.byref(identity), ctypes.sizeof(identity))
        label = f"Global\\PromptGraph.GlobalModuleLibrary.Write.v1.{identity.volume_serial:016x}.{bytes(identity.identifier).hex()}"
        canonical = Path(win32file.GetFinalPathNameByHandle(directory, 1))
        attributes = security()
        mutex = win32event.CreateMutex(attributes, False, label)
        try:
            print(label, flush=True)
            assert win32event.WaitForSingleObject(mutex, 3000) == win32event.WAIT_OBJECT_0
            try:
                target = canonical / "global_modules.json"
                original = target.read_bytes() if target.exists() else None
                print("locked", flush=True)
                command = sys.stdin.readline().strip()
                if command == "abandon":
                    os._exit(0)
                if command.startswith("put "):
                    payload = json.loads(original) if original is not None else {}
                    payload[command[4:]] = {"body": "written by peer"}
                    data = json.dumps(payload, ensure_ascii=False, indent=2).encode()
                    stem = ".global_modules.json." + uuid.uuid4().hex
                    temporary = canonical / (stem + ".tmp")
                    stage(temporary, data, attributes)
                    if original is None:
                        os.rename(temporary, target)
                    else:
                        stage(canonical / (stem + ".bak"), original, attributes)
                        assert target.read_bytes() == original
                        os.replace(temporary, target)
                    assert target.read_bytes() == data
                else:
                    assert command == "release"
                print("done", flush=True)
            finally:
                win32event.ReleaseMutex(mutex)
        finally:
            mutex.Close()
    finally:
        directory.Close()


if __name__ == "__main__":
    run(sys.argv[1])
