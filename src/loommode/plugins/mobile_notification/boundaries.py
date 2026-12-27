"""Translate verified, joined Host boundaries into optional mobile events."""
from .sender import Job, Sender
from .settings import Store


class Observer:
    def __init__(self, project, workspace, run):
        self.store = Store(project, workspace)
        self.identity = (project, run)
        self._preferences = None
        self._sender = None

    def refresh(self):
        self._preferences = None
        settings = self.store.preferences()
        if not settings.events or not self.store.ready(settings):
            return
        if self._sender is None:
            self._sender = Sender()
        self._preferences = settings

    def close(self):
        self._preferences = None
        if self._sender is not None:
            self._sender.close()

    def _offer(self, kind, stage, task, ref):
        settings = self._preferences
        if settings is not None and ref:
            key = (*self.identity, kind, stage, task, ref)
            self._sender.offer(Job(self.store, settings, kind, key))

    def joined(self, state, result, before_node, owner_events):
        stage, task, node = state.stage_id, state.task_id, state.current_node
        if result.get("steps") == 1 and state.last_completed_activity == "TASK_COMPLETE" and state.acceptance_ref:
            self._offer("task_completed", stage, task, state.task_checkpoint_refs.get(task))
        if (before_node == "OWNER_SUMMARY" and state.last_completed_activity == "OWNER_SUMMARY"
                and state.machine_close_ready and state.stage_acceptance_ref and state.stage_knowledge_ref
                and state.artifact_refs.get("STAGE_RECORD")):
            self._offer("stage_completed", stage, None, state.stage_closeout_ref)
        if node == before_node:
            return
        facts = result.get("facts", {})
        gate = facts.get("gate", {})
        notice = facts.get("owner_notice") or {}
        last = state.last_result or {}
        if last.get("owner_stop_ref"):
            return
        asks_owner = node == "HUMAN_GATE" or (node == "HUMAN_BLOCK" and (
            last.get("action") == "OWNER_REQUIRED"
            or notice.get("verification") == "VERIFIED" and notice.get("kind") == "HARD_GATE"))
        if asks_owner and owner_events and gate.get("available_events"):
            self._offer("owner_decision", stage, task,
                        notice.get("reference") or state.stage_closeout_ref or last.get("result_ref"))
        elif node in {"HUMAN_BLOCK", "RECOVERY_REQUIRED", "FAILED"}:
            ref = facts.get("source", {}).get("state_sha256")
            self._offer("blocked", stage, task, state.mediation_result_ref or ref)

    def failed(self, state, operation_id):
        self._offer("blocked", state.stage_id, state.task_id, operation_id)

    def delegation(self, status, before_status, request_id, state):
        if status != before_status and status in {"TASK_COMPLETED", "STAGE_COMPLETED", "SCOPE_COMPLETED"}:
            self._offer("delegation_completed", state.stage_id, None, request_id)
