"""Pydantic models for the scheduler — scheduled jobs, runs, and delivery config."""

import json
import re
from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field, create_model, field_validator, model_validator

from ..services.cel_condition import CEL_SYNTAX_HINT, CelSyntaxError, validate_cel_expression
from pydantic.fields import FieldInfo

from ..utils.timezones import validate_timezone_name as _validate_timezone_name
from .delivery_channel import DeliveryFailure, DeliveryReachability
from .tool_entries import ToolEntry
from .sub_agent import (
    SUB_AGENT_NAME_RULE,
    ModelName,
    ModelTier,
    ThinkingLevel,
    validate_sub_agent_name,
)


class JobType(str, Enum):
    """Job type: one-shot task (LLM execution) or conditional watch (poll until condition met)."""

    TASK = "task"
    WATCH = "watch"


class ScheduleKind(str, Enum):
    """How the job is scheduled."""

    CRON = "cron"  # Standard cron expression, e.g. "0 9 * * 1-5"
    ONCE = "once"  # Run once at a specific datetime
    INTERVAL = "interval"  # Run every N seconds


class TriggerPolicy(str, Enum):
    """Whether a subscriber may change their own trigger after activation.

    A property of the DEFINITION. ``fixed`` means every subscription's trigger mirrors
    the definition's defaults and the subscriber's only knobs are ``enabled`` and the
    delivery target; ``overridable`` lets each subscriber keep their own schedule.
    Watches default to fixed — the tick is part of what a watch means — and tasks to
    overridable; an author can pin a task or relax a watch. See ADR-0010.
    """

    OVERRIDABLE = "overridable"
    FIXED = "fixed"


#: What the viewing user may do with a job's DEFINITION. ``owner`` and ``write`` may
#: edit it; ``read`` may only subscribe, copy and manage their own subscription.
EffectivePermission = Literal["owner", "write", "read"]

#: Which side of the split a trigger edit lands on once a definition has more than
#: one subscriber: ``mine`` writes the caller's subscription override, ``everyone``
#: writes the definition's defaults (and needs ``write``). With a single subscriber
#: both produce the same result, which is why the field is optional.
TriggerScope = Literal["mine", "everyone"]


class JobRunStatus(str, Enum):
    """Terminal status of a single job execution attempt."""

    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CONDITION_NOT_MET = "condition_not_met"  # Watch check ran but the condition was false
    #: The process executing the run died — the agent was killed mid-run, or this
    #: scheduler restarted and dropped the run's stream. Distinct from FAILED
    #: because a failure is evidence about the job while an interruption is
    #: evidence about the runtime: it does not count toward ``max_failures``, and
    #: it earns one fresh attempt. See
    #: docs/adr/0007-interrupted-runs-get-one-fresh-attempt.md.
    INTERRUPTED = "interrupted"
    #: A tool needed the job OWNER's credential and nothing in the runtime can
    #: supply it. Neutral about the job like INTERRUPTED — no ``max_failures``,
    #: no auto-pause — but it earns no retry, because a credential does not
    #: arrive on ``retry_at``, and it HOLDS the job's schedule: ``claim_due_jobs``
    #: will not claim the job again until the owner answers. That is what keeps a
    #: blocked job from parking one occurrence per tick, each burning a full
    #: dispatch and each leaving its own answerable card. See
    #: docs/adr/0009-authorization-parks-a-scheduled-run-it-does-not-fail-it.md.
    AUTH_REQUIRED = "auth_required"


class PauseCode(str, Enum):
    """Why a subscription is switched off, as code reads it (#192).

    The one record of a stop: releases and counts match the code, the claim's retry branch
    reads "no code" as "nobody stopped it", and what a person reads (``paused_reason``) is
    rendered from it by ``render_pause``, so wording is free to change. A switched-on
    subscription never has one. A subscription switched off with none was retired by its
    own schedule (a one-shot that ran).
    """

    #: The subscriber switched it off.
    DISABLED_BY_USER = "disabled_by_user"
    #: The subscriber paused it (the pause endpoint).
    MANUALLY_PAUSED = "manually_paused"
    #: ``max_failures`` failed runs in a row (detail: ``max_failures``).
    AUTO_PAUSED = "auto_paused"
    #: A one-shot whose moment had passed when the user subscribed.
    ELAPSED_ON_SUBSCRIBE = "elapsed_on_subscribe"
    #: A one-shot whose moment had passed when a schedule took effect on it.
    ELAPSED_ON_INHERIT = "elapsed_on_inherit"
    #: A held one-shot whose moment passed before it could be switched back on: it never ran.
    ELAPSED_WHILE_HELD = "elapsed_while_held"
    #: The subscriber can no longer reach the sub-agent the job runs.
    AGENT_INACCESSIBLE = "agent_inaccessible"
    #: The stored timezone no longer resolves (detail: ``timezone``).
    INVALID_TIMEZONE = "invalid_timezone"
    #: A watch that fires once did.
    CONDITION_MET_ONCE = "condition_met_once"
    #: A resumed run found no offline token (an older path than the sign-in holds).
    NO_OFFLINE_TOKEN = "no_offline_token"
    #: Held until the first sign-in (ADR-0011 §6); the sign-in releases it.
    AWAITING_SIGN_IN = "awaiting_sign_in"
    #: Held after Keycloak refused the vaulted token; the next sign-in releases it.
    SIGN_IN_EXPIRED = "sign_in_expired"
    #: The grant behind a self-made subscription was withdrawn; regaining it releases it.
    ACCESS_REVOKED = "access_revoked"
    #: The delivery channel cannot reach the subscriber; a sign-in from there releases it.
    UNREACHABLE = "unreachable"
    #: A client reported no recipient for a subscriber Nannos cannot judge. Nothing the
    #: backend sees releases it: the subscriber switches the job back on.
    UNDELIVERED = "undelivered"
    #: The job uses a server whose logins Nannos holds, and the subscriber has not
    #: connected it (detail: ``server``). Connecting it releases the hold (ADR-0018).
    AWAITING_CONNECTION = "awaiting_connection"
    #: A reason written as free text before codes existed (detail: ``text``).
    LEGACY = "legacy"


#: The holds a sign-in releases (`SchedulerService.release_sign_in_holds`): each waits for a
#: live offline token. ``NO_OFFLINE_TOKEN`` records a failed token refresh (and, from before
#: the sign-in holds, a missing token); the fresh token a sign-in stores is what it lacked, and
#: the release runs only after that store succeeded.
SIGN_IN_HOLD_CODES = (PauseCode.AWAITING_SIGN_IN, PauseCode.SIGN_IN_EXPIRED, PauseCode.NO_OFFLINE_TOKEN)


#: What the subscriber reads for each code. ``{name}`` fields come from the detail.
_PAUSE_TEXT: dict[PauseCode, str] = {
    PauseCode.DISABLED_BY_USER: "Disabled by user",
    PauseCode.MANUALLY_PAUSED: "Manually paused",
    PauseCode.AUTO_PAUSED: "Auto-paused after {max_failures} consecutive failures",
    PauseCode.ELAPSED_ON_SUBSCRIBE: "This one-time job already ran before you subscribed",
    PauseCode.ELAPSED_ON_INHERIT: "This one-time job had already run when this schedule took effect",
    PauseCode.ELAPSED_WHILE_HELD: "This one-time job's time passed while it was held, so it did not run; set a new time to run it",
    PauseCode.AGENT_INACCESSIBLE: "Agent not accessible: you no longer have access to the sub-agent this job runs.",
    PauseCode.INVALID_TIMEZONE: "Invalid timezone '{timezone}' — fix the job's timezone and resume it.",
    PauseCode.CONDITION_MET_ONCE: "Watch condition met (one-time trigger)",
    PauseCode.NO_OFFLINE_TOKEN: "No offline token stored. User must re-grant scheduler consent.",
    PauseCode.AWAITING_SIGN_IN: "Waiting for your first sign-in to Nannos, so it can run under your account",
    PauseCode.SIGN_IN_EXPIRED: "Your sign-in to Nannos has expired; sign in again so it can run under your account",
    PauseCode.ACCESS_REVOKED: "Access to this shared job was revoked",
    PauseCode.UNREACHABLE: (
        "Nannos can't reach you on this job's delivery channel. Message Nannos there once to "
        "activate it, or change the job's delivery, and the job switches back on"
    ),
    PauseCode.UNDELIVERED: (
        "Nannos couldn't reach you on this job's delivery channel. Message Nannos there once, "
        "then switch the job back on, or change the job's delivery"
    ),
    PauseCode.AWAITING_CONNECTION: (
        "Waiting for you to connect your {server} account in Nannos; the job switches back on once you do"
    ),
    PauseCode.LEGACY: "{text}",
}


class _MissingAsQuestionMark(dict):
    def __missing__(self, key: str) -> str:
        return "?"


def render_pause(code: PauseCode | str | None, detail: dict[str, Any] | str | None = None) -> str | None:
    """The sentence a person reads for a stop. *detail* may be the JSONB column as the
    driver returns it (a string). A detail field that is missing renders as '?' rather
    than failing a whole job listing over one row."""
    if code is None:
        return None
    if isinstance(detail, str):
        detail = json.loads(detail)
    return _PAUSE_TEXT[PauseCode(code)].format_map(_MissingAsQuestionMark(detail or {}))


class RunTrigger(str, Enum):
    """Why a run was started. Decides what its interruption is worth: a SCHEDULED
    run earns one RETRY, a RETRY earns the user a notice, a MANUAL run earns
    neither — the user is present and can press again. See
    docs/adr/0007-interrupted-runs-get-one-fresh-attempt.md."""

    SCHEDULED = "scheduled"
    RETRY = "retry"
    MANUAL = "manual"
    #: The run an authorization answer creates when it continues a parked one. The
    #: parked run is already terminal, so its row is not reopened. Behaves like
    #: SCHEDULED — one fresh attempt if interrupted, and it earns that attempt
    #: because by then the credential exists, so a fresh run no longer asks — but
    #: it never advances ``next_run_at``, which the parked run already did. See
    #: docs/adr/0009-authorization-parks-a-scheduled-run-it-does-not-fail-it.md.
    RESUMED = "resumed"


class ConditionEvaluation(BaseModel):
    """How one run decided its watch condition.

    Recorded per run because it explains an occurrence, and because a model's judgement
    cannot be reconstructed afterwards: the reasoning exists only while the run happens.
    Without it "Condition not met" is the entire explanation a user ever gets.

    Written as this model and read back as this model, so one declaration governs both
    directions. What that catches: an invented `mode` (the Literal rejects it at write
    time) and a mistyped field name (pyright, in the editor — there is no type-check gate
    in CI). What it deliberately does not catch is an *unknown* key at runtime: extras
    stay tolerated, because this same model parses stored JSONB, and forbidding them
    would turn "a newer version wrote a field this one does not know" into a failure to
    read the run at all — a rollback would take the run history down with it. Extras are
    dropped on read, which is how rows written before a field was removed still read.
    """

    met: bool
    #: How it was decided. A literal rather than a string so the generated client can
    #: branch on it without widening. "judge" is a model reading the whole response;
    #: "cel" is a CEL expression's own gate; "cel+judge" is a CEL gate that passed,
    #: with a model's verdict on what it matched.
    mode: Literal["judge", "cel", "cel+judge"]
    #: The value the condition was applied to, serialised and truncated for display.
    #: For CEL modes this is what the expression returned — the evidence itself.
    extracted: Any = None
    #: The model's own account of its decision. Judge modes only.
    reasoning: str | None = None
    #: What the CEL gate decided, recorded separately from `met` because in
    #: "cel+judge" mode the gate can pass while the model still says no — and a run
    #: must show which stage made the call. CEL modes only.
    gate_met: bool | None = None


class ScheduledJobRun(BaseModel):
    """A single execution record for a scheduled job."""

    id: int
    job_id: int
    started_at: datetime
    completed_at: datetime | None = None
    status: JobRunStatus
    result_summary: str | None = None
    error_message: str | None = None
    conversation_id: str | None = None
    delivered: bool
    #: Why the notification reached nobody, as the receiving chat client reported it after
    #: acknowledging the push. The run's status stays what the work earned; this is about
    #: the delivery alone.
    delivery_failure: DeliveryFailure | None = None
    condition_evaluation: ConditionEvaluation | None = None
    #: Last heartbeat from the process dispatching this run. The healer sweeps on
    #: staleness of this rather than on age, so a slow-but-healthy run is never
    #: mistaken for an abandoned one. None on rows written before recovery existed.
    last_seen_at: datetime | None = None
    #: Why this run was started; see RunTrigger.
    trigger: RunTrigger = RunTrigger.SCHEDULED
    #: When the user is owed the notice that this run was lost for good. Set only on an
    #: interrupted run that was already the retry; cleared once the notice is delivered
    #: or abandoned.
    notice_due_at: datetime | None = None
    #: The A2A task id of the parked agent-runner task, on a run that stopped waiting
    #: for its owner. The run ends with that task left non-terminal on purpose: the
    #: answer is a ``message/send`` addressed to it, which the request handler accepts
    #: only while it has not reached a terminal state. Named for the mechanism — the
    #: STATUS says which question is pending, and only ``AUTH_REQUIRED`` parks today.
    parked_task_id: str | None = None
    #: The extension payload delivered with the ask — for AUTH_REQUIRED, the in-task-auth
    #: ``AuthPayload.client_payload()``. Stored so the console can render the same ask
    #: the chat client rendered, rather than pointing the owner at a message elsewhere
    #: to go and find.
    parked_payload: dict[str, Any] | None = None


class ResumeRunRequest(BaseModel):
    """The owner's answer to a run parked on their authorization.

    A decline is an answer, not an absence of one: it resumes the parked task too, so
    the agent is told to stop and the run closes on its own terms rather than staying
    parked on a question that has been settled.
    """

    #: Literal rather than str so the generated client cannot send a third word, and so
    #: the two values match what every other surface already sends for this decision
    #: (client-slack's ``authorizationDataPart``, the Embed SDK's auth card).
    decision: Literal["approved", "declined"]
    #: Where the ask was posted, so the resumed run's result can land as a REPLY to it
    #: rather than as a loose message. Only the client that rendered the card knows this,
    #: and only at the moment it is clicked — so it travels with the answer rather than
    #: being stored when the ask went out. Opaque here: the scheduler passes it through
    #: to the delivery channel, which is the only thing that can interpret it.
    reply_to: dict[str, str] | None = None


class RunNowResponse(BaseModel):
    """Response for an immediate job trigger (202 Accepted)."""

    job_id: int
    run_id: int
    status: str = "triggered"


class TriggerDefaults(BaseModel):
    """A definition's trigger defaults — what an inherited subscription follows.

    Surfaced alongside the effective trigger so a writer can edit "everyone's default"
    while seeing what their own subscription actually uses. A None timezone means
    "each subscriber's own".
    """

    schedule_kind: ScheduleKind
    cron_expr: str | None = None
    interval_seconds: int | None = None
    run_at: datetime | None = None
    timezone: str | None = None


class ScheduledJob(BaseModel):
    """A scheduled job as one user sees it: their SUBSCRIPTION with the DEFINITION folded in.

    ``id`` is the subscription id — what every client, link and notification has always
    called the job id — and ``user_id`` is the subscriber. The definition's fields are
    flattened onto it rather than nested because the split is a storage fact, not a
    UI concept (ADR-0010): an unshared job is still one form, and a plain subscriber
    sees the same page with the definition fields read-only. The trigger fields carry
    the trigger IN FORCE for this subscription (its override, else the defaults);
    ``trigger_inherited`` says which, and ``trigger_defaults`` carries the defaults
    themselves for a writer editing the group's schedule.
    """

    id: int
    #: The subscriber — whose identity every run of this job uses.
    user_id: str
    definition_id: int
    #: Who owns the definition. Equal to ``user_id`` for an unshared job.
    owner_user_id: str
    #: The owner's email, for naming them on a shared job ("shared with you by …").
    #: None when the owner's account is gone, which leaves the job runnable regardless.
    owner_email: str | None = None
    #: What ``user_id`` may do with the definition.
    effective_permission: EffectivePermission = "owner"
    sub_agent_id: int | None = None
    name: str
    job_type: JobType
    # --- trigger in force for this subscription ---
    schedule_kind: ScheduleKind
    cron_expr: str | None = None
    #: The effective IANA timezone: the subscription's override, else the definition's,
    #: else the subscriber's settings timezone. None only when none of the three is set,
    #: which resolves to the deployment default (DEFAULT_TIMEZONE) at evaluation time.
    timezone: str | None = None
    interval_seconds: int | None = None
    run_at: datetime | None = None
    #: True when this subscription follows the definition's trigger defaults (including
    #: later edits to them); False when it carries its own override.
    trigger_inherited: bool = True
    #: The zone this subscription's override names, if any. ``timezone`` above is the
    #: resolved one; this is the raw column, so an edit to the override can tell "I set
    #: it" from "I inherit it".
    timezone_override: str | None = None
    trigger_defaults: TriggerDefaults | None = None
    trigger_policy: TriggerPolicy = TriggerPolicy.OVERRIDABLE
    next_run_at: datetime
    last_run_at: datetime | None = None
    #: When a fresh attempt is owed after an interrupted run. A second wake-up
    #: reason for the claim loop, kept out of next_run_at so the schedule users
    #: read is never rewritten by a retry.
    retry_at: datetime | None = None
    prompt: str | None = None
    notification_message: str | None = None
    # Watch fields
    check_tool: str | None = None
    check_args: dict[str, Any] | None = None
    check_args_exprs: dict[str, str] | None = None
    cel_expr: str | None = None
    llm_condition: str | None = None
    destroy_after_trigger: bool = True
    last_check_result: dict[str, Any] | None = None
    # Delivery — references a registered delivery channel
    delivery_channel_id: int | None = None
    #: Whether the SUBSCRIBER can receive on that channel; None without a channel. See
    #: DeliveryReachability.
    delivery_reachability: DeliveryReachability | None = None
    # Voice call flag
    voice_call: bool = False
    # Control
    enabled: bool
    max_failures: int
    consecutive_failures: int
    #: Why it is switched off, as a code; None when it is on (or retired by its schedule).
    pause_code: PauseCode | None = None
    #: What a person reads for ``pause_code``, rendered from it; never stored.
    paused_reason: str | None = None
    # --- sharing state of the definition ---
    #: Bumped on every definition-field edit; stamped on each run.
    revision: int = 1
    is_public: bool = False
    #: Set while the definition is suspended: nobody's subscription dispatches, each
    #: member's own ``enabled`` is preserved.
    suspended_at: datetime | None = None
    suspended_by_user_id: str | None = None
    suspended_reason: str | None = None
    #: How this subscription came to exist: the user subscribed, a group default
    #: activated them, or an admin did.
    activated_by: str = "user"
    activated_by_groups: list[int] | None = None
    #: How many live subscriptions the definition has, this one included. The UI keeps
    #: the split invisible while this is 1.
    subscriber_count: int = 1
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _default_split_fields(cls, data: Any) -> Any:
        """A job built without its split fields is the pre-split shape: one row, one
        user. The definition carries the subscription's id (as every migrated job does),
        the subscriber owns it, and the defaults are the trigger in force."""
        if isinstance(data, dict):
            data = dict(data)
            if data.get("definition_id") is None and data.get("id") is not None:
                data["definition_id"] = data["id"]
            if data.get("owner_user_id") is None and data.get("user_id") is not None:
                data["owner_user_id"] = data["user_id"]
            if data.get("trigger_defaults") is None and data.get("schedule_kind") is not None:
                data["trigger_defaults"] = {
                    "schedule_kind": data["schedule_kind"],
                    "cron_expr": data.get("cron_expr"),
                    "interval_seconds": data.get("interval_seconds"),
                    "run_at": data.get("run_at"),
                    "timezone": data.get("timezone"),
                }
        return data

    @computed_field(
        description=(
            "The console page that shows this job. After changing it from another page, tell the user "
            "and offer to open it."
        )
    )
    @property
    def console_path(self) -> str:
        # Handed back with every job a tool returns, so the assistant knows where a change it
        # made with a server tool shows — it never offered to open the job otherwise.
        return f"/app/scheduler/{self.id}"


class AutomatedSubAgentConfig(BaseModel):
    """Configuration for an automated sub-agent to execute as part of a scheduled job."""

    # TODO: we should rather suggest to create a system_prompt which is not too long, and to not use too many tools,
    #       so that we could activate the sub-agent without the need of any approval.
    name: str = Field(description=SUB_AGENT_NAME_RULE)
    description: str = Field(max_length=200, description="Short description of the sub-agent's skill, max 200 chars.")
    # Configuration data: Local sub-agents use system_prompt, Remote sub-agents use agent_url, Foundry agents use foundry_* fields
    # Bind to either a concrete model alias or a capability tier (mutually exclusive). A tier
    # follows the fleet default for that tier, so it survives a model retirement/upgrade —
    # unlike a pinned alias, which can become unregistered on the gateway.
    model_tier: ModelTier | None = Field(
        default=None,
        description=(
            "PREFERRED way to choose the model. Bind the agent to a capability tier — "
            "'low' (cheap/fast, for trivial tasks), 'standard' (the default, good for most tasks), "
            "or 'premium' (the most capable, for hard reasoning). A tier always resolves to the "
            "current fleet default for that tier, so it keeps working when a model is retired or upgraded. "
            "Use this unless you have a specific reason to pin an exact model. "
            "Exactly one of `model_tier` or `model` must be set — they are mutually exclusive. "
            "If unsure, set model_tier='standard'."
        ),
    )
    model: ModelName | None = Field(
        default=None,
        description=(
            "A concrete model alias registered on the gateway (e.g. 'claude-sonnet-4-6'). "
            "Only set this when the task requires one specific model; a pinned alias can stop working "
            "if that model is later retired. Prefer `model_tier` instead for stability. "
            "Exactly one of `model` or `model_tier` must be set — they are mutually exclusive."
        ),
    )
    system_prompt: str = Field(
        max_length=500,
        description=("System prompt describing the task for the agent."),
    )
    mcp_tools: list[ToolEntry] | None = Field(
        default=None,
        max_length=3,
        description=(
            "The MCP tools the agent is allowed to call, each named exactly as console_grep_mcp_tools "
            "lists it: '<server>/<tool>' for a gateway tool, or a console tool's own name. Leave empty if "
            "the task requires no tools. Call console_grep_mcp_tools to find tools and their input schemas."
        ),
    )
    # Extended thinking configuration (only supported for Claude Sonnet and Gemini models)
    enable_thinking: bool | None = None
    thinking_level: ThinkingLevel | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        # Checked here as well as on SubAgentCreate: this config is what the request
        # carries, so the caller gets a 422 naming the field instead of a 500 from the
        # SubAgentCreate the scheduler service builds out of it.
        return validate_sub_agent_name(v)

    @model_validator(mode="after")
    def _validate_model_or_tier(self) -> "AutomatedSubAgentConfig":
        if self.model is not None and self.model_tier is not None:
            raise ValueError("set either model or model_tier, not both")
        if self.model is None and self.model_tier is None:
            raise ValueError("one of model or model_tier is required")
        return self


#: What a template placeholder looks like — `{{title}}`, `${title}`, `{title}`. The fixed
#: notification text is delivered exactly as written, so any of these reaches the recipient
#: as the literal characters: nothing fills them in.
#: ASCII on purpose: the form checks the same pattern in JS, whose `\w` is ASCII-only.
_PLACEHOLDER = re.compile(r"\{\{[^{}]*\}\}|\$\{[^{}]*\}|\{[A-Za-z_][\w.]*\}", re.ASCII)


def find_placeholder(text: str | None) -> str | None:
    """The first template placeholder in `text`, or None."""
    match = _PLACEHOLDER.search(text or "")
    return match.group(0) if match else None


#: The free-text definition fields. The engine reads each by truthiness (a fixed text is
#: sent if set, a judgement runs if set), so a whitespace-only value is acted on as
#: present. Normalised on write, it cannot be stored: blank is empty.
_BLANKABLE_TEXT = ("prompt", "notification_message", "cel_expr", "llm_condition")


def blank_to(v: Any, empty: str | None) -> Any:
    """`empty` for a whitespace-only string, `v` otherwise."""
    return empty if isinstance(v, str) and not v.strip() else v


def refuse_placeholders(v: str | None) -> str | None:
    """`v`, or a ValueError naming the first placeholder in it and what to do instead."""
    placeholder = find_placeholder(v)
    if placeholder:
        raise ValueError(
            f"notification_message is sent exactly as written, so {placeholder} would reach the "
            "recipient as is: placeholders are not filled in. To build the message from what "
            "the condition matched, leave notification_message empty and say how to write it "
            "in prompt, e.g. 'the title, then the id in parentheses'. Text that only "
            "looks like a placeholder needs rewording without the braces."
        )
    return v


class ScheduledJobCreate(BaseModel):
    """Request body for creating a new scheduled job."""

    sub_agent_id: int | None = Field(
        default=None,
        description=(
            "ID of an existing sub-agent to execute. Alternatively a custom automated "
            "sub-agent can be provided through sub_agent_parameters, for either job type. "
            "Required for job_type='task'; optional for 'watch', where it runs when the "
            "condition is met and its reply replaces the notification."
        ),
    )
    sub_agent_parameters: AutomatedSubAgentConfig | None = Field(
        default=None,
        description=(
            "Optional custom automated sub-agent configuration to execute for a task job. "
            "If provided, this will be used instead of the referenced sub-agent template. "
            "Ignored for watch jobs."
        ),
    )
    name: str = Field(min_length=5, max_length=200)
    job_type: JobType

    # Schedule — exactly one of these groups must be populated (validated below)
    schedule_kind: ScheduleKind
    cron_expr: str | None = Field(
        default=None,
        description=(
            "Required when schedule_kind='cron'. Wall-clock fields are interpreted in the job's "
            "timezone, so '0 8 * * *' means 8am in the user's local time — do not convert to UTC."
        ),
    )
    timezone: str | None = Field(
        default=None,
        description=(
            "IANA timezone (e.g. 'Europe/Zurich') in which cron_expr and timezone-naive run_at "
            "values are interpreted. Leave unset unless the user named a zone: unset means "
            "EACH SUBSCRIBER's own settings timezone, so '0 9 * * 1-5' reads as 09:00 local "
            "for everyone the job is later shared with. An explicit zone pins it for all."
        ),
    )
    interval_seconds: int | None = Field(
        default=None, ge=60, description="Required when schedule_kind='interval'. Min 60s."
    )
    run_at: datetime | None = Field(default=None, description="Required when schedule_kind='once'")
    trigger_policy: TriggerPolicy | None = Field(
        default=None,
        description=(
            "Whether subscribers of this job (once shared) may change their own schedule: "
            "'overridable' or 'fixed'. Defaults to 'fixed' for watches and 'overridable' for tasks."
        ),
    )

    prompt: str = Field(
        default="",
        max_length=4000,
        description=(
            "Instruction/prompt for the agent to execute. For a watch with a sub_agent_id it "
            "instructs the sub-agent triggered by the condition. For a notify-only watch with "
            "an empty notification_message it is the brief the written notification follows: "
            "what to include, how to build links from the matched items' fields. Example: "
            "'Analyze the sales data and create a summary'."
        ),
    )
    notification_message: str = Field(
        default="",
        max_length=4000,
        description=(
            "Notification text delivered verbatim when the watch condition triggers (watch "
            "jobs only). It cannot reference the result: placeholders such as {{title}} are "
            "refused, since nothing would fill them in. If empty, a model writes the message "
            "from what the condition matched, following `prompt` as its brief when one is set "
            "— the way to name fields of the matched items in the message."
        ),
    )

    # Watch fields — required when job_type='watch'
    check_tool: ToolEntry | None = Field(
        default=None,
        description=(
            "The tool whose response the watch condition is evaluated against, named exactly as "
            "console_grep_mcp_tools lists it: '<server>/<tool>', or a console tool's own name."
        ),
    )
    check_args: dict[str, Any] | None = Field(default=None, description="Arguments for the check tool")
    check_args_exprs: dict[str, str] | None = Field(
        default=None,
        description=(
            "Dynamic arguments: a JSON object mapping argument names to CEL "
            "expressions over `now` (current time in the job's timezone) and `prev` "
            "(the previous check result). Each is evaluated fresh on every run and "
            "its value becomes that argument, merged over check_args (the expression "
            "wins per key). This is how a rolling time window reaches a tool "
            'argument — e.g. {"start_date": "strftime(now - duration(\'168h\'), '
            "'%Y-%m-%d')\"}. Never put a literal date in check_args; it goes stale."
        ),
    )
    cel_expr: str | None = Field(
        default=None,
        description=(
            "CEL (Common Expression Language) condition over `result` (the tool "
            "response), `now` (current time in the job's timezone) and `prev` (the "
            "previous check result, null on the first run). Does date math, boolean "
            "logic and filtering deterministically. A boolean result gates the trigger "
            "directly; any other result triggers when non-empty — return the matching "
            "items themselves, since what the expression returns is recorded on the "
            "run and handed to the model or agent. jsonpath(result, \"$.a[*].b\") and "
            "eq_ci(a, b) are available for JSONPath extraction and case-insensitive "
            "comparison. Composes with llm_condition: the CEL gate runs first and the "
            "model judges only what passed it. A watch needs cel_expr, llm_condition, "
            "or both."
        ),
    )
    llm_condition: str | None = Field(
        default=None,
        description=(
            "Natural language condition judged by a model on each run. Use only for "
            "genuinely semantic judgement (tone, intent, 'looks external') — never for "
            "arithmetic, counting, time windows or string matching, which belong in "
            "cel_expr. Composes with cel_expr: the CEL gate runs first, and the model "
            "judges what the expression returned."
        ),
    )
    destroy_after_trigger: bool = Field(
        default=True,
        description="If True (default), the watch job will be disabled after the condition is met once. If False, the watch continues indefinitely.",
    )

    # Delivery — optional: the registered delivery channel to push notifications to
    delivery_channel_id: int | None = Field(
        default=None,
        description="ID of a registered delivery channel.  The channel must be visible to the user.",
    )

    # Voice call — when True, the scheduler dispatches via the voice-agent
    voice_call: bool = Field(
        default=False,
        description="When enabled, the job is dispatched as a phone call via the voice-agent.",
    )

    max_failures: int = Field(default=3, ge=1, le=20)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str | None) -> str | None:
        return _validate_timezone_name(v)

    @field_validator("cel_expr")
    @classmethod
    def validate_cel_expr(cls, v: str | None) -> str | None:
        """Reject a CEL expression that cannot compile.

        Stored unchecked, it yields a job that looks configured and never fires.
        Compiling needs no payload, so it belongs here.
        """
        try:
            validate_cel_expression(v)
        except CelSyntaxError as exc:
            raise ValueError(f"{exc}. {CEL_SYNTAX_HINT}") from exc
        return v

    @field_validator(*_BLANKABLE_TEXT, mode="before")
    @classmethod
    def blank_text_is_empty(cls, v: Any, info: Any) -> Any:
        # prompt and notification_message are non-null strings here, defaulting to "".
        return blank_to(v, "" if info.field_name in ("prompt", "notification_message") else None)

    @field_validator("notification_message")
    @classmethod
    def validate_notification_message(cls, v: str) -> str:
        """Reject placeholders: the text is delivered verbatim, never rendered."""
        return refuse_placeholders(v) or ""

    @field_validator("check_args_exprs")
    @classmethod
    def validate_check_args_exprs(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        """Reject a dynamic-argument expression that cannot compile — per entry,
        naming the argument, so the error points at the field that caused it."""
        for key, expr in (v or {}).items():
            try:
                validate_cel_expression(expr)
            except CelSyntaxError as exc:
                raise ValueError(f"argument {key!r}: {exc}. {CEL_SYNTAX_HINT}") from exc
        return v

    @field_validator("check_args", mode="before")
    @classmethod
    def parse_check_args(cls, v: Any) -> dict[str, Any] | None:
        """Parse check_args from JSON string if needed.

        LLMs sometimes provide check_args as a JSON string instead of an object.
        This validator accepts both formats for better UX.
        """
        if v is None:
            return None
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                if not isinstance(parsed, dict):
                    raise ValueError(f"check_args must be a JSON object, got {type(parsed).__name__}")
                return parsed
            except json.JSONDecodeError as e:
                raise ValueError(f"check_args is not valid JSON: {e}")
        raise ValueError(f"check_args must be a dict or JSON string, got {type(v).__name__}")

    @model_validator(mode="after")
    def validate_consistency(self) -> "ScheduledJobCreate":
        # tasks require an agent
        if self.job_type == JobType.TASK and self.sub_agent_id is None and self.sub_agent_parameters is None:
            raise ValueError("sub_agent_id or sub_agent_parameters is required for job_type='task'")

        # Watches require something to call and something to decide with: a watch
        # with neither a CEL gate nor a judged condition can never fire, and would sit
        # polling forever while looking configured.
        if self.job_type == JobType.WATCH:
            if not self.check_tool:
                raise ValueError("Watch jobs require: check_tool")
            if not self.cel_expr and not self.llm_condition:
                raise ValueError(
                    "Watch jobs require a condition: cel_expr (deterministic), "
                    "llm_condition (judged by a model), or both (gate then judge)"
                )

        # schedule kind config
        if self.schedule_kind == ScheduleKind.CRON and not self.cron_expr:
            raise ValueError("cron_expr is required for schedule_kind='cron'")
        if self.schedule_kind == ScheduleKind.INTERVAL and self.interval_seconds is None:
            raise ValueError("interval_seconds is required for schedule_kind='interval'")
        if self.schedule_kind == ScheduleKind.ONCE and self.run_at is None:
            raise ValueError("run_at is required for schedule_kind='once'")

        return self


def _draft_field(info: FieldInfo) -> tuple[Any, FieldInfo]:
    """Relax one ScheduledJobCreate field into a draft field.

    Optional, defaulting to None, and stripped of constraints: a draft is what a model
    proposed, so a too-long name or an empty string has to survive being returned and
    shown rather than failing the whole generation. The real constraints apply when the
    job is actually created through ScheduledJobCreate.
    """
    annotation = Any if info.annotation is None else info.annotation | None
    return annotation, FieldInfo(default=None, description=info.description)


#: A partial scheduled job — every field of ScheduledJobCreate, all optional.
#:
#: Derived from ScheduledJobCreate rather than restated so the two cannot drift: a new
#: job field becomes generatable without touching this, and a field cannot be misspelled
#: here into something the create endpoint silently ignores. Nothing is required because
#: a generated draft is allowed to be incomplete — a fabricated schedule would be worse
#: than an empty one — and the consistency rules live on ScheduledJobCreate, which is
#: what the draft is eventually submitted as.
ScheduledJobDraft = create_model(  # type: ignore[call-overload]
    "ScheduledJobDraft",
    __doc__=(
        "A partial scheduled job: every ScheduledJobCreate field, all optional. Fields "
        "the generator could not infer are omitted for the caller to fill in."
    ),
    **{name: _draft_field(info) for name, info in ScheduledJobCreate.model_fields.items()},
)


class GenerateJobDraftRequest(BaseModel):
    """Request body for generating a scheduled job from a one-line description.

    The tools, sub-agents and channels the draft may reference are the caller's own and
    are read server-side, never accepted from the body. What the body may add is the job
    being edited: with `current`, the query is read as a change to that job rather than
    a description of a new one.
    """

    query: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "Natural-language description of what the job should do — or, with `current`, "
            "of the change to make to it ('also tell me when a meeting is cancelled')."
        ),
    )
    current: ScheduledJobDraft | None = Field(  # type: ignore[valid-type]
        default=None,
        description=(
            "The job as it stands, when editing one. The answer is then that job with the "
            "change applied: every field the change does not touch comes back as sent."
        ),
    )
    result: Any = Field(
        default=None,
        description=(
            "A real response of the check tool (the last run's, or a fresh check), so a "
            "generated expression names fields that exist and is verified by evaluating it."
        ),
    )


class GenerateConditionRequest(BaseModel):
    """Ask a model to write (or refine) just the condition of a watch job.

    Narrower than generate-job-draft on purpose: complex CEL is the hard part of
    authoring a watch, and it is best written against the real response shape — which
    the caller has (from "Run check now" or the last stored run) and the draft
    generator does not.
    """

    query: str = Field(
        min_length=1,
        max_length=1000,
        description=(
            "What the condition should do, in natural language — either a fresh "
            "description or a refinement of current_cel_expr ('also exclude declined "
            "attendees')."
        ),
    )
    current_cel_expr: str | None = Field(
        default=None,
        description="The expression as it stands, when refining rather than starting fresh.",
    )
    current_llm_condition: str | None = Field(
        default=None,
        description="The judged condition as it stands, so a refinement can keep or adjust the split.",
    )
    result: Any = Field(
        default=None,
        description=(
            "A real tool response to write against and verify with. Without one the "
            "expression is only compile-checked, not evaluated."
        ),
    )
    check_tool: str | None = Field(
        default=None,
        description="Name of the check tool, for context only.",
    )


class GenerateConditionResponse(BaseModel):
    """A generated condition, verified as far as the given material allows."""

    cel_expr: str | None = Field(
        default=None,
        description="The expression. None when the ask is purely semantic (judge-only).",
    )
    llm_condition: str | None = Field(
        default=None,
        description="The semantic stage, when the ask has one; judged on what cel_expr returns.",
    )
    #: What "verified" means depends on what was provided: with a payload, the
    #: expression compiled AND evaluated against it; without one, it only compiled.
    verified: bool = False
    #: The evaluation against the supplied payload, so the caller can show the result
    #: without a second round-trip: {gate, extracted}. None when no payload was given.
    evaluation: dict[str, Any] | None = None
    notes: list[str] = Field(default_factory=list)


class ValidateArgsExprRequest(BaseModel):
    """A dynamic-arguments expression, to resolve without running the job."""

    check_args_exprs: dict[str, str] = Field(
        min_length=1,
        description="Argument name to CEL expression over `now` and `prev`.",
    )
    check_args: dict[str, Any] | None = Field(
        default=None,
        description="The static arguments, so the response shows the merged result.",
    )
    prev: Any = Field(
        default=None,
        description="The previous check result, for expressions that use `prev`.",
    )


class ValidateArgsExprResponse(BaseModel):
    """What the arguments would be if the check ran right now."""

    valid: bool = Field(description="False when the expression could not be compiled or evaluated.")
    error: str | None = None
    #: The merged arguments the tool would be called with — static plus resolved,
    #: expression winning per key. What "Run check now" and the scheduler both use.
    resolved: dict[str, Any] | None = None


class ValidateConditionRequest(BaseModel):
    """A condition plus the payload to try it against."""

    result: Any = Field(
        description=(
            "The tool response to evaluate against — either one returned by "
            "/mcp/tools/invoke or a payload the author pasted in."
        ),
    )
    cel_expr: str | None = Field(
        default=None,
        description=(
            "CEL condition over `result`, `now` and `prev`. `now` is the server's "
            "current time; pass `prev` to try change-detection conditions."
        ),
    )
    prev: Any = Field(
        default=None,
        description="The previous check result, for trying CEL conditions that use `prev`.",
    )
    llm_condition: str | None = Field(
        default=None,
        description=(
            "A judged condition is not judged here — that needs a model call — but its "
            "presence changes what the preview reports: with cel_expr, the gate is "
            "still evaluated, and a false gate means the model would never be asked."
        ),
    )


class ValidateConditionResponse(BaseModel):
    """What a condition does to a given payload."""

    valid: bool = Field(description="False when the expression could not be parsed.")
    error: str | None = None
    extracted: Any = None
    condition_met: bool | None = Field(
        default=None,
        description="None when not evaluated: invalid expression, or judged by a model.",
    )
    notes: list[str] = Field(default_factory=list)


class ScheduledJobUpdate(BaseModel):
    """Request body for updating an existing scheduled job. All fields optional.

    One update path: each field is routed server-side to where it lives. Definition
    fields (name, prompt, agent, check, condition, max_failures, ...) need ``write``
    on the definition; subscription fields (enabled, delivery_channel_id) are always
    the caller's own. Only the trigger is ambiguous, and only once the definition has
    other subscribers — ``scope`` decides it then.
    """

    name: str | None = Field(default=None, min_length=1, max_length=200)
    schedule_kind: ScheduleKind | None = None
    cron_expr: str | None = None
    timezone: str | None = Field(
        default=None,
        description="IANA timezone in which cron_expr and timezone-naive run_at values are interpreted.",
    )
    interval_seconds: int | None = Field(default=None, ge=60)
    run_at: datetime | None = None
    scope: TriggerScope | None = Field(
        default=None,
        description=(
            "Where a schedule change lands when the job has OTHER subscribers: 'mine' changes "
            "only your own schedule (an override), 'everyone' changes the job's default "
            "schedule for every subscriber who has not customised theirs (needs write "
            "permission). Meaningless while you are the only subscriber — both do the same. "
            "With other subscribers and no scope, 'mine' is assumed; ask the user which they "
            "meant before changing everyone's."
        ),
    )
    trigger_policy: TriggerPolicy | None = Field(
        default=None,
        description=(
            "Definition field: whether subscribers may keep their own schedule ('overridable') "
            "or must follow the default ('fixed'). Setting 'fixed' resets every override."
        ),
    )
    prompt: str | None = Field(default=None, max_length=4000)
    notification_message: str | None = Field(default=None, max_length=4000)
    sub_agent_id: int | None = None
    check_tool: str | None = None
    check_args: dict[str, Any] | None = None
    check_args_exprs: dict[str, str] | None = Field(
        default=None,
        description=(
            "Dynamic arguments: argument name to CEL expression over `now`/`prev`, "
            "each resolved on every run and merged over check_args. Null clears them."
        ),
    )
    cel_expr: str | None = Field(
        default=None,
        description=(
            "CEL condition over `result`, `now` and `prev`. Null clears it, leaving "
            "llm_condition as the whole condition — a watch must keep at least one."
        ),
    )
    llm_condition: str | None = None
    destroy_after_trigger: bool | None = None
    delivery_channel_id: int | None = None
    voice_call: bool | None = None
    enabled: bool | None = None
    max_failures: int | None = Field(default=None, ge=1, le=20)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str | None) -> str | None:
        return _validate_timezone_name(v)

    @field_validator(*_BLANKABLE_TEXT, mode="before")
    @classmethod
    def blank_text_is_empty(cls, v: Any) -> Any:
        """A whitespace-only value is a clear, as null is — same rule as create."""
        return blank_to(v, None)

    @field_validator("cel_expr")
    @classmethod
    def validate_cel_expr(cls, v: str | None) -> str | None:
        """Reject a CEL expression that cannot compile — same rule as create."""
        try:
            validate_cel_expression(v)
        except CelSyntaxError as exc:
            raise ValueError(f"{exc}. {CEL_SYNTAX_HINT}") from exc
        return v

    @field_validator("check_args_exprs")
    @classmethod
    def validate_check_args_exprs(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        """Reject a dynamic-argument expression that cannot compile — same rule as create."""
        for key, expr in (v or {}).items():
            try:
                validate_cel_expression(expr)
            except CelSyntaxError as exc:
                raise ValueError(f"argument {key!r}: {exc}. {CEL_SYNTAX_HINT}") from exc
        return v


# ---------------------------------------------------------------------------
# Sharing (ADR-0010)
# ---------------------------------------------------------------------------


class JobGroupPermission(BaseModel):
    """Permission assignment for a group on a job definition."""

    user_group_id: int
    permissions: list[Literal["read", "write"]]


class JobPermissionsUpdate(BaseModel):
    """Replace the group permissions of a job definition (read = may subscribe, write = may edit)."""

    group_permissions: list[JobGroupPermission]


class JobGroupPermissionResponse(BaseModel):
    """One group's permissions on a job definition."""

    user_group_id: int
    user_group_name: str
    permissions: list[Literal["read", "write"]]


class SharedJobDefinition(BaseModel):
    """A job definition the viewer can reach but need not be subscribed to.

    What the "available jobs" listing shows: enough to decide whether to subscribe or
    copy, plus the viewer's own subscription id when they already have one.
    """

    id: int
    name: str
    job_type: JobType
    owner_user_id: str
    owner_email: str | None = None
    sub_agent_id: int | None = None
    prompt: str | None = None
    check_tool: str | None = None
    trigger_defaults: TriggerDefaults
    trigger_policy: TriggerPolicy
    is_public: bool
    suspended_at: datetime | None = None
    revision: int
    subscriber_count: int
    effective_permission: EffectivePermission
    #: The viewer's live subscription to it, if any — the "job id" they would open.
    subscription_id: int | None = None
    created_at: datetime
    updated_at: datetime


class SuspendJobRequest(BaseModel):
    """Why a definition is being suspended; shown to every subscriber."""

    reason: str | None = Field(default=None, max_length=500)


class JobDefinitionRef(BaseModel):
    """Basic reference to a job definition, for group pages."""

    id: int
    name: str
    job_type: JobType


class JobDefinitionRefWithStatus(JobDefinitionRef):
    """A definition a group can reach, with its group-default flag."""

    owner_user_id: str
    is_default: bool = False
    suspended: bool = False


class GroupDefaultJobsSet(BaseModel):
    """Request to set (replace) a group's default job definitions."""

    definition_ids: list[int]
