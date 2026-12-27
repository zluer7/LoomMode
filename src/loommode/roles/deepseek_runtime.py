"""DeepSeek chat with LoomMode-owned contexts, bounded tools and checkpoints."""

from __future__ import annotations

import hashlib
import json
import time
from uuid import uuid4

from loommode.codex.adapter import AdapterConfig, AdapterTurnResult, ContextHandle, ThinCodexAdapter, _serialized
from loommode.codex.errors import ErrorCategory, ErrorRecord, LoomModeError
from loommode.roles.api_review import _usage, deepseek_request
from loommode.workflow.transitions import Node
from loommode.roles.runtime import RuntimeReply, RuntimeRequest
from loommode.host.dispatch_accounting import DispatchAccounting
from loommode.tools.filesystem import WorkspaceGuard
from loommode.tools.runtime import BoundedToolRuntime, ToolProfile
from loommode.tools.task_proof import HostTaskProof
from loommode.workflow.errors import WorkflowError
from loommode.workflow.state import unique_json_object

MODELS = frozenset({"deepseek-flash", "deepseek-v4-pro"})


class DeepSeekTransport(DispatchAccounting):
    """Direct HTTPS transport. Remote turns own no local process or session."""

    binary_info = process = _transport_failure = None
    _active_turn = _callback_resource_unknown = False
    _callback_threads = ()

    def __init__(self, workspace, ledger, lease):
        self.cwd = workspace
        self.directory = ledger
        self.directory.mkdir()
        self.lease = lease
        self.stop_guard = lambda: False
        self.check_authority = None
        self.close_receipt = None
        self._credential = None

    def assert_usable(self):
        if self.close_receipt:
            raise WorkflowError("DeepSeek transport is closed")

    def assert_dispatch(self):
        self.assert_usable()
        if self.stop_guard() or not self.lease.held or self.lease.owner is None:
            raise WorkflowError("API dispatch requires an active Writer and an unfenced Host")
        if self.check_authority is not None:
            self.check_authority()

    def transport_metadata(self):
        return {"interface": "DeepSeek Chat Completions HTTPS", "child_process": False}

    def cancel_active(self, generation=None):
        # The Host stop fence prevents the next request or tool. A sent HTTPS
        # request must reach a terminal outcome before the Worker can join.
        return False

    def release_thread(self, context, *, timeout):
        return {"released": True, "new_unload": False, "proof": "LOCAL_CONTEXT_RETIRED"}

    def close(self):
        self._credential = None
        self.close_receipt = {"released": True, "pid": None, "proof": "NO_OWNED_PROVIDER_PROCESS"}

    def record(self, row):
        self.append('provider', row['request_id'], **row)

    def completion(self, payload, identity, timeout):
        self.assert_dispatch()
        key = self._credential
        if key is None:
            raise WorkflowError("DeepSeek credential unavailable")
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.record({"event": "DISPATCH", **identity, "request_sha256": hashlib.sha256(raw).hexdigest()})
        started = time.monotonic()
        try:
            status, body = deepseek_request(raw, key, timeout, 2 * 1024 * 1024)
            if status != 200:
                self.record({"event": "HTTP_ERROR", **identity, "status": status})
                raise LoomModeError(ErrorCategory.MODEL_ERROR, f"DeepSeek HTTP {status}")
            obj = json.loads(body, object_pairs_hook=unique_json_object)
            if obj["model"] != payload["model"]:
                raise ValueError("provider returned a different model")
            usage = _usage(obj["usage"])
            provider_id = obj["id"]
            choice, = obj["choices"]
            if not isinstance(provider_id, str) or not provider_id or len(provider_id) > 128:
                raise ValueError("missing provider response identity")
            reason, message = choice["finish_reason"], choice["message"]
            if reason not in {"stop", "tool_calls", "length", "content_filter", "insufficient_system_resource"}:
                raise ValueError("unknown terminal state")
        except LoomModeError:
            raise
        except Exception:
            self.record({"event": "UNVERIFIED", **identity})
            raise LoomModeError(ErrorCategory.TRANSPORT_ERROR, "DeepSeek response or transport unverified") from None
        receipt = {"response_id": provider_id, "model": obj["model"], "usage": usage,
                   "finish_reason": reason, "elapsed_ms": int((time.monotonic() - started) * 1000)}
        self.record({"event": "RESPONSE", **identity, **receipt})
        return message, receipt


class DeepSeekAdapter(ThinCodexAdapter):
    """Use the existing local authority, with provider calls owned by the Runtime."""

    uses_child_process = False
    runtime_backend = "deepseek_chat"

    def __init__(self, workspace, registry, ledger, lease, models, credential_path):
        transport = DeepSeekTransport(workspace, ledger, lease)
        super().__init__(client=transport, workspace_guard=WorkspaceGuard((workspace,)), registry=registry,
                         config=AdapterConfig(host_bounded_development=True))
        self._credential_path = credential_path
        self._models = {model: {"none"} for model in models}

    @_serialized
    def connect(self):
        self.client.assert_dispatch()
        location = self._credential_path
        try:
            from loommode.host.bootstrap import _regular
            with _regular(location).open("rb") as stream:
                key = stream.read(1025).decode("utf-8-sig").strip()
            if not location or len(key) > 1024 or not key.startswith("sk-") or any(ch.isspace() for ch in key):
                raise ValueError("invalid key")
        except (OSError, ValueError):
            raise WorkflowError("DeepSeek credential file unavailable or invalid") from None
        self.client._credential = key
        self._connected = True

    def runtime_metadata(self):
        return {"interface": "DeepSeek Chat Completions HTTPS", "provider": "deepseek",
                "runtime": self.runtime_backend, "builtin_shell_enabled": False, "codex_version": None}

    @_serialized
    def start_context(self, *, workspace, model, reasoning_effort, purpose, tool_policy,
                      activity_metadata=None, ephemeral=False, task_policy=None, task_binding=None):
        self.preflight_context(workspace=workspace, model=model, reasoning_effort=reasoning_effort,
                               purpose=purpose, tool_policy=tool_policy, task_binding=task_binding)
        runtime = BoundedToolRuntime(tool_policy)
        if task_policy is not None:
            task_policy.preflight(bound=tool_policy)
            runtime.configure_task(task_policy, task_binding=task_binding)
        thread = "ds-" + uuid4().hex
        with self._metadata_lock:
            self.registry.create(thread_id=thread, purpose=purpose, workspace=workspace.resolve(),
                                 model=model, reasoning_effort=reasoning_effort, tool_profile=tool_policy.profile.value,
                                 codex_version="N/A (DeepSeek HTTPS)", activity_metadata=activity_metadata, owner_id=self.owner_id)
            self._runtimes[thread] = runtime
            self._owned.add(thread)
        return ContextHandle(thread, model, reasoning_effort, purpose.value, tool_policy.profile.value, self.runtime_metadata())

    @_serialized
    def resume_context(self, *, thread_id, workspace, tool_profile):
        runtime = self._runtime(thread_id)
        record = self.registry.get(thread_id)
        if str(workspace.resolve()) != record.workspace or tool_profile != runtime.profile:
            raise WorkflowError("DeepSeek context workspace or profile changed")
        runtime.policy.preflight()
        return ContextHandle(thread_id, record.model, record.reasoning_effort, record.purpose.value,
                             record.tool_profile, self.runtime_metadata())

    def task_proof(self, thread_id):
        return HostTaskProof(self._runtime(thread_id), context_ref=thread_id, backend=self.runtime_backend)

    def run_turn(self, *, result_validator, request=None, **arguments):
        if request is None:
            context = self.registry.get(arguments['thread_id'])
            request = RuntimeRequest(None, (context.activity_metadata or {}).get('stage'),
                                     None, 'Decision', arguments)
        else:
            request = RuntimeRequest(request.node, request.stage_id, request.task_id, request.role, arguments)
        self.last_safe_observation = None
        self.last_provider_evidence = None
        reply = self.execute(request, result_validator)
        self.last_safe_observation = reply.observation
        self.last_provider_evidence = reply.provider_evidence
        return reply.turn

    @_serialized
    def execute(self, request, validator):
        args = request.arguments
        thread = args["thread_id"]
        runtime = self._runtime(thread)
        record = self.registry.get(thread)
        if (record.model != args["model"] or record.reasoning_effort != args["reasoning_effort"]
                or record.tool_profile != args["tool_profile"].value):
            raise WorkflowError("DeepSeek turn differs from its owned context profile")
        if self._active_context:
            raise WorkflowError("DeepSeek already owns an active turn")
        turn = "ds-turn-" + uuid4().hex
        start, audit_index = time.monotonic(), runtime.audit_index()
        self._active_context = thread
        try:
            final, responses = self._conversation(request, runtime, turn)
            runtime.assert_usable()
            self.client.assert_dispatch()
            observation = {"terminal_status": "completed", "thread_correlated": True,
                           "turn_correlated": True, "final_present": bool(final),
                           "final_length": len(final), "final_sha256": hashlib.sha256(final.encode()).hexdigest()}
            try:
                result = validator(final)
                error = None
            except (WorkflowError, ValueError):
                result = None
                error = ErrorRecord(ErrorCategory.STRUCTURED_OUTPUT_ERROR, "DeepSeek result rejected by activity schema")
            observation["schema_verdict"] = "PASS" if error is None else "FAIL"
            receipt = AdapterTurnResult(error is None, thread, turn, "completed", result, runtime.audit_since(audit_index),
                                        (), int((time.monotonic() - start) * 1000), error, ("deepseek/chat/completions",))
            return RuntimeReply(receipt, observation, {"provider": "deepseek", "runtime": self.runtime_backend,
                                                        "responses": responses})
        except LoomModeError as problem:
            if problem.record.category in {ErrorCategory.TRANSPORT_ERROR, ErrorCategory.PROCESS_ERROR,
                                            ErrorCategory.DEADLINE_EXCEEDED}:
                self._degraded = 'API operation is unverified; no automatic replay'
            receipt = AdapterTurnResult(False, thread, turn, 'failed', None, runtime.audit_since(audit_index),
                                        (), int((time.monotonic() - start) * 1000), problem.record,
                                        ('deepseek/chat/completions',))
            return RuntimeReply(receipt, {'terminal_status': 'unknown', 'thread_correlated': True,
                                           'turn_correlated': False})
        finally:
            self._active_context = None

    def _conversation(self, request, runtime, turn):
        args = request.arguments
        instruction = (
            "Return one JSON object matching the schema in the supplied material. "
            "Use only advertised tools, keep actual tool facts, and do not invent results.")
        messages = [{"role": "system", "content": instruction},
                    {"role": "user", "content": args["prompt"]}]
        tools = []
        for definition in runtime.dynamic_tools():
            name = definition["name"]
            if self._allows_dynamic_tool(name) and not (name == "loommode_replace_file" and
                                                       runtime.profile == ToolProfile.READ_ONLY_REVIEW):
                tools.append({"type": "function", "function": {"name": name, "description": definition["description"],
                                                              "parameters": definition["inputSchema"]}})
        names = {item["function"]["name"] for item in tools}
        response_chain, seen_calls = [], set()
        report_only = (self.registry.get(args["thread_id"]).activity_metadata or {}).get("purpose") == "REPORT_CORRECTION"
        if report_only or not isinstance(request.node, Node):
            names.clear()
            tools.clear()
        started = time.monotonic()
        deadline = args.get("deadline_seconds")
        while True:
            timeout = self.config.rpc_timeout_seconds
            if deadline is not None:
                timeout = min(timeout, deadline - (time.monotonic() - started))
                if timeout <= 0:
                    raise LoomModeError(ErrorCategory.DEADLINE_EXCEEDED, "API turn deadline reached")
            packet = {"model": args["model"], "thinking": {"type": "disabled"}, "messages": messages,
                      "response_format": {"type": "json_object"}, "max_tokens": 8192}
            if tools:
                packet["tools"] = tools
            identity = {"request_id": uuid4().hex, "turn": turn, "context": args["thread_id"],
                        "stage": request.stage_id, "task": request.task_id,
                        "role": (self.registry.get(args["thread_id"]).activity_metadata or {}).get("role", request.role),
                        "activity": str(request.node), "model": args["model"]}
            message, receipt = self.client.completion(packet, identity, timeout)
            response_chain.append(receipt)
            calls = message.get("tool_calls")
            reason = receipt["finish_reason"]
            if not calls:
                final = message.get("content")
                if reason not in {"stop", "length"} or not isinstance(final, str):
                    raise WorkflowError("DeepSeek turn has no completed final result")
                return final if reason == "stop" else "", response_chain
            if reason != "tool_calls" or not isinstance(calls, list):
                raise WorkflowError("DeepSeek returned inconsistent tool call framing")
            messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
            for call in calls:
                call_id = call["id"]
                if call["type"] != "function" or not isinstance(call_id, str) or not call_id or call_id in seen_calls:
                    raise WorkflowError("invalid or duplicate DeepSeek tool call identity")
                seen_calls.add(call_id)
                function = call["function"]
                try:
                    arguments = json.loads(function["arguments"], object_pairs_hook=unique_json_object)
                except (TypeError, ValueError):
                    arguments = None
                self.client.assert_dispatch()
                if function["name"] in names and isinstance(arguments, dict):
                    result = runtime.handle_call({"tool": function["name"], "arguments": arguments,
                                                  "callId": call_id, "_loommode_rpc_request_id": identity["request_id"]})
                else:
                    result = {"success": False, "effects": "NOT_APPLIED",
                              "error": "Tool is not advertised or arguments do not form an object"}
                runtime.assert_usable()
                if function["name"] == "loommode_run_test":
                    output = result.get("output", {})
                    termination = output.get("termination") or runtime.timeout_termination
                    if termination and termination.get("unknown_side_effect", True):
                        self.client._callback_resource_unknown = True
                self.client.record({"event": "TOOL", **identity, "tool": function["name"],
                                    "success": result["success"],
                                    "effects": result.get("effects") or result.get("output", {}).get("effects")})
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": json.dumps(result, ensure_ascii=False)})
