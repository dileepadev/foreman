"""The agent's whole action space, and the checks between choosing and doing.

A function's type hints become its JSON Schema, so the two cannot drift apart. A
tool that changes anything must say which scope it needs and must take an
idempotency key, or it cannot be registered at all.

Dispatch is a fixed order: look up, validate, authorise, audit, then run once.

See ``docs/agent-architecture.md`` section 5.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, get_type_hints

from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from foreman.core.errors import (
    CircuitOpen,
    ConflictError,
    ForemanError,
    HumanRequired,
    OutcomeUnknown,
    PermanentError,
    PolicyViolation,
    ToolError,
    TransientError,
)
from foreman.core.jsonsafe import canonical_dumps, dumps, loads
from foreman.governance.audit import AuditLog
from foreman.governance.controls import WRITES, Controls
from foreman.models.agent_state import ToolCall, ToolErrorPayload, ToolResult
from foreman.models.tenancy import Principal, Scope
from foreman.obs.tracing import ActiveSpan, SpanKind, Tracer
from foreman.providers.base import ToolSchema
from foreman.security.guardrails.base import (
    ActionGuardrail,
    ActionRequest,
    Approval,
    ApprovalSource,
    LineTerms,
    Verdict,
    VerdictKind,
)
from foreman.security.rbac import RbacGuardrail, combined_authority
from foreman.utils.idempotency import DedupeStore, InMemoryDedupeStore, run_once

__all__ = ["ToolContext", "ToolRegistry", "ToolSpec"]

Handler = Callable[..., Awaitable[Any]]
Progress = Callable[[int, int | None, str], Awaitable[None]]


@dataclass(frozen=True)
class ToolContext:
    """Who is acting, for whom, and in which run. Supplied by the runtime, never the model."""

    principal: Principal
    caller: Principal
    run_id: str = ""
    already_written: Decimal = Decimal(0)
    #: The key an identical write would have had in the previous time bucket.
    earlier_keys: tuple[str, ...] = ()
    #: Checks that only make sense inside this run, applied after the standing ones.
    guards: tuple[ActionGuardrail, ...] = ()
    #: Filled in by dispatch, from the review queue. Anything set here is overwritten.
    approval: Approval | None = None
    #: Called with ``(done, total, message)`` by a tool that takes a while.
    progress: Progress | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    mutates: bool
    required_scope: Scope
    handler: Handler
    arguments: type[BaseModel]
    #: Arguments the runtime supplies and the model never sees.
    injected: frozenset[str] = frozenset()
    max_value: Decimal | None = None
    terms: Callable[[Mapping[str, Any]], LineTerms] | None = None
    connector: str | None = None
    timeout_seconds: float = 30.0
    wants_context: str | None = None
    #: What the tool returns, when it returns a model.
    output: type[BaseModel] | None = None
    #: Whether a caller may ask for a handle and collect the result later.
    as_task: bool = False
    _schemas: dict[bool, dict[str, Any]] = field(default_factory=dict, compare=False, repr=False)

    def input_schema(self, *, for_model: bool = True) -> dict[str, Any]:
        """JSON Schema for the arguments. ``for_model`` leaves out the injected ones."""
        if for_model not in self._schemas:
            schema = self.arguments.model_json_schema()
            schema.pop("title", None)
            for prop in schema.get("properties", {}).values():
                prop.pop("title", None)
            if for_model:
                for name in self.injected:
                    schema["properties"].pop(name, None)
                schema["required"] = [
                    n for n in schema.get("required", []) if n not in self.injected
                ]
            self._schemas[for_model] = schema
        return self._schemas[for_model]

    def as_schema(self, *, for_model: bool = True) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            input_schema=self.input_schema(for_model=for_model),
        )


def _explain(error: ValidationError) -> str:
    """``confirmed_quantity: must be greater than 0 (you passed -5)``. No internals."""
    parts = []
    for item in error.errors(include_url=False):
        where = ".".join(str(p) for p in item["loc"]) or "arguments"
        shown = "" if item["type"] == "missing" else f" (you passed {str(item['input'])[:80]})"
        parts.append(f"{where}: {item['msg'][:1].lower()}{item['msg'][1:]}{shown}")
    return "; ".join(parts)


class ToolRegistry:
    """Registers tools, shows each caller only what it may use, and dispatches."""

    def __init__(
        self,
        *,
        guards: Sequence[ActionGuardrail] = (),
        approvals: ApprovalSource | None = None,
        audit: AuditLog | None = None,
        controls: Controls | None = None,
        dedupe: DedupeStore | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        # Authorisation is not optional, so it is not a parameter.
        self._guards: tuple[ActionGuardrail, ...] = (RbacGuardrail(), *guards)
        self._approvals = approvals
        self._audit = audit if audit is not None else AuditLog()
        self._controls = controls
        self._dedupe = dedupe or InMemoryDedupeStore()
        self._tracer = tracer or Tracer()
        self._tools: dict[str, ToolSpec] = {}
        self._withdrawn: set[str] = set()
        self._listeners: list[Callable[[], None]] = []
        self._write_listeners: list[Callable[[str, Mapping[str, Any]], None]] = []

    # --- Registration --------------------------------------------------------

    def tool(
        self,
        *,
        name: str,
        description: str,
        required_scope: Scope | str | None = None,
        mutates: bool = False,
        max_value: Decimal | int | None = None,
        terms: Callable[[Mapping[str, Any]], LineTerms] | None = None,
        injected: Iterable[str] = (),
        connector: str | None = None,
        timeout_seconds: float = 30.0,
        as_task: bool = False,
    ) -> Callable[[Handler], Handler]:
        if required_scope is None:
            kind = "a write tool" if mutates else "a tool"
            raise ValueError(f"{name}: {kind} must declare the scope it needs")
        if max_value is not None and terms is None:
            raise ValueError(f"{name}: a ceiling needs `terms` to measure the call against")
        if name in self._tools:
            raise ValueError(f"{name} is already registered")

        def register(handler: Handler) -> Handler:
            hints = get_type_hints(handler, include_extras=True)
            returns = hints.get("return")
            model = isinstance(returns, type) and issubclass(returns, BaseModel)
            fields: dict[str, Any] = {}
            wants_context = None
            for parameter in inspect.signature(handler).parameters.values():
                if parameter.name not in hints:
                    raise ValueError(f"{name}: parameter {parameter.name} has no type")
                if hints[parameter.name] is ToolContext:
                    wants_context = parameter.name
                    continue
                default = ... if parameter.default is parameter.empty else parameter.default
                fields[parameter.name] = (hints[parameter.name], default)
            if mutates and "idempotency_key" not in fields:
                raise ValueError(f"{name}: a write tool must take an idempotency_key")
            self._tools[name] = ToolSpec(
                name=name,
                description=description,
                mutates=mutates,
                required_scope=Scope(required_scope),
                handler=handler,
                arguments=create_model(
                    f"{name}_arguments", __config__=ConfigDict(extra="forbid"), **fields
                ),
                injected=frozenset(injected) | ({"idempotency_key"} if mutates else frozenset()),
                max_value=Decimal(max_value) if max_value is not None else None,
                terms=terms,
                connector=connector,
                timeout_seconds=timeout_seconds,
                wants_context=wants_context,
                output=returns if model else None,
                as_task=as_task,
            )
            return handler

        return register

    def install(self, spec: ToolSpec) -> None:
        """Add or replace a tool described elsewhere, such as on an MCP server.

        The scope and the limits are ours, and the same rules hold as for our own.
        """
        if spec.mutates and "idempotency_key" not in spec.input_schema(for_model=False).get(
            "properties", {}
        ):
            raise ValueError(f"{spec.name}: a write tool must take an idempotency_key")
        if spec.max_value is not None and spec.terms is None:
            raise ValueError(f"{spec.name}: a ceiling needs `terms` to measure the call against")
        self._tools[spec.name] = spec
        self._changed()

    # --- What exists, and for whom -------------------------------------------

    @property
    def read_tools(self) -> dict[str, ToolSpec]:
        return {n: t for n, t in self._tools.items() if not t.mutates}

    @property
    def write_tools(self) -> dict[str, ToolSpec]:
        return {n: t for n, t in self._tools.items() if t.mutates}

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def available(self, principal: Principal, caller: Principal | None = None) -> list[ToolSpec]:
        """Tools this principal can use now. A reader's list contains no write tools.

        A tool the caller cannot use is not hidden behind a refusal. It is absent,
        which removes the temptation and the failure together.
        """
        scopes = combined_authority(principal, caller or principal).scopes
        return [
            t
            for t in self._tools.values()
            if t.required_scope in scopes and t.connector not in self._withdrawn
        ]

    def subscribe(self, listener: Callable[[], None]) -> None:
        """Be told when the list of available tools changes."""
        self._listeners.append(listener)

    def on_write(self, listener: Callable[[str, Mapping[str, Any]], None]) -> None:
        """Be told ``(tenant_id, arguments)`` after a write went through."""
        self._write_listeners.append(listener)

    def withdraw(self, connector: str) -> None:
        """Take a broken system's tools away, so nothing chooses a tool that cannot work."""
        if connector not in self._withdrawn:
            self._withdrawn.add(connector)
            self._changed()

    def restore(self, connector: str) -> None:
        if connector in self._withdrawn:
            self._withdrawn.discard(connector)
            self._changed()

    def _changed(self) -> None:
        for listener in self._listeners:
            listener()

    # --- Dispatch ------------------------------------------------------------

    async def dispatch(self, call: ToolCall, context: ToolContext) -> ToolResult:
        """Run one proposed action.

        Anything the model could correct comes back as a result. A policy violation
        is raised, because it is not a conversation.
        """
        started = time.perf_counter()
        with self._tracer.span(
            SpanKind.TOOL_CALL, call.name, call_id=call.call_id, arguments=call.arguments
        ) as span:
            try:
                result = await self._run(call, context, span)
            except PolicyViolation as exc:
                span.fail(f"{exc.rule}: {exc}")
                raise
            except HumanRequired as exc:
                result = self._failed(
                    call, "human_required", str(exc), "Send this line to a person instead."
                )
            except ToolError as exc:
                result = self._failed(call, exc.error_type, str(exc), exc.suggestion)
            except ConflictError:
                result = self._failed(
                    call,
                    "conflict",
                    "the record changed while this was being decided",
                    "Read it again and decide again.",
                )
            except OutcomeUnknown as exc:
                span.set(cause=str(exc))
                result = self._failed(
                    call,
                    "outcome_unknown",
                    "it was sent and no answer came back, so it may already be recorded",
                    "Do not repeat it. Send this line to a person.",
                )
            except (TransientError, TimeoutError) as exc:
                span.set(cause=str(exc))
                state = (
                    "is switched off after repeated failures"
                    if isinstance(exc, CircuitOpen)
                    else "did not answer"
                )
                result = self._failed(
                    call, "unavailable", f"the system behind this tool {state}", "Do not repeat it."
                )
            except PermanentError as exc:
                span.set(cause=str(exc))
                missing = "HTTP 404" in str(exc)
                result = self._failed(
                    call,
                    "not_found" if missing else "refused",
                    "no such record" if missing else "the system refused this request",
                    "Check the identifiers." if missing else "Send this line to a person instead.",
                )
            except ForemanError:
                raise
            except Exception as exc:
                # A bug of ours. The trace gets the detail; the model gets none of it.
                span.set(cause=f"{type(exc).__name__}: {exc}")
                result = self._failed(
                    call, "internal", "the tool failed", "Send this line to a person instead."
                )
            result.latency_ms = round((time.perf_counter() - started) * 1000)
            if not result.ok:
                span.fail(f"{result.error_kind}: {result.error.message if result.error else ''}")
            span.set(
                ok=result.ok,
                error_kind=result.error_kind,
                replayed=result.replayed,
                idempotency_key=result.idempotency_key,
                result=result.content,
            )
            return result

    @staticmethod
    def _failed(call: ToolCall, kind: str, message: str, suggestion: str) -> ToolResult:
        return ToolResult(
            call_id=call.call_id,
            tool=call.name,
            ok=False,
            error_kind=kind,
            error=ToolErrorPayload(error_type=kind, message=message, suggestion=suggestion),
        )

    async def _run(self, call: ToolCall, context: ToolContext, span: ActiveSpan) -> ToolResult:
        spec = self._tools.get(call.name)
        if spec is None:
            names = ", ".join(t.name for t in self.available(context.principal, context.caller))
            raise ToolError(
                f"there is no tool called {call.name}",
                error_type="not_found",
                suggestion=f"Use one of: {names}.",
            )
        span.set(mutates=spec.mutates, connector=spec.connector)
        try:
            arguments = dict(spec.arguments.model_validate(call.arguments))
            terms = spec.terms(arguments) if spec.terms else None
        except ValidationError as exc:
            raise ToolError(
                _explain(exc),
                error_type="validation",
                suggestion="Correct these arguments and call it again.",
            ) from None
        approval = None
        if terms and self._approvals:
            approval = await self._approvals.approval_for(context.principal.tenant_id, terms)
        await self._authorise(spec, context, arguments, terms, approval, span)

        # Kept apart from the arguments, which are audited and must stay plain data.
        supplied: dict[str, Any] = {}
        if spec.wants_context:
            supplied[spec.wants_context] = ToolContext(
                principal=context.principal,
                caller=context.caller,
                run_id=context.run_id,
                already_written=context.already_written,
                earlier_keys=context.earlier_keys,
                approval=approval,
                progress=context.progress,
            )

        async def operation() -> dict[str, Any]:
            async with asyncio.timeout(spec.timeout_seconds):
                output = await spec.handler(**arguments, **supplied)
            body = loads(dumps(output))
            return body if isinstance(body, dict) else {"result": body}

        if not spec.mutates:
            return ToolResult(
                call_id=call.call_id, tool=call.name, ok=True, content=await operation()
            )
        key = str(arguments["idempotency_key"])
        # A key is the caller's own. It cannot reach another tenant's or another tool's.
        owner = f"{context.principal.tenant_id}/{spec.name}"
        try:
            content, replayed = await run_once(
                self._dedupe,
                [f"{owner}/{k}" for k in (key, *context.earlier_keys)],
                operation,
                fingerprint=canonical_dumps(terms.model_dump()) if terms else "",
            )
        except (OutcomeUnknown, TimeoutError) as exc:
            # Not "failed". The log is what somebody reads to find out what was written.
            await self._record(spec, context, arguments, "unknown", type(exc).__name__)
            raise OutcomeUnknown(f"{spec.name}: {exc or 'timed out'}") from exc
        except Exception as exc:
            await self._record(spec, context, arguments, "failed", type(exc).__name__)
            raise
        # The system of record may recognise a write that this process does not.
        replayed = replayed or bool(content.get("replayed"))
        await self._record(spec, context, arguments, "replayed" if replayed else "executed", "")
        for listener in self._write_listeners:
            listener(context.principal.tenant_id, arguments)
        return ToolResult(
            call_id=call.call_id,
            tool=call.name,
            ok=True,
            content=content,
            replayed=replayed,
            idempotency_key=key,
        )

    async def _authorise(
        self,
        spec: ToolSpec,
        context: ToolContext,
        arguments: dict[str, Any],
        terms: LineTerms | None,
        approval: Approval | None,
        span: ActiveSpan,
    ) -> None:
        request = ActionRequest(
            tool=spec.name,
            mutates=spec.mutates,
            required_scope=spec.required_scope,
            arguments=arguments,
            value=terms.value if terms else Decimal(0),
            tool_max_value=spec.max_value,
            idempotency_key=arguments.get("idempotency_key"),
            principal=context.principal,
            caller=context.caller,
            run_id=context.run_id,
            already_written=context.already_written,
            terms=terms,
            approval=approval,
        )
        for guard in (*self._guards, *context.guards):
            verdict = await guard.check(request)
            if verdict.kind is VerdictKind.ALLOW:
                continue
            self._tracer.event(
                SpanKind.GUARDRAIL,
                verdict.guardrail,
                verdict=verdict.kind,
                rule=verdict.rule,
                reason=verdict.reason,
                tool=spec.name,
            )
            if verdict.allows:
                span.set(flagged=verdict.rule)
                continue
            await self._record(spec, context, arguments, _DECISION[verdict.kind], _why(verdict))
            if verdict.kind is VerdictKind.BLOCK:
                raise PolicyViolation(
                    verdict.reason, rule=verdict.rule, principal=context.principal.principal_id
                )
            raise HumanRequired(verdict.reason, rule=verdict.rule)
        if self._controls and spec.mutates:
            off = await self._controls.is_off(f"tool:{spec.name}")
            if spec.required_scope is Scope.WRITE_ORDERS:
                off = off or await self._controls.is_off(WRITES)
            if off:
                await self._record(spec, context, arguments, "human_required", "SWITCHED_OFF")
                raise HumanRequired("an operator has switched this off", rule="SWITCHED_OFF")
        if spec.mutates:
            await self._record(spec, context, arguments, "allowed", "")

    async def _record(
        self,
        spec: ToolSpec,
        context: ToolContext,
        arguments: dict[str, Any],
        decision: str,
        reason: str,
    ) -> None:
        await self._audit.arecord(
            tenant_id=context.principal.tenant_id,
            principal=f"{context.principal.principal_id} for {context.caller.principal_id}",
            action=f"tool:{spec.name}",
            decision=decision,
            reason=reason,
            run_id=context.run_id,
            payload=arguments,
        )


_DECISION = {VerdictKind.BLOCK: "denied", VerdictKind.HUMAN: "human_required"}


def _why(verdict: Verdict) -> str:
    return f"{verdict.guardrail}/{verdict.rule}: {verdict.reason}"
