"""Dynamic-tool host with profile checks, fixed targets, and safe audit records."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import copy
import hashlib
from uuid import uuid4
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from threading import RLock
from typing import Any

from loommode.codex.errors import ErrorCategory, ErrorRecord, LoomModeError, ToolRequestRejected, error_record
from .development import DevelopmentScope, project_path, reject
from .project_test import ProjectTestSandbox
from .filesystem import BoundedFileSystem, WorkspaceGuard, normalize_relative
from .git import GitRuntime, require_clean_inventory, require_no_commit_evidence
from .test_runner import FixedTestRunner, TestSpec, check_execution_control


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ToolProfile(StrEnum):
    READ_ONLY_REVIEW = "READ_ONLY_REVIEW"
    BOUNDED_DEVELOPMENT = "BOUNDED_DEVELOPMENT"


class ToolPhase(StrEnum):
    IMPLEMENTATION = "IMPLEMENTATION"
    COMMIT_AUTHORIZED = "COMMIT_AUTHORIZED"
    SUSPENDED = "SUSPENDED"


@dataclass(frozen=True)
class ToolPolicy:
    workspace: Path
    profile: ToolProfile
    readable_paths: tuple[str, ...]
    writable_paths: tuple[str, ...] = ()
    stageable_paths: tuple[str, ...] = ()
    test_specs: tuple[TestSpec, ...] = ()
    commit_messages: tuple[str, ...] = ()
    allow_no_dev_change: bool = False
    normal_supply_authority_ref: str | None = None
    required_test_ids: tuple[str, ...] | None = None
    max_edit_target_bytes: int = 128_000
    preflight_test_commands: bool = True
    development: DevelopmentScope | None = None
    project_tests: ProjectTestSandbox | None = None

    def read_only(self, *, tests=(), preflight_test_commands=True):
        if self.development is None:
            return replace(self, profile=ToolProfile.READ_ONLY_REVIEW, normal_supply_authority_ref=None,
                           test_specs=tests, preflight_test_commands=preflight_test_commands)
        return ToolPolicy(self.workspace, ToolProfile.READ_ONLY_REVIEW, self.readable_paths,
                          development=replace(self.development, writable_trees=()))

    def identity_fields(self):
        value = asdict(self)
        if self.development is None:
            del value["development"], value["project_tests"]
        elif self.project_tests is not None:
            value["project_tests"] = {key: str(path) for key, path in value["project_tests"].items()
                                      if path is not None}
        return value

    def filesystem(self):
        recovery = self.project_tests.control_root.parent / "project-edits" if self.project_tests else None
        return BoundedFileSystem(self.workspace, readable=self.readable_paths, writable=self.writable_paths,
                                 max_target_bytes=self.max_edit_target_bytes, development=self.development,
                                 recovery_directory=recovery)

    def write_scope(self):
        if self.development is None:
            return self.writable_paths
        return (*self.writable_paths, *(path + "/" for path in self.development.writable_trees))

    def git_runtime(self, paths=None):
        return GitRuntime(self.workspace, stageable=self.stageable_paths if paths is None else tuple(paths),
                          commit_messages=self.commit_messages, managed=self.development is not None)

    def __post_init__(self) -> None:
        if type(self.allow_no_dev_change) is not bool:
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "no-change permission must be an explicit boolean")
        if type(self.max_edit_target_bytes) is not int or not 0 < self.max_edit_target_bytes <= 1_048_576:
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "edit target capacity must be 1 to 1048576 bytes")
        ids = tuple(spec.test_id for spec in self.test_specs)
        if self.required_test_ids is not None and (
                self.required_test_ids != ids or len(set(ids)) != len(ids)
                or (not ids and (not self.allow_no_dev_change or not self.stageable_paths or not self.commit_messages
                                 or self.normal_supply_authority_ref is not None))):
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "explicit required IDs must match the Task TestSpecs; [] requires Host no-change policy")
        if self.normal_supply_authority_ref is not None and (not isinstance(self.normal_supply_authority_ref, str)
                or not self.normal_supply_authority_ref.strip() or self.profile != ToolProfile.BOUNDED_DEVELOPMENT):
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, 'normal supply requires explicit bounded development authority reference')
        readable = {normalize_relative(path) for path in self.readable_paths}
        writable = {normalize_relative(path) for path in self.writable_paths}
        stageable = {normalize_relative(path) for path in self.stageable_paths}
        if self.development is not None:
            if any(self.development.excluded(project_path(path)) for path in readable | writable | stageable):
                raise reject("exact tool targets cannot bypass directory exclusions")
            if self.profile == ToolProfile.READ_ONLY_REVIEW and (writable or self.development.writable_trees
                                                               or self.project_tests or self.test_specs):
                raise reject("review directory grants must be read-only")
            if self.profile == ToolProfile.BOUNDED_DEVELOPMENT and (not self.project_tests or not self.test_specs):
                raise reject("directory development requires an isolated local test capability")
        elif self.project_tests:
            raise reject("project test isolation requires the directory development authority")
        if not all(path in readable or (self.development and self.development.readable(path))
                   for path in writable):
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "writable paths must also be readable")
        if not stageable.issubset(writable):
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "stageable paths must also be writable")
        if self.profile == ToolProfile.BOUNDED_DEVELOPMENT and not self.write_scope():
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "development profile requires a write target")

    def preflight(self, *, bound: ToolPolicy | None = None, check_tests: bool = True) -> None:
        try:
            workspace = self.workspace.resolve(strict=True)
        except OSError as exc:
            raise LoomModeError(ErrorCategory.WORKSPACE_ERROR, 'tool workspace does not exist') from exc
        if not workspace.is_dir():
            raise LoomModeError(ErrorCategory.WORKSPACE_ERROR, 'tool workspace is not a directory')
        for field in ('readable_paths', 'writable_paths', 'stageable_paths'):
            for value in getattr(self, field):
                relative = normalize_relative(value)
                target = (workspace / relative).resolve(strict=False)
                if not target.is_relative_to(workspace) or target == workspace:
                    raise LoomModeError(ErrorCategory.WORKSPACE_ERROR, 'policy target escapes workspace')
                if field != 'readable_paths' and Path(relative).parts[0].lower() == '.git':
                    raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, 'protected Git target is not a development grant')
        if bound:
            if bool(self.development) != bool(bound.development) or self.project_tests != bound.project_tests:
                raise reject("Task cannot change the Stage development capability")
            if self.development is not None and (
                    self.development.readable_trees != bound.development.readable_trees
                    or self.development.excluded_paths != bound.development.excluded_paths
                    or any(not bound.development.writable(p) for p in self.development.writable_trees)):
                raise reject("Task directories exceed the Stage grant")
            if workspace != bound.workspace.resolve(strict=True) or self.profile != bound.profile:
                raise LoomModeError(ErrorCategory.CONFIG_ERROR, 'task policy context mismatch')
            if self.max_edit_target_bytes > bound.max_edit_target_bytes:
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "Task edit target capacity exceeds Stage policy")
            for field in ('readable_paths', 'writable_paths', 'stageable_paths', 'commit_messages', 'test_specs'):
                if self.development is not None and field in ("writable_paths", "stageable_paths"):
                    if all(p in getattr(bound, field) or bound.development.writable(p)
                           for p in getattr(self, field)):
                        continue
                if not set(getattr(self, field)).issubset(getattr(bound, field)):
                    raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, 'task grants exceed stage grants')
        if check_tests and self.project_tests:
            for spec in self.test_specs:
                self.project_tests.validate(spec)
        if check_tests and self.preflight_test_commands:
            FixedTestRunner(workspace, self.test_specs).preflight()


@dataclass(frozen=True)
class ToolAudit:
    tool: str
    operation: str
    workspace: str
    target: str | None
    started_at: str
    ended_at: str
    result: str
    exit_status: int | None
    truncated: bool
    error_category: str | None
    effect: str = "unknown"
    correctable: bool = False
    reason: str | None = None
    call_id: str | None = None
    request_id: int | str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


READ_ONLY_TOOLS = frozenset(
    {
        "loommode_list_files",
        "loommode_read_file",
        "loommode_run_test",
        "loommode_git_status",
        "loommode_git_diff",
        "loommode_git_cached_diff",
        "loommode_git_log_head",
        "loommode_git_remotes",
    }
)

DEVELOPMENT_TOOLS = READ_ONLY_TOOLS | {
    "loommode_replace_file",
    "loommode_create_file",
    "loommode_git_stage",
    "loommode_git_commit",
}

_EFFECTFUL_TOOLS = (DEVELOPMENT_TOOLS - READ_ONLY_TOOLS) | {"loommode_run_test"}
_TOOL_ARGUMENT_TYPES = {
    "loommode_read_file": {"path": str},
    "loommode_replace_file": {"path": str, "expected": str, "replacement": str},
    "loommode_create_file": {"path": str, "text": str},
    "loommode_run_test": {"test_id": str},
    "loommode_git_stage": {"paths": list},
    "loommode_git_commit": {"message": str},
}


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": required,
    }


def _tool(name: str, description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "name": name, "description": description, "inputSchema": schema}


class BoundedToolRuntime:
    def __init__(self, policy: ToolPolicy) -> None:
        policy.preflight(check_tests=False)  # Sticky declarations can include later optional capabilities.
        self.workspace = policy.workspace.resolve(strict=True)
        if not self.workspace.is_dir():
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "tool workspace is not a directory")
        self.profile = policy.profile
        self.policy = policy
        self.stage_policy = policy
        self.phase = ToolPhase.IMPLEMENTATION
        self.poisoned = False
        self._poison_error: ErrorRecord | None = None
        self.timeout_termination: dict[str, Any] | None = None
        self.last_commit_receipt: dict[str, Any] | None = None
        self.last_no_commit_evidence: dict[str, Any] | None = None
        self.task_binding: dict[str, Any] | None = None
        self.task_start_inventory: dict[str, object] | None = None
        self.task_start_inventory_error: str | None = None
        self.test_results: dict[str, dict[str, Any]] = {}
        self.test_sources: dict[str, tuple[dict, dict]] = {}
        self._checkpoint_binding: dict[str, Any] | None = None
        self._commit_grant_used = False
        self.files = policy.filesystem()
        self.managed_writes: dict[str, str] = {}
        self.require_test_isolation = False
        self.tests = FixedTestRunner(self.workspace, policy.test_specs)
        self.git = policy.git_runtime()
        self.audit: list[ToolAudit] = []
        self._audit_base = 0
        self.audit_limit = 4096
        self._lock = RLock()

    def configure_task(self, policy: ToolPolicy, *, task_binding: dict[str, Any] | None = None) -> None:
        """Narrow sticky stage tool declarations to current task grants."""
        with self._lock:
            self.assert_usable()
            bound = self.stage_policy
            policy.preflight(bound=replace(bound, profile=self.profile))
            if policy.workspace.resolve(strict=True) != self.workspace or policy.profile != self.profile:
                raise LoomModeError(ErrorCategory.CONFIG_ERROR, "task policy context mismatch")
            self.policy = policy
            self.files = policy.filesystem()
            self.tests = FixedTestRunner(self.workspace, policy.test_specs,
                                         require_isolation=self.require_test_isolation)
            self.git = policy.git_runtime()
            # A repair on this same input keeps the original Task-start facts.
            # A converted review has no original baseline and cannot prove it.
            if task_binding != self.task_binding or self.task_binding is None:
                self.task_binding = copy.deepcopy(task_binding)
                self.task_start_inventory = None
                self.managed_writes.clear()
                self.task_start_inventory_error = None
                if (policy.allow_no_dev_change or policy.development is not None) and task_binding:
                    try:
                        self.task_start_inventory = self.git.inventory(exact_untracked=policy.development is not None)
                    except LoomModeError as exc:
                        self.task_start_inventory_error = str(exc)
            self.test_results = {}
            self.test_sources = {}
            self.phase = ToolPhase.IMPLEMENTATION
            self.last_commit_receipt = None
            self.last_no_commit_evidence = None
            self._checkpoint_binding = None
            self._commit_grant_used = False

    def authorize_commit(self, *, acceptance_ref: str, report_ref: str,
                         checkpoint_binding: dict[str, Any] | None = None) -> None:
        with self._lock:
            self.assert_usable()
            if self.profile != ToolProfile.BOUNDED_DEVELOPMENT or not acceptance_ref or not report_ref:
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "commit requires host acceptance and report")
            if self._commit_grant_used:
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "commit authorization cannot be replayed")
            self.phase = ToolPhase.COMMIT_AUTHORIZED
            self._commit_grant_used = True
            self._checkpoint_binding = copy.deepcopy(checkpoint_binding)

    def unchanged_task_inventory(self):
        scope = list(self.policy.write_scope())
        current = self.git.inventory(exact_untracked=self.policy.development is not None)
        self.require_clean_start()
        require_clean_inventory(current, workspace=str(self.workspace), scope=scope,
                                allow_new_paths=self.policy.development is not None)
        if current != self.task_start_inventory:
            raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "Task-start/current Git facts changed")
        return current

    def require_clean_start(self):
        require_clean_inventory(self.task_start_inventory, workspace=str(self.workspace),
                                scope=list(self.policy.write_scope()),
                                allow_new_paths=self.policy.development is not None)

    def project_checkpoint_paths(self):
        self.require_clean_start()
        current = self.git.inventory(exact_untracked=True)
        if any(current[field] != self.task_start_inventory[field]
               for field in ("head", "branch", "index", "tracked", "flags")):
            raise reject("Git identity changed after Task start")
        paths = self.git.project_changes(current, self.files)
        sources = self.fixed_test_sources()
        if any(p not in sources or self.managed_writes.get(p) != sources[p] for p in paths):
            raise reject("checkpoint contains changes without current managed write evidence")
        if any(p not in paths and p not in current["tracked"] for p in self.managed_writes):
            raise reject("checkpoint is missing a new managed file")
        return paths

    def project_review_facts(self):
        if self.policy.development is None or self.task_binding is None:
            raise reject("no current managed project changes")
        with self._lock:
            tracked = set((self.task_start_inventory or {}).get("tracked", ()))
            modified = sorted(set(self.managed_writes) & tracked)
            diff = self.git.project_diff(modified) if modified else None
            return {"paths": [{"path": path, "operation": "MODIFIED" if path in tracked else "CREATED",
                               "write_sha256": digest} for path, digest in sorted(self.managed_writes.items())],
                    "tracked_diff": diff.stdout if diff else "",
                    "diff_truncated": bool(diff and diff.truncated)}

    def fixed_test_sources(self):
        if self.policy.development is not None:
            return self.files.managed_snapshot()
        files = {}
        for relative in sorted(self.files.readable):
            if not (self.workspace / relative).exists():
                files[relative] = None
            else:
                _, path = WorkspaceGuard.target(self.workspace, relative, must_exist=True)
                if not path.is_file():
                    raise LoomModeError(ErrorCategory.WORKSPACE_ERROR, "fixed-test evidence requires a regular source file")
                with path.open("rb") as source:
                    files[relative] = hashlib.file_digest(source, "sha256").hexdigest()
        return files

    def host_no_dev_change(self, binding: dict[str, Any]) -> dict[str, Any]:
        """Host-only proof after Result Gate; never a dynamic model tool."""
        with self._lock:
            self.assert_usable()
            if (self.phase != ToolPhase.COMMIT_AUTHORIZED or not self.policy.allow_no_dev_change
                    or self.last_commit_receipt or self.last_no_commit_evidence):
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "no-change is not permitted or checkpoint is already consumed")
            if not binding or binding != self._checkpoint_binding or not self.task_binding:
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "no-change lacks accepted Host/Task binding")
            if (not (self.policy.stageable_paths or self.policy.development) or len(self.policy.commit_messages) != 1
                    or not self.policy.commit_messages[0].startswith(f"[{binding.get('task_id')}]")):
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "no-change cannot substitute for a missing explicit Task Git grant")
            if any(binding.get(key) != value for key, value in self.task_binding.items()):
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "no-change Task-start identity/input changed")
            scope = binding.get("scope")
            if not isinstance(scope, list) or set(scope) != set(self.policy.write_scope()):
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "no-change scope is not the explicit Host file scope")
            current = self.unchanged_task_inventory()
            tests = []
            for spec in self.policy.test_specs:
                tests.append({**asdict(spec), "argv": list(spec.argv)})
            evidence = {"schema_version": 1, "disposition": "NO_DEV_CHANGE", "verification_id": str(uuid4()),
                        "verified_at": _now(), "binding": copy.deepcopy(binding),
                        "policy": {"allow_no_dev_change": True, "writable_paths": scope,
                                   "stageable_paths": scope if self.policy.development is not None else list(self.policy.stageable_paths),
                                   "commit_messages": list(self.policy.commit_messages), "fixed_tests": tests,
                                   **({"directory_scope": True} if self.policy.development is not None else {})},
                        "task_start_inventory": copy.deepcopy(self.task_start_inventory),
                        "verified_inventory": current, "required_tests": copy.deepcopy(self.test_results)}
            require_no_commit_evidence(evidence, binding=binding)
            self.last_no_commit_evidence = copy.deepcopy(evidence)
            self.phase = ToolPhase.SUSPENDED
            return evidence

    def verify_no_dev_change(self, evidence: dict[str, Any], binding: dict[str, Any]) -> None:
        with self._lock:
            self.assert_usable()
            require_no_commit_evidence(evidence, binding=binding)
            if (self.phase != ToolPhase.SUSPENDED or self.last_commit_receipt
                    or evidence != self.last_no_commit_evidence or binding != self._checkpoint_binding
                    or evidence["required_tests"] != self.test_results
                    or evidence["verified_inventory"] != self.git.inventory()):
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "no-change evidence is not this live Host's unchanged checkpoint")

    def suspend_mutations(self) -> None:
        # A stop fence must not wait for a callback holding the runtime lock.
        # It prevents future mutation admission; an already in-flight effect
        # remains UNKNOWN until its owned worker/resources are actually joined.
        self.phase = ToolPhase.SUSPENDED

    def set_profile(self, profile: ToolProfile) -> None:
        with self._lock:
            self.assert_usable()
            if self.profile == ToolProfile.BOUNDED_DEVELOPMENT and profile == ToolProfile.READ_ONLY_REVIEW:
                raise LoomModeError(ErrorCategory.CONFIG_ERROR, "development profile cannot revert to fresh review")
            self.profile = profile

    def assert_usable(self) -> None:
        if self.poisoned:
            cause = self._poison_error
            raise LoomModeError(cause.category if cause else ErrorCategory.TRANSPORT_ERROR,
                               "invocation permanently stopped: " +
                               (cause.message if cause else "unknown tool runtime poison") + "; no replay",
                               details=cause.details if cause else None)

    def dynamic_tools(self) -> list[dict[str, Any]]:
        # Future implementation targets remain authorized, but an absent file
        # is not yet a readable input. Fresh review after creation advertises it.
        dynamic_paths = self.stage_policy.development is not None
        read_schema = {"type": "string"} if dynamic_paths else {
            "type": "string", "enum": self.files.list_allowed()["files"]}
        write_enum = sorted(self.files.writable)
        test_enum = sorted(self.tests.specs)
        stage_enum = sorted(self.git.stageable)
        commit_enum = sorted(self.git.commit_messages)
        tools = [
            _tool("loommode_list_files", "List only the host-authorized files.", _object_schema({}, [])),
            _tool(
                "loommode_read_file",
                "Read one host-authorized UTF-8 file.",
                _object_schema({"path": read_schema}, ["path"]),
            ),
            _tool("loommode_git_status", "Read Git porcelain status and the current index lock state.", _object_schema({}, [])),
            _tool("loommode_git_diff", "Read the unstaged Git diff.", _object_schema({}, [])),
            _tool("loommode_git_cached_diff", "Read the staged Git diff.", _object_schema({}, [])),
            _tool("loommode_git_log_head", "Read the current commit hash and subject.", _object_schema({}, [])),
            _tool("loommode_git_remotes", "Read remote names and sanitized URLs.", _object_schema({}, [])),
        ]
        if dynamic_paths:
            tools = [tool for tool in tools if not tool["name"].startswith("loommode_git_")]
        if test_enum:
            tools.append(
                _tool(
                    "loommode_run_test",
                    "Run one host-defined test command by fixed ID.",
                    _object_schema({"test_id": {"type": "string", "enum": test_enum}}, ["test_id"]),
                )
            )
        # These definitions remain sticky for the app-server thread. The host profile
        # rejects them until the fresh-review context is irreversibly converted.
        if dynamic_paths and self.profile == ToolProfile.BOUNDED_DEVELOPMENT:
            tools.append(_tool("loommode_create_file", "Create an authorized new UTF-8 file and missing parent "
                               "directories. Never overwrites an existing file.",
                               _object_schema({"path": {"type": "string"}, "text": {"type": "string"}}, ["path", "text"])))
        if write_enum or (dynamic_paths and self.profile == ToolProfile.BOUNDED_DEVELOPMENT):
            tools.append(
                _tool(
                    "loommode_replace_file",
                    "Replace one exact occurrence in an authorized file; development profile required.",
                    _object_schema(
                        {
                            "path": {"type": "string"} if dynamic_paths else {"type": "string", "enum": write_enum},
                            "expected": {"type": "string", "minLength": 1, "maxLength": 128000},
                            "replacement": {"type": "string", "maxLength": 128000},
                        },
                        ["path", "expected", "replacement"],
                    ),
                )
            )
        if stage_enum:
            tools.append(
                _tool(
                    "loommode_git_stage",
                    "Stage only explicit host-authorized paths; development profile required.",
                    _object_schema(
                        {
                            "paths": {
                                "type": "array",
                                "items": {"type": "string", "enum": stage_enum},
                                "minItems": 1,
                                "uniqueItems": True,
                            }
                        },
                        ["paths"],
                    ),
                )
            )
        if commit_enum:
            tools.append(
                _tool(
                    "loommode_git_commit",
                    "Create one local commit using a host-authorized message; development profile required.",
                    _object_schema({"message": {"type": "string", "enum": commit_enum}}, ["message"]),
                )
            )
        return tools

    def audit_index(self) -> int:
        return self._audit_base + len(self.audit)

    def audit_since(self, index: int) -> tuple[ToolAudit, ...]:
        if index < self._audit_base:
            raise LoomModeError(ErrorCategory.CONFIG_ERROR, "tool audit receipt has already been retired")
        return tuple(self.audit[index - self._audit_base:])

    def retire_audit(self, keep: int = 64) -> None:
        with self._lock:
            count = max(0, len(self.audit) - keep)
            del self.audit[:count]
            self._audit_base += count

    def settle_task(self) -> None:
        """Only called after the Host checkpoint and State transition are durable."""
        with self._lock:
            self.suspend_mutations()
            self.task_binding = self.task_start_inventory = self._checkpoint_binding = None
            self.task_start_inventory_error = None
            self.test_results.clear()
            self.test_sources.clear()
            self.managed_writes.clear()
            self.last_commit_receipt = self.last_no_commit_evidence = None
            self.retire_audit()

    def handle_call(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._handle_call_locked(params)

    def _handle_call_locked(self, params: dict[str, Any]) -> dict[str, Any]:
        call_id = params.get("callId")
        request_id = params.get("_loommode_rpc_request_id")
        if len(self.audit) >= self.audit_limit:
            failure = LoomModeError(ErrorCategory.TRANSPORT_ERROR, "current tool audit limit exceeded; no further effects")
            if not self.poisoned:
                self._poison_error = failure.record
                self.audit.append(ToolAudit(tool=str(params.get("tool")), operation="AUDIT_OVERFLOW",
                    workspace=str(self.workspace), target="", started_at=_now(), ended_at=_now(),
                    result="error", exit_status=None, truncated=False,
                    error_category=ErrorCategory.TRANSPORT_ERROR.value, effect="not_started",
                    call_id=call_id, request_id=request_id))
            self.poisoned = True
            self.phase = ToolPhase.SUSPENDED
            raise failure
        tool_name = params.get("tool")
        arguments = params.get("arguments")
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            raise LoomModeError(ErrorCategory.TRANSPORT_ERROR, "invalid dynamic tool request")
        started = _now()
        target = self._target(tool_name, arguments)
        exit_status: int | None = None
        truncated = False
        dispatched = False
        try:
            check_execution_control()
            self.assert_usable()
            allowed = READ_ONLY_TOOLS if self.profile == ToolProfile.READ_ONLY_REVIEW else DEVELOPMENT_TOOLS
            if tool_name not in allowed:
                raise LoomModeError(
                    ErrorCategory.TOOL_PERMISSION_ERROR,
                    f"{tool_name} is denied by {self.profile.value}",
                )
            if tool_name in {"loommode_git_stage", "loommode_git_commit"} and self.phase != ToolPhase.COMMIT_AUTHORIZED:
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "Promoter acceptance commit gate is closed")
            if tool_name in {"loommode_replace_file", "loommode_create_file"} and self.phase != ToolPhase.IMPLEMENTATION:
                raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "implementation write phase is closed")
            for field, expected_type in _TOOL_ARGUMENT_TYPES.get(tool_name, {}).items():
                if not isinstance(arguments.get(field), expected_type):
                    raise ToolRequestRejected(ErrorCategory.TOOL_EXECUTION_ERROR,
                                              f"{field} is required and must be of type {expected_type.__name__}",
                                              retryable=True)
            dispatched = True
            output = self._dispatch(tool_name, arguments)
            if isinstance(output, dict):
                raw_exit = output.get("exit_code")
                exit_status = raw_exit if isinstance(raw_exit, int) else None
                truncated = bool(output.get("truncated", False) or output.get("diff_truncated", False))
                if output.get("timed_out"):
                    self.timeout_termination = output.get("termination")
                    raise LoomModeError(ErrorCategory.TOOL_TIMEOUT, "host test command timed out",
                                        details={"termination": self.timeout_termination})
            self.audit.append(
                ToolAudit(
                    tool=tool_name,
                    operation=tool_name.removeprefix("loommode_"),
                    workspace=str(self.workspace),
                    target=target,
                    started_at=started,
                    ended_at=_now(),
                    result="success",
                    exit_status=exit_status,
                    truncated=truncated,
                    error_category=None,
                    effect="completed",
                    call_id=call_id,
                    request_id=request_id,
                )
            )
            return {"success": True, "output": output}
        except BaseException as exc:
            record = error_record(exc)
            rejected = isinstance(exc, ToolRequestRejected)
            correctable = rejected and record.retryable
            if not dispatched or rejected:
                effect = "not_started"
            elif tool_name in _EFFECTFUL_TOOLS:
                effect = "unknown"
            else:
                effect = "read_failed"
            if effect == "unknown" or record.category == ErrorCategory.TOOL_TIMEOUT:
                if not self.poisoned:
                    self._poison_error = record
                self.poisoned = True
                self.phase = ToolPhase.SUSPENDED
            self.audit.append(
                ToolAudit(
                    tool=tool_name if tool_name in DEVELOPMENT_TOOLS else "unknown_tool",
                    operation=tool_name.removeprefix("loommode_") if tool_name in DEVELOPMENT_TOOLS else "unknown",
                    workspace=str(self.workspace),
                    target=target,
                    started_at=started,
                    ended_at=_now(),
                    result="denied" if record.category == ErrorCategory.TOOL_PERMISSION_ERROR else "error",
                    exit_status=exit_status,
                    truncated=truncated,
                    error_category=record.category.value,
                    effect=effect,
                    correctable=correctable,
                    reason=record.message if correctable else None,
                    call_id=call_id,
                    request_id=request_id,
                )
            )
            return {"success": False, "output": {"error": record.as_dict(), "effect": effect}}

    def _target(self, tool_name: str, arguments: dict[str, Any]) -> str | None:
        if tool_name == "loommode_run_test":
            test_id = arguments.get("test_id")
            return test_id if isinstance(test_id, str) and test_id in self.tests.specs else None
        if tool_name == "loommode_git_commit" and isinstance(arguments.get("message"), str):
            return "authorized-commit-message"
        if tool_name == "loommode_git_stage" and isinstance(arguments.get("paths"), list):
            paths, allowed = arguments["paths"], self.git.stageable
        elif tool_name in {"loommode_read_file", "loommode_replace_file", "loommode_create_file"}:
            path = arguments.get("path")
            try:
                path = project_path(path) if self.policy.development is not None else normalize_relative(path)
            except ToolRequestRejected:
                return None
            return path if self.files.permits(path, write=tool_name != "loommode_read_file") else None
        else:
            return None
        targets = []
        for path in paths:
            try:
                path = normalize_relative(path)
            except ToolRequestRejected:
                continue
            if path in allowed:
                targets.append(path)
        return ",".join(targets) or None

    def _dispatch(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.policy.development is not None and self.profile == ToolProfile.BOUNDED_DEVELOPMENT and (
                tool_name in _EFFECTFUL_TOOLS and self.task_binding is None):
            raise reject("managed effects require the current accepted Task binding")
        if self.policy.required_test_ids == () and tool_name in DEVELOPMENT_TOOLS - READ_ONLY_TOOLS:
            raise ToolRequestRejected(ErrorCategory.TOOL_PERMISSION_ERROR, "zero-test Task only permits Host no-change checkpoint")
        if tool_name in {"loommode_git_stage", "loommode_git_commit"} and self.policy.allow_no_dev_change:
            # Optional Tasks cannot turn an existing/unknown user diff into a
            # Task commit by selecting the changed-worktree checkpoint branch.
            self.require_clean_start()
        if tool_name == "loommode_list_files":
            return self.files.list_allowed()
        if tool_name == "loommode_read_file":
            return self.files.read_text(arguments["path"])
        if self.policy.development is not None and tool_name in {
            "loommode_git_status", "loommode_git_diff", "loommode_git_cached_diff",
            "loommode_git_log_head", "loommode_git_remotes"}:
            raise reject("repository-wide Git tools are unavailable under the directory grant")
        if tool_name in {"loommode_replace_file", "loommode_create_file"}:
            output = (self.files.create_text(arguments["path"], arguments["text"])
                      if tool_name == "loommode_create_file" else
                      asdict(self.files.replace_text(arguments["path"], arguments["expected"],
                                                    arguments["replacement"])))
            if output.get("preserved_preimage") is None:
                output.pop("preserved_preimage", None)
            if self.policy.development is not None:
                self.managed_writes[output["path"]] = output["after_sha256"]
            return output
        if tool_name == "loommode_run_test":
            test_id = arguments["test_id"]
            before, after, inventory_error = None, None, None
            source = self.fixed_test_sources() if self.policy.required_test_ids is not None else None
            if self.policy.allow_no_dev_change:
                try:
                    before = self.git.inventory()
                except LoomModeError as exc:
                    inventory_error = str(exc)
            if self.policy.project_tests is not None:
                spec = self.tests.specs.get(test_id)
                if spec is None:
                    raise reject("test id is not authorized")
                output = self.policy.project_tests.run(spec, self.files, source).as_dict()
            else:
                output = (self.tests.run(test_id, require_cleanup=True) if source is not None
                          else self.tests.run(test_id)).as_dict()
            if source is not None:
                self.test_sources[test_id] = (source, self.fixed_test_sources())
            if self.policy.allow_no_dev_change:
                try:
                    after = self.git.inventory()
                except LoomModeError as exc:
                    inventory_error = str(exc)
            self.test_results[test_id] = {"result": copy.deepcopy(output), "inventory_before": before,
                                         "inventory_after": after, "inventory_error": inventory_error}
            return output
        if tool_name == "loommode_git_status":
            return {**self.git.status().as_dict(), "index_lock": self.git.index_lock_state(), "observed_at": _now()}
        if tool_name == "loommode_git_diff":
            return self.git.diff(cached=False).as_dict()
        if tool_name == "loommode_git_cached_diff":
            return self.git.diff(cached=True).as_dict()
        if tool_name == "loommode_git_stage":
            return self.git.stage(arguments["paths"])
        if tool_name == "loommode_git_commit":
            receipt = self.git.commit(arguments["message"]).as_dict()
            self.last_commit_receipt = receipt
            self.phase = ToolPhase.SUSPENDED
            return receipt
        if tool_name == "loommode_git_log_head":
            return self.git.log_head().as_dict()
        if tool_name == "loommode_git_remotes":
            return {"remotes": self.git.remotes()}
        raise LoomModeError(ErrorCategory.TOOL_PERMISSION_ERROR, "unknown tool is denied")
