from __future__ import annotations

from enum import StrEnum


class ProjectStatus(StrEnum):
    DRAFT = "draft"
    PLANNING = "planning"
    READY = "ready"
    RUNNING = "running"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_PROJECT_STATUSES = {
    ProjectStatus.COMPLETED,
    ProjectStatus.FAILED,
    ProjectStatus.CANCELLED,
}


class PhaseStatus(StrEnum):
    PLANNED = "planned"
    READY = "ready"
    RUNNING = "running"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"


class ModuleState(StrEnum):
    PLANNED = "planned"
    PROMPT_REQUESTED = "prompt_requested"
    PROMPT_READY = "prompt_ready"
    EXECUTING = "executing"
    SUBMISSION_RECEIVED = "submission_received"
    REVIEW_NEEDED = "review_needed"
    CHANGES_NEEDED = "changes_needed"
    FIX_PROMPT_READY = "fix_prompt_ready"
    REVISING = "revising"
    APPROVED = "approved"
    BLOCKED = "blocked"
    COMPLETED = "completed"


class ReviewDecision(StrEnum):
    APPROVED = "approved"
    CHANGES_NEEDED = "changes_needed"
    BLOCKED = "blocked"


class PlanStatus(StrEnum):
    DRAFT = "draft"
    GENERATING = "generating"
    VALIDATION_NEEDED = "validation_needed"
    READY_FOR_APPROVAL = "ready_for_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class ExecutionStatus(StrEnum):
    IDLE = "idle"
    INITIALIZING = "initializing"
    RUNNING = "running"
    WAITING_FOR_PROMPT = "waiting_for_prompt"
    WAITING_FOR_AGENT = "waiting_for_agent"
    WAITING_FOR_SUBMISSION = "waiting_for_submission"
    WAITING_FOR_REVIEW = "waiting_for_review"
    WAITING_FOR_CORRECTION = "waiting_for_correction"
    PAUSED = "paused"
    BLOCKED = "blocked"
    FAILED = "failed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class SchedulerStatus(StrEnum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    THROTTLED = "throttled"
    PAUSED = "paused"
    RECOVERING = "recovering"
    FAILED = "failed"


VALID_SCHEDULER_TRANSITIONS: dict[SchedulerStatus, frozenset[SchedulerStatus]] = {
    SchedulerStatus.STOPPED: frozenset({SchedulerStatus.STARTING, SchedulerStatus.RECOVERING}),
    SchedulerStatus.STARTING: frozenset({SchedulerStatus.RUNNING, SchedulerStatus.THROTTLED, SchedulerStatus.PAUSED, SchedulerStatus.FAILED, SchedulerStatus.STOPPED}),
    SchedulerStatus.RUNNING: frozenset({SchedulerStatus.THROTTLED, SchedulerStatus.PAUSED, SchedulerStatus.RECOVERING, SchedulerStatus.FAILED, SchedulerStatus.STOPPED}),
    SchedulerStatus.THROTTLED: frozenset({SchedulerStatus.RUNNING, SchedulerStatus.PAUSED, SchedulerStatus.RECOVERING, SchedulerStatus.FAILED, SchedulerStatus.STOPPED}),
    SchedulerStatus.PAUSED: frozenset({SchedulerStatus.RUNNING, SchedulerStatus.RECOVERING, SchedulerStatus.STOPPED}),
    SchedulerStatus.RECOVERING: frozenset({SchedulerStatus.RUNNING, SchedulerStatus.THROTTLED, SchedulerStatus.PAUSED, SchedulerStatus.FAILED, SchedulerStatus.STOPPED}),
    SchedulerStatus.FAILED: frozenset({SchedulerStatus.STARTING, SchedulerStatus.RECOVERING, SchedulerStatus.STOPPED}),
}


VALID_EXECUTION_TRANSITIONS: dict[ExecutionStatus, frozenset[ExecutionStatus]] = {
    ExecutionStatus.IDLE: frozenset({ExecutionStatus.INITIALIZING, ExecutionStatus.CANCELLED}),
    ExecutionStatus.INITIALIZING: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.WAITING_FOR_PROMPT,
            ExecutionStatus.PAUSED,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.RUNNING: frozenset(
        {
            ExecutionStatus.WAITING_FOR_PROMPT,
            ExecutionStatus.WAITING_FOR_AGENT,
            ExecutionStatus.WAITING_FOR_SUBMISSION,
            ExecutionStatus.WAITING_FOR_REVIEW,
            ExecutionStatus.WAITING_FOR_CORRECTION,
            ExecutionStatus.PAUSED,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.FAILED,
            ExecutionStatus.COMPLETED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.WAITING_FOR_PROMPT: frozenset(
        {
            ExecutionStatus.WAITING_FOR_AGENT,
            ExecutionStatus.RUNNING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.WAITING_FOR_AGENT: frozenset(
        {
            ExecutionStatus.WAITING_FOR_SUBMISSION,
            ExecutionStatus.RUNNING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.WAITING_FOR_SUBMISSION: frozenset(
        {
            ExecutionStatus.WAITING_FOR_REVIEW,
            ExecutionStatus.RUNNING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.WAITING_FOR_REVIEW: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.WAITING_FOR_PROMPT,
            ExecutionStatus.WAITING_FOR_CORRECTION,
            ExecutionStatus.PAUSED,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.FAILED,
            ExecutionStatus.COMPLETED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.WAITING_FOR_CORRECTION: frozenset(
        {
            ExecutionStatus.WAITING_FOR_AGENT,
            ExecutionStatus.WAITING_FOR_SUBMISSION,
            ExecutionStatus.RUNNING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.PAUSED: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.WAITING_FOR_PROMPT,
            ExecutionStatus.WAITING_FOR_AGENT,
            ExecutionStatus.WAITING_FOR_SUBMISSION,
            ExecutionStatus.WAITING_FOR_REVIEW,
            ExecutionStatus.WAITING_FOR_CORRECTION,
            ExecutionStatus.BLOCKED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.BLOCKED: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.WAITING_FOR_PROMPT,
            ExecutionStatus.WAITING_FOR_CORRECTION,
            ExecutionStatus.PAUSED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
        }
    ),
    ExecutionStatus.FAILED: frozenset({ExecutionStatus.INITIALIZING, ExecutionStatus.RUNNING, ExecutionStatus.CANCELLED}),
    ExecutionStatus.COMPLETED: frozenset(),
    ExecutionStatus.CANCELLED: frozenset(),
}


VALID_PLAN_TRANSITIONS: dict[PlanStatus, frozenset[PlanStatus]] = {
    PlanStatus.DRAFT: frozenset(
        {
            PlanStatus.GENERATING,
            PlanStatus.VALIDATION_NEEDED,
            PlanStatus.READY_FOR_APPROVAL,
            PlanStatus.REJECTED,
        }
    ),
    PlanStatus.GENERATING: frozenset(
        {
            PlanStatus.DRAFT,
            PlanStatus.VALIDATION_NEEDED,
            PlanStatus.REJECTED,
        }
    ),
    PlanStatus.VALIDATION_NEEDED: frozenset(
        {
            PlanStatus.DRAFT,
            PlanStatus.READY_FOR_APPROVAL,
            PlanStatus.REJECTED,
        }
    ),
    PlanStatus.READY_FOR_APPROVAL: frozenset(
        {
            PlanStatus.DRAFT,
            PlanStatus.VALIDATION_NEEDED,
            PlanStatus.APPROVED,
            PlanStatus.REJECTED,
        }
    ),
    PlanStatus.APPROVED: frozenset({PlanStatus.SUPERSEDED}),
    PlanStatus.REJECTED: frozenset({PlanStatus.DRAFT, PlanStatus.VALIDATION_NEEDED}),
    PlanStatus.SUPERSEDED: frozenset(),
}


# States indicating a module is actively in-flight (blocks starting another module).
ACTIVE_IN_FLIGHT_MODULE_STATES: frozenset[ModuleState] = frozenset(
    {
        ModuleState.PROMPT_REQUESTED,
        ModuleState.PROMPT_READY,
        ModuleState.EXECUTING,
        ModuleState.SUBMISSION_RECEIVED,
        ModuleState.REVIEW_NEEDED,
        ModuleState.CHANGES_NEEDED,
        ModuleState.FIX_PROMPT_READY,
        ModuleState.REVISING,
        ModuleState.APPROVED,
    }
)

# States that require changes or review before any next module may begin.
REVIEW_OR_CORRECTION_STATES: frozenset[ModuleState] = frozenset(
    {
        ModuleState.SUBMISSION_RECEIVED,
        ModuleState.REVIEW_NEEDED,
        ModuleState.CHANGES_NEEDED,
        ModuleState.FIX_PROMPT_READY,
        ModuleState.REVISING,
    }
)

VALID_MODULE_TRANSITIONS: dict[ModuleState, frozenset[ModuleState]] = {
    ModuleState.PLANNED: frozenset(
        {
            ModuleState.PROMPT_REQUESTED,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.PROMPT_REQUESTED: frozenset(
        {
            ModuleState.PROMPT_READY,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.PROMPT_READY: frozenset(
        {
            ModuleState.EXECUTING,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.EXECUTING: frozenset(
        {
            ModuleState.SUBMISSION_RECEIVED,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.SUBMISSION_RECEIVED: frozenset(
        {
            ModuleState.REVIEW_NEEDED,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.REVIEW_NEEDED: frozenset(
        {
            ModuleState.APPROVED,
            ModuleState.CHANGES_NEEDED,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.CHANGES_NEEDED: frozenset(
        {
            ModuleState.FIX_PROMPT_READY,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.FIX_PROMPT_READY: frozenset(
        {
            ModuleState.REVISING,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.REVISING: frozenset(
        {
            ModuleState.SUBMISSION_RECEIVED,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.APPROVED: frozenset(
        {
            ModuleState.COMPLETED,
            ModuleState.BLOCKED,
        }
    ),
    ModuleState.BLOCKED: frozenset(
        {
            ModuleState.PLANNED,
            ModuleState.PROMPT_REQUESTED,
            ModuleState.PROMPT_READY,
            ModuleState.FIX_PROMPT_READY,
        }
    ),
    ModuleState.COMPLETED: frozenset(),
}

VALID_PHASE_TRANSITIONS: dict[PhaseStatus, frozenset[PhaseStatus]] = {
    PhaseStatus.PLANNED: frozenset({PhaseStatus.READY, PhaseStatus.RUNNING, PhaseStatus.BLOCKED, PhaseStatus.FAILED}),
    PhaseStatus.READY: frozenset({PhaseStatus.RUNNING, PhaseStatus.BLOCKED, PhaseStatus.FAILED}),
    PhaseStatus.RUNNING: frozenset({PhaseStatus.BLOCKED, PhaseStatus.COMPLETED, PhaseStatus.FAILED}),
    PhaseStatus.BLOCKED: frozenset({PhaseStatus.PLANNED, PhaseStatus.READY, PhaseStatus.RUNNING, PhaseStatus.FAILED}),
    PhaseStatus.COMPLETED: frozenset(),
    PhaseStatus.FAILED: frozenset({PhaseStatus.PLANNED, PhaseStatus.READY}),
}


class StateTransitionError(ValueError):
    """Raised when a requested state transition or precondition is invalid."""

    def __init__(self, message: str, from_state: str, to_state: str) -> None:
        super().__init__(message)
        self.from_state = from_state
        self.to_state = to_state


def parse_module_state(value: str) -> ModuleState:
    try:
        return ModuleState(value)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown module state '{value}'.", value, value) from exc


def parse_phase_status(value: str) -> PhaseStatus:
    try:
        return PhaseStatus(value)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown phase status '{value}'.", value, value) from exc


def validate_module_transition(from_state: str, to_state: str) -> tuple[ModuleState, ModuleState]:
    """Validate that moving from `from_state` to `to_state` is permitted by the state machine."""
    src = parse_module_state(from_state)
    dst = parse_module_state(to_state)
    allowed = VALID_MODULE_TRANSITIONS[src]
    if dst not in allowed:
        allowed_list = ", ".join(sorted(s.value for s in allowed)) or "none (terminal)"
        raise StateTransitionError(
            f"Invalid module transition '{src.value}' -> '{dst.value}'. Allowed from '{src.value}': {allowed_list}.",
            src.value,
            dst.value,
        )
    return src, dst


def validate_phase_transition(from_status: str, to_status: str) -> tuple[PhaseStatus, PhaseStatus]:
    """Validate that moving a phase from `from_status` to `to_status` is permitted."""
    src = parse_phase_status(from_status)
    dst = parse_phase_status(to_status)
    allowed = VALID_PHASE_TRANSITIONS[src]
    if dst not in allowed:
        allowed_list = ", ".join(sorted(s.value for s in allowed)) or "none (terminal)"
        raise StateTransitionError(
            f"Invalid phase transition '{src.value}' -> '{dst.value}'. Allowed from '{src.value}': {allowed_list}.",
            src.value,
            dst.value,
        )
    return src, dst


def validate_plan_transition(from_status: str, to_status: str) -> tuple[PlanStatus, PlanStatus]:
    """Validate that moving a plan from `from_status` to `to_status` is permitted."""
    try:
        src = PlanStatus(from_status)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown plan status '{from_status}'.", from_status, to_status) from exc
    try:
        dst = PlanStatus(to_status)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown plan status '{to_status}'.", from_status, to_status) from exc
    allowed = VALID_PLAN_TRANSITIONS[src]
    if dst not in allowed:
        allowed_list = ", ".join(sorted(s.value for s in allowed)) or "none (terminal)"
        raise StateTransitionError(
            f"Invalid plan transition '{src.value}' -> '{dst.value}'. Allowed from '{src.value}': {allowed_list}.",
            src.value,
            dst.value,
        )
    return src, dst


def validate_execution_transition(from_status: str, to_status: str) -> tuple[ExecutionStatus, ExecutionStatus]:
    """Validate that moving a project execution session from `from_status` to `to_status` is permitted."""
    try:
        src = ExecutionStatus(from_status)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown execution status '{from_status}'.", from_status, to_status) from exc
    try:
        dst = ExecutionStatus(to_status)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown execution status '{to_status}'.", from_status, to_status) from exc
    allowed = VALID_EXECUTION_TRANSITIONS[src]
    if dst not in allowed:
        allowed_list = ", ".join(sorted(s.value for s in allowed)) or "none (terminal)"
        raise StateTransitionError(
            f"Invalid execution transition '{src.value}' -> '{dst.value}'. Allowed from '{src.value}': {allowed_list}.",
            src.value,
            dst.value,
        )
    return src, dst


def validate_scheduler_transition(from_status: str, to_status: str) -> tuple[SchedulerStatus, SchedulerStatus]:
    """Validate that moving the global scheduler from `from_status` to `to_status` is permitted."""
    try:
        src = SchedulerStatus(from_status)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown scheduler status '{from_status}'.", from_status, to_status) from exc
    try:
        dst = SchedulerStatus(to_status)
    except ValueError as exc:
        raise StateTransitionError(f"Unknown scheduler status '{to_status}'.", from_status, to_status) from exc
    allowed = VALID_SCHEDULER_TRANSITIONS[src]
    if dst not in allowed:
        allowed_list = ", ".join(sorted(s.value for s in allowed)) or "none (terminal)"
        raise StateTransitionError(
            f"Invalid scheduler transition '{src.value}' -> '{dst.value}'. Allowed from '{src.value}': {allowed_list}.",
            src.value,
            dst.value,
        )
    return src, dst
