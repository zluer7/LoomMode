"""Bounded directory selectors and the managed project path boundary."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
import os
import ntpath
from pathlib import Path, PureWindowsPath
import re
import stat

from loommode.codex.errors import ErrorCategory, ToolRequestRejected

AUTHORITY_SHA256 = "2833784b20420be3e5d0e06d32d6e5ff00e9f9b6ac7e2b2ee432a13e7d231cdb"
_PROTECTED = frozenset({
    ".git", ".gitattributes", ".gitconfig", ".gitmodules", ".agents", ".codex", ".aws", ".ssh", ".env", "auth.json",
    "credentials", "secrets", "node_modules", "__pycache__", ".venv",
})


def reject(message):
    return ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, message, retryable=True)


def _reserved(part):
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def project_path(value):
    if not isinstance(value, str) or not value:
        raise reject("use a canonical workspace-relative path")
    parts = value.split("/")
    if any(not part or part in {".", ".."} or part.endswith((" ", "."))
           or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
           or _reserved(part) for part in parts):
        raise reject("path contains an invalid or ambiguous component")
    return value


def path_key(path):
    return ntpath.normcase(path).replace("\\", "/")


def within(path, root):
    path, root = path_key(path), path_key(root)
    return path == root or path.startswith(root + "/")


def protected(path):
    for part in path.casefold().split("/"):
        if part in _PROTECTED or part.startswith(".env.") or part.endswith((".pem", ".key", ".pfx")):
            return True
    return False


@dataclass(frozen=True)
class DevelopmentScope:
    readable_trees: tuple[str, ...]
    writable_trees: tuple[str, ...]
    excluded_paths: tuple[str, ...]

    @classmethod
    def parse(cls, value):
        fields = ('readable_trees', 'writable_trees', 'excluded_paths')
        if (not isinstance(value, dict) or set(value) != set(fields)
                or any(not isinstance(value[k], list) for k in fields)):
            raise reject("explicit readable trees, writable trees and exclusions required")
        scope = cls(*(tuple(project_path(p) for p in value[key]) for key in fields))
        for paths in (scope.readable_trees, scope.writable_trees, scope.excluded_paths):
            if len({path_key(p) for p in paths}) != len(paths):
                raise reject("duplicate development scope paths")
        if not scope.writable_trees or any(protected(p) or scope.excluded(p)
                                           for p in (*scope.readable_trees, *scope.writable_trees)):
            raise reject("scope requires authorized project directories")
        if any(not scope.readable(p) for p in scope.writable_trees):
            raise reject("writable trees must lie within the readable trees")
        return scope

    def excluded(self, path):
        return protected(path) or any(within(path, root) for root in self.excluded_paths)

    def readable(self, path):
        return not self.excluded(path) and any(within(path, root) for root in self.readable_trees)

    def writable(self, path):
        return not self.excluded(path) and any(within(path, root) for root in self.writable_trees)

    def narrow(self, selectors, exact):
        if not selectors or len({path_key(p) for p in selectors}) != len(selectors):
            raise reject("Task scope requires unique file or directory selectors")
        files, trees = [], []
        for item in selectors:
            directory = item.endswith("/")
            path = project_path(item[:-1] if directory else item)
            if self.excluded(path) or not (self.writable(path) or (not directory and path in exact)):
                raise reject("Task selector exceeds its Owner tool grant")
            (trees if directory else files).append(path)
        return tuple(files), replace(self, writable_trees=tuple(trees))


def checked_type(path, *, directory):
    info = path.lstat()
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if (getattr(info, "st_file_attributes", 0) & 0x400 or not check(info.st_mode)
            or (not directory and info.st_nlink != 1)):
        raise reject("linked, reparse, or non-regular managed target")
    if path.resolve(strict=True) != path:
        raise reject("managed target aliases another path")
    return info


def _open_windows_file(path, access, share):
    if os.name != "nt":
        raise reject("managed directory tools require the qualified Windows runtime")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    open_existing = 3
    open_reparse_and_directory = 0x02200000
    handle = open_file(str(path), access, share, None, open_existing, open_reparse_and_directory, None)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.WinError(ctypes.get_last_error())
        if error.winerror in (2, 3):
            raise FileNotFoundError(str(path)) from error
        if error.winerror in (32, 33):
            raise reject("managed path is busy; reload the current file before retrying") from error
        raise error
    return handle, close


@contextmanager
def pinned(path, *, directory):
    """Hold a Windows no-delete handle so validated names cannot be redirected."""
    # FILE_LIST_DIRECTORY / FILE_READ_DATA participates in share accounting.
    handle, close = _open_windows_file(path, 0x0001, 0x0003)
    try:
        yield checked_type(path, directory=directory)
    finally:
        close(handle)


@contextmanager
def exclusive_file(path):
    """Check and update an existing regular file through one exclusive handle."""
    import msvcrt

    handle, close = _open_windows_file(path, 0xC0000000, 0)
    try:
        checked_type(path, directory=False)
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    with os.fdopen(descriptor, "r+b") as stream:
        yield stream


@contextmanager
def managed_parent(workspace, relative, *, create=False):
    pieces = project_path(relative).split("/")
    with ExitStack() as stack:
        stack.enter_context(pinned(workspace, directory=True))
        parent = workspace
        for piece in pieces[:-1]:
            parent = parent / piece
            try:
                stack.enter_context(pinned(parent, directory=True))
            except FileNotFoundError:
                if not create:
                    raise
                parent.mkdir(exist_ok=True)
                stack.enter_context(pinned(parent, directory=True))
        yield parent / pieces[-1]
