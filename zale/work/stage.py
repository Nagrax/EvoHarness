"""Pure task stage projection shared by CLI, channels and panel."""

# Stage names preserve distinctions that determine the panel bucket or reason.
_STAGES = {
    "needs_confirmation": ("person/answer", "awaiting_clarification"),
    "open": ("idle", "ready_to_execute"),
    "ready": ("idle", "ready_to_execute"),
    "queued": ("working/queued", "run_queued"),
    "running": ("working", "executing"),
    "verifying": ("working", "verifying"),
    "rework": ("working", "rework"),
    "paused": ("working/paused", "paused"),
    "failed": ("person/failed", "failed_needs_decision"),
    "waiting_authorization": ("person/blocked", "waiting_authorization"),
    "waiting_budget": ("working/blocked", "waiting_budget"),
    "waiting_dependency": ("working/blocked", "waiting_dependency"),
    "waiting_resource": ("working/blocked", "waiting_resource"),
    "waiting_external": ("working/blocked", "waiting_external"),
    "waiting_acceptance": ("person/delivery", "awaiting_acceptance"),
    "in_review": ("person/review", "awaiting_acceptance_review"),
    "done": ("ended", "delivered"),
    "cancelled": ("ended/cancelled", "cancelled"),
}


def task_stage(task) -> str:
    return _STAGES.get(task.status, _STAGES["cancelled"])[0]


def stage_reason(task) -> str:
    return _STAGES.get(task.status, _STAGES["cancelled"])[1]


def stage_bucket(stage: str) -> str:
    if stage.startswith("person/"):
        return "awaiting_me"
    if stage == "working" or stage.startswith("working/"):
        return "in_progress"
    return {"idle": "pending", "ended": "delivered", "ended/cancelled": "cancelled"}[stage]
