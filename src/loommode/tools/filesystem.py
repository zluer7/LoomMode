"""Workspace and exact-target filesystem boundaries."""

from __future__ import annotations

import difflib
import hashlib
import os
from tempfile import NamedTemporaryFile
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Iterable

from .development import exclusive_file, managed_parent, pinned, project_path, reject

from loommode.codex.errors import ErrorCategory, LoomModeError, ToolRequestRejected


def _norm(path: Path) -> str:
    return os.path.normcase(str(path))


def _contains(root: Path, path: Path) -> bool:
    try:
        common = os.path.commonpath([_norm(root), _norm(path)])
    except ValueError:
        return False
    return common == _norm(root)


def normalize_relative(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, "target must be a relative path")
    candidate = Path(value)
    pure = PurePath(value)
    if candidate.is_absolute() or pure.anchor or ":" in value:
        raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, "absolute targets are denied")
    parts = candidate.parts
    if any(part in {"", ".", ".."} for part in parts):
        raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, "path traversal is denied")
    return Path(*parts).as_posix()


class WorkspaceGuard:
    def __init__(self, allowed_roots: Iterable[Path]) -> None:
        roots: list[Path] = []
        for root in allowed_roots:
            resolved = root.resolve(strict=True)
            if not resolved.is_dir():
                raise LoomModeError(ErrorCategory.CONFIG_ERROR, f"allowlisted root is not a directory: {root}")
            roots.append(resolved)
        if not roots:
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "at least one workspace root is required")
        self.allowed_roots = tuple(roots)

    def canonical_workspace(self, workspace: Path) -> Path:
        try:
            resolved = workspace.resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise LoomModeError(
                ErrorCategory.WORKSPACE_ERROR,
                f"workspace does not exist: {workspace}",
            ) from exc
        if not resolved.is_dir():
            raise LoomModeError(ErrorCategory.WORKSPACE_ERROR, "workspace is not a directory")
        if not any(_contains(root, resolved) for root in self.allowed_roots):
            raise LoomModeError(ErrorCategory.WORKSPACE_ERROR, "workspace is outside the allowlist")
        return resolved

    @staticmethod
    def target(workspace: Path, relative: str, *, must_exist: bool) -> tuple[str, Path]:
        normalized = normalize_relative(relative)
        raw = workspace / Path(normalized)
        try:
            resolved = raw.resolve(strict=must_exist)
        except FileNotFoundError as exc:
            missing = raw.resolve(strict=False)
            raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, f"target does not exist: {normalized}",
                                      retryable=missing != workspace and _contains(workspace, missing)) from exc
        except OSError as exc:
            raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, f"target does not exist: {normalized}") from exc
        if not must_exist:
            try:
                parent = raw.parent.resolve(strict=True)
            except (FileNotFoundError, OSError) as exc:
                raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, "target parent does not exist") from exc
            resolved = parent / raw.name
        if not _contains(workspace, resolved) or resolved == workspace:
            raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, "target escapes the workspace")
        return normalized, resolved


@dataclass(frozen=True)
class ReplaceResult:
    path: str
    changed: bool
    before_bytes: int
    after_bytes: int
    diff: str
    diff_truncated: bool
    after_sha256: str
    preserved_preimage: str | None = None


class BoundedFileSystem:
    def __init__(
        self,
        workspace: Path,
        *,
        readable: Iterable[str],
        writable: Iterable[str],
        development=None,
        recovery_directory: Path | None = None,
        max_read_bytes: int = 128_000,
        max_write_bytes: int = 128_000,
        max_target_bytes: int | None = None,
        max_diff_chars: int = 20_000,
    ) -> None:
        if max_target_bytes is not None and (type(max_target_bytes) is not int or max_target_bytes <= 0):
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "exact-anchor target capacity must be positive")
        self.workspace = workspace.resolve(strict=True)
        self.readable = frozenset(normalize_relative(path) for path in readable)
        self.writable = frozenset(normalize_relative(path) for path in writable)
        self.development = development
        self.recovery_directory = recovery_directory
        self.max_read_bytes = max_read_bytes
        self.max_write_bytes = max_write_bytes
        self.max_target_bytes = max_write_bytes if max_target_bytes is None else max_target_bytes
        self.max_diff_chars = max_diff_chars

    def permits(self, path, *, write=False):
        exact = self.writable if write else self.readable
        if self.development is None:
            return path in exact
        scope = self.development
        return not scope.excluded(path) and (path in exact or
            (scope.writable(path) if write else scope.readable(path)))

    def _managed_files(self):
        scope = self.development
        def visit(path, directory=False):
            name = path.relative_to(self.workspace).as_posix()
            if scope.excluded(name):
                return
            project_path(name)
            with managed_parent(self.workspace, name) as target:
                if directory:
                    with pinned(target, directory=True):
                        children = sorted(target.iterdir())
                        for child in children:
                            if not scope.excluded(child.relative_to(self.workspace).as_posix()):
                                yield from visit(child, child.is_dir())
                else:
                    with pinned(target, directory=False):
                        yield name
        files = set()
        roots = [(path, False) for path in self.readable]
        roots.extend((path, True) for path in scope.readable_trees)
        for relative, directory in roots:
            try:
                files.update(visit(self.workspace / relative, directory))
            except FileNotFoundError:
                # An explicitly granted new tree or file can be absent initially.
                if (self.workspace / relative).exists():
                    raise
        return sorted(files)

    def managed_snapshot(self):
        return {path: hashlib.sha256(self.managed_bytes(path)).hexdigest()
                for path in self.list_allowed()["files"]}

    def managed_bytes(self, relative, limit=None):
        relative = project_path(relative)
        if not self.permits(relative):
            raise reject("read target is not authorized")
        try:
            with managed_parent(self.workspace, relative) as path, pinned(path, directory=False):
                with path.open("rb") as stream:
                    return stream.read() if limit is None else stream.read(limit)
        except FileNotFoundError as exc:
            raise reject("file does not exist: " + relative) from exc

    @staticmethod
    def _publish_new(path, data):
        stream = NamedTemporaryFile(dir=path.parent, prefix=".loommode-", delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                stream.write(data)
            try:
                # Windows rename publishes the finished bytes without overwriting a name.
                os.rename(temporary, path)
            except FileExistsError as exc:
                raise reject("target already exists; use anchored replacement") from exc
        finally:
            temporary.unlink(missing_ok=True)

    def create_text(self, relative, content):
        relative = project_path(relative)
        if self.development is None or not self.permits(relative, write=True):
            raise reject("creation target is not authorized")
        data = content.encode("utf-8")
        if "\x00" in content or len(data) > self.max_target_bytes:
            raise reject("new file must be UTF-8 text within the tool capacity")
        with managed_parent(self.workspace, relative, create=True) as path:
            self._publish_new(path, data)
            canonical = path.resolve(strict=True).relative_to(self.workspace).as_posix()
        return {"path": canonical, "changed": True, "after_bytes": len(data),
                "after_sha256": hashlib.sha256(data).hexdigest()}

    def _replace_managed(self, relative, before, after):
        directory = self.recovery_directory
        if directory is None:
            raise reject("managed replacement requires its Host recovery directory")
        # Place recovery bytes in the owning Host's runtime namespace.
        with (managed_parent(directory.parent, directory.name + "/before", create=True) as recovery,
              managed_parent(self.workspace, relative) as path):
            canonical = path.resolve(strict=True).relative_to(self.workspace).as_posix()
            with exclusive_file(path) as target:
                if target.read(self.max_target_bytes + 1) != before:
                    raise reject("file changed before the replacement")
                with NamedTemporaryFile(dir=recovery.parent, prefix="before-", delete=False) as original:
                    preserved = Path(original.name)
                    original.write(before)
                    original.flush()
                    os.fsync(original.fileno())
                try:
                    target.seek(0)
                    target.write(after)
                    target.truncate()
                    target.flush()
                    os.fsync(target.fileno())
                except OSError as exc:
                    raise LoomModeError(ErrorCategory.TOOL_EXECUTION_ERROR,
                                        "managed edit effect is uncertain; original preserved",
                                        details={"preimage_path": str(preserved),
                                                 "preimage_sha256": hashlib.sha256(before).hexdigest()}) from exc
            try:
                preserved.unlink()
            except OSError:
                return canonical, str(preserved)
            return canonical, None

    def list_allowed(self) -> dict[str, list[str]]:
        if self.development is not None:
            return {"files": self._managed_files()}
        present = [path for path in sorted(self.readable) if (self.workspace / path).is_file()]
        return {"files": present}

    def read_text(self, relative: str) -> dict[str, object]:
        if self.development is not None:
            data = self.managed_bytes(relative, self.max_read_bytes + 1)
            if len(data) > self.max_read_bytes:
                raise reject("read target exceeds the tool capacity")
            try:
                return {"path": relative, "text": data.decode("utf-8"), "bytes": len(data)}
            except UnicodeDecodeError as exc:
                raise reject("managed read requires UTF-8") from exc
        normalized = normalize_relative(relative)
        if normalized not in self.readable:
            raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "read target is not authorized")
        _, path = WorkspaceGuard.target(self.workspace, normalized, must_exist=True)
        if not path.is_file():
            raise LoomModeError(ErrorCategory.WORKSPACE_ERROR, "read target is not a regular file")
        size = path.stat().st_size
        if size > self.max_read_bytes:
            raise ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, "read target exceeds the size limit",
                                      retryable=True, details={"max_bytes": self.max_read_bytes, "actual_bytes": size})
        return {"path": normalized, "text": path.read_text(encoding="utf-8"), "bytes": size}

    def replace_text(self, relative: str, expected: str, replacement: str) -> ReplaceResult:
        normalized = project_path(relative) if self.development is not None else normalize_relative(relative)
        if not self.permits(normalized, write=True):
            raise ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, "write target is not authorized")
        if not expected:
            raise ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, "empty replacement anchors are denied",
                                      retryable=True)
        if len(expected.encode("utf-8")) > self.max_write_bytes or len(replacement.encode("utf-8")) > self.max_write_bytes:
            raise ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, "replacement input exceeds the size limit",
                                      retryable=True, details={"max_bytes": self.max_write_bytes})
        if self.development is not None:
            raw = self.managed_bytes(normalized, self.max_target_bytes + 1)
        else:
            _, path = WorkspaceGuard.target(self.workspace, normalized, must_exist=True)
            if not path.is_file():
                raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, "write target is not a regular file")
            with path.open("rb") as source:
                raw = source.read(self.max_target_bytes + 1)
        if len(raw) > self.max_target_bytes:
            raise ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, "target exceeds bounded exact-anchor editing capacity",
                                      retryable=True, details={"max_bytes": self.max_target_bytes})
        try:
            before = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolRequestRejected(ErrorCategory.WORKSPACE_ERROR, "exact-anchor editing requires UTF-8",
                                      retryable=True) from exc
        if "\r\n" in before and "\n" not in before.replace("\r\n", ""):
            expected = expected.replace("\r\n", "\n").replace("\n", "\r\n")
            replacement = replacement.replace("\r\n", "\n").replace("\n", "\r\n")
        occurrences = before.count(expected)
        if occurrences != 1:
            raise ToolRequestRejected(
                ErrorCategory.TOOL_EXECUTION_ERROR,
                "expected text must occur exactly once",
                retryable=True,
                details={"occurrences": occurrences},
            )
        after = before.replace(expected, replacement, 1)
        encoded = after.encode("utf-8")
        after_bytes = len(encoded)
        if after_bytes > self.max_target_bytes:
            raise ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, "result exceeds the write size limit",
                                      retryable=True, details={"max_bytes": self.max_target_bytes,
                                                               "actual_bytes": after_bytes})
        diff = "".join(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"a/{normalized}",
                tofile=f"b/{normalized}",
            )
        )
        truncated = len(diff) > self.max_diff_chars
        preserved = None
        if self.development is not None:
            normalized, preserved = self._replace_managed(normalized, raw, encoded)
        else:
            path.write_text(after, encoding="utf-8", newline="")
        return ReplaceResult(
            path=normalized,
            changed=True,
            before_bytes=len(raw),
            after_bytes=after_bytes,
            diff=diff[: self.max_diff_chars],
            diff_truncated=truncated,
            after_sha256=hashlib.sha256(encoded).hexdigest(),
            preserved_preimage=preserved,
        )
