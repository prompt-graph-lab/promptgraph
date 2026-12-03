"""Internal native operations for the Global Module Library v1 writer."""

import ctypes
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import lru_cache
import os
import re

try:
    import msvcrt
    import pywintypes
    import win32api
    import win32con
    import win32event
    import win32file
    import win32security
except ImportError:
    win32file = None


LOCK_PREFIX = "Global\\PromptGraph.GlobalModuleLibrary.Write.v1."
LOCK_TIMEOUT_MS = 3000
_DIRECTORY = 0x10
_REPARSE_POINT = 0x400
_VOLUME_GUID = re.compile(r"\\\\\?\\Volume\{[0-9a-fA-F-]{36}\}")


class StorageError(Exception):
    """Content-free storage refusal."""


class _MissingFile(Exception):
    """The scoped file could not be opened because it does not exist."""


@dataclass(frozen=True)
class Directory:
    path: str
    identity: str


class _FileIdInfo(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_uint64), ("file_id", ctypes.c_ubyte * 16)]


@lru_cache(maxsize=1)
def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    for name in ("GetFileInformationByHandleEx", "SetFileInformationByHandle"):
        method = getattr(kernel, name)
        method.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        method.restype = ctypes.c_int
    return kernel


def _identity(handle):
    info = _FileIdInfo()
    if not _kernel().GetFileInformationByHandleEx(int(handle), 18, ctypes.byref(info), ctypes.sizeof(info)):
        raise StorageError("file_identity_unavailable")
    if not any(info.file_id):
        raise StorageError("file_identity_unavailable")
    return f"{info.volume:016x}.{bytes(info.file_id).hex()}"


def _security_attributes():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        )
    finally:
        token.Close()
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.bInheritHandle = False
    attributes.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;GA;;;{sid})(A;;GA;;;SY)", win32security.SDDL_REVISION_1
    )
    return attributes


def _validate_location(path):
    if os.name != "nt" or win32file is None:
        raise StorageError("unsupported_platform")
    drive, rest = os.path.splitdrive(path)
    if (
        not re.fullmatch(r"[A-Za-z]:", drive)
        or not rest.startswith("\\")
        or any(os.path.isreserved(part) for part in rest.split("\\") if part)
        or win32file.GetDriveType(drive + "\\") != win32con.DRIVE_FIXED
    ):
        raise StorageError("unsupported_location")


@contextmanager
def _directory(path, *, follow_alias):
    flags = win32con.FILE_FLAG_BACKUP_SEMANTICS
    if not follow_alias:
        flags |= win32file.FILE_FLAG_OPEN_REPARSE_POINT
    try:
        handle = win32file.CreateFile(
            path, win32con.GENERIC_READ, win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
            None, win32con.OPEN_EXISTING, flags, None,
        )
    except pywintypes.error as exc:
        if exc.winerror in (2, 3):
            # A dangling link is not permission to create a directory.
            try:
                os.lstat(path)
            except FileNotFoundError:
                raise FileNotFoundError from None
        raise StorageError("directory_unavailable") from None
    try:
        attributes = win32file.GetFileInformationByHandle(handle)[0]
        if not attributes & _DIRECTORY or attributes & _REPARSE_POINT:
            raise StorageError("unsupported_location")
        try:
            resolved = win32file.GetFinalPathNameByHandle(handle, 1)
        except pywintypes.error:
            raise StorageError("unsupported_location") from None
        volume = os.path.splitdrive(resolved)[0]
        if (
            not _VOLUME_GUID.fullmatch(volume)
            or win32file.GetDriveType(volume + "\\") != win32con.DRIVE_FIXED
            or win32api.GetVolumeInformation(volume + "\\")[-1] != "NTFS"
        ):
            raise StorageError("unsupported_location")
        yield Directory(resolved, _identity(handle))
    finally:
        handle.Close()


@contextmanager
def locate_directory(path):
    """Find the pinned, existing anchor without creating anything."""
    _validate_location(path)
    missing = []
    with ExitStack() as handles:
        while True:
            try:
                directory = handles.enter_context(_directory(path, follow_alias=True))
                break
            except FileNotFoundError:
                parent, name = os.path.split(path)
                if not name or parent == path:
                    raise StorageError("directory_unavailable") from None
                missing.append(name)
                path = parent
        yield path, directory, tuple(reversed(missing))


@contextmanager
def prepare_directory(path, anchor, identity, missing):
    _validate_location(path)
    with ExitStack() as handles:
        directory = handles.enter_context(_directory(anchor, follow_alias=True))
        if directory.identity != identity:
            raise StorageError("directory_changed")
        for part in missing:
            child = os.path.join(directory.path, part)
            try:
                directory = handles.enter_context(_directory(child, follow_alias=False))
            except FileNotFoundError:
                try:
                    os.mkdir(child)
                except FileExistsError:
                    pass  # Another cooperating writer can bootstrap the same folder.
                directory = handles.enter_context(_directory(child, follow_alias=False))
        verify_directory(path, directory)
        yield directory


def verify_directory(path, directory):
    with _directory(path, follow_alias=True) as current:
        if current.identity != directory.identity:
            raise StorageError("directory_changed")


@contextmanager
def writer_mutex(directory):
    handle = win32event.CreateMutex(_security_attributes(), False, LOCK_PREFIX + directory.identity)
    try:
        result = win32event.WaitForSingleObject(handle, LOCK_TIMEOUT_MS)
        if result == win32event.WAIT_TIMEOUT:
            raise StorageError("lock_timeout")
        if result not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
            raise StorageError("lock_unavailable")
        # An abandoned mutex still grants ownership. The caller starts with a
        # fresh strict read and ignores every leftover temporary/backup file.
        try:
            yield
        finally:
            win32event.ReleaseMutex(handle)
    finally:
        handle.Close()


def _file_identity(handle):
    info = win32file.GetFileInformationByHandle(handle)
    if (
        info[0] & (_DIRECTORY | _REPARSE_POINT)
        or info[7] != 1
        or win32file.GetFileType(handle) != win32con.FILE_TYPE_DISK
    ):
        raise StorageError("unsupported_library_file")
    return _identity(handle)


@contextmanager
def _open_file(path, access, sharing, *, create=False):
    attributes = _security_attributes() if create else None
    creation = win32con.CREATE_NEW if create else win32con.OPEN_EXISTING
    flags = win32file.FILE_FLAG_OPEN_REPARSE_POINT | win32con.FILE_FLAG_BACKUP_SEMANTICS
    try:
        handle = win32file.CreateFile(path, access, sharing, attributes, creation, flags, None)
    except pywintypes.error as exc:
        if not create and exc.winerror == 2:
            raise _MissingFile from None
        raise
    try:
        yield handle, _file_identity(handle)
    finally:
        handle.Close()


def _stream(handle, mode):
    access = os.O_RDONLY if mode == "rb" else os.O_WRONLY
    fd = msvcrt.open_osfhandle(int(handle), access | os.O_BINARY | os.O_NOINHERIT)
    handle.Detach()
    try:
        return os.fdopen(fd, mode)
    except Exception:
        os.close(fd)
        raise


def read_file(path, limit):
    try:
        with _open_file(path, win32con.GENERIC_READ,
                        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_DELETE) as (handle, identity):
            with _stream(handle, "rb") as stream:
                return identity, stream.read(limit + 1)
    except _MissingFile:
        return None, None
    except IO_ERRORS:
        raise StorageError("library_read_failed") from None


@contextmanager
def create_artifact(path):
    with _open_file(path, win32con.GENERIC_WRITE, 0, create=True) as (handle, identity):
        with _stream(handle, "wb") as stream:
            yield identity, stream


def discard_owned_artifact(path, identity):
    """Mark the exact file for deletion by handle, or leave it alone."""
    try:
        with _open_file(path, win32con.GENERIC_READ | win32con.DELETE,
                        win32con.FILE_SHARE_READ) as (handle, observed):
            if observed == identity:
                delete = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile
                _kernel().SetFileInformationByHandle(int(handle), 4, ctypes.byref(delete), ctypes.sizeof(delete))
    except (_MissingFile, StorageError, *IO_ERRORS):
        pass


IO_ERRORS = (OSError,) if win32file is None else (OSError, pywintypes.error)
