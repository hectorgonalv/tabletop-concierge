"""Interactive CLI runner supporting persistent sessions and ADK HITL confirmation resume."""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from typing import Any

from google.genai import types

from .agent import create_persistent_runner
from .config.secrets import validate_auth_configuration
from .config.settings import get_settings
from .observability.logging import get_structured_logger, log_structured_event


def _extract_confirmation_request(events: list[Any]) -> dict[str, str] | None:
    """Inspect ADK events for a paused `adk_request_confirmation` function call."""
    for event in events:
        content = getattr(event, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            fc = getattr(part, "function_call", None)
            if fc is not None and getattr(fc, "name", "") == "adk_request_confirmation":
                hint = ""
                args = getattr(fc, "args", None) or {}
                if isinstance(args, dict):
                    tc = args.get("toolConfirmation")
                    if isinstance(tc, dict) and tc.get("hint"):
                        hint = str(tc["hint"])
                    elif args.get("hint"):
                        hint = str(args["hint"])
                return {
                    "approval_id": str(fc.id),
                    "invocation_id": str(event.invocation_id),
                    "hint": hint,
                }
    return None


def _build_confirmation_response(approval_id: str, *, confirmed: bool) -> types.Content:
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=approval_id,
                    name="adk_request_confirmation",
                    response={"confirmed": confirmed},
                )
            )
        ],
    )


def _extract_text_outputs(events: list[Any]) -> list[str]:
    outputs: list[str] = []
    for event in events:
        content = getattr(event, "content", None)
        if content is None or getattr(content, "role", None) != "model":
            continue
        for part in getattr(content, "parts", None) or []:
            if getattr(part, "text", None):
                outputs.append(part.text)
    return outputs


async def run_turn(
    runner: Any,
    *,
    user_id: str,
    session_id: str,
    prompt: str,
    auto_confirm: bool | None = None,
) -> list[str]:
    """Execute one user turn and handle HITL `adk_request_confirmation` pauses cleanly."""
    events: list[Any] = []
    message = types.Content(role="user", parts=[types.Part.from_text(text=prompt)])

    async for event in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=message,
    ):
        events.append(event)

    max_confirmations = 5
    handled = 0
    latest_batch = events
    while (approval := _extract_confirmation_request(latest_batch)) is not None:
        if handled >= max_confirmations:
            break
        handled += 1
        if auto_confirm is None:
            hint = approval["hint"] or "Approve this high-stakes action?"
            sys.stdout.write(f"\n[HITL Confirmation Required] {hint} [y/N]: ")
            sys.stdout.flush()
            answer = sys.stdin.readline().strip().lower()
            confirmed = answer in {"y", "yes"}
        else:
            confirmed = auto_confirm

        resume_events: list[Any] = []
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=_build_confirmation_response(
                approval["approval_id"], confirmed=confirmed
            ),
            invocation_id=approval["invocation_id"],
        ):
            resume_events.append(event)
        events.extend(resume_events)
        latest_batch = resume_events

    return _extract_text_outputs(events)


async def _interactive_loop(session_id: str, user_id: str) -> None:
    settings = get_settings()
    logger = get_structured_logger("cli")
    auth_mode = validate_auth_configuration(settings)
    log_structured_event(logger, "startup_auth_verified", "Validated auth config.", mode=auth_mode)

    runner, consolidator, _ = create_persistent_runner(settings)
    existing = await runner.session_service.get_session(
        app_name="tabletop_concierge", user_id=user_id, session_id=session_id
    )
    if existing is None:
        await runner.session_service.create_session(
            app_name="tabletop_concierge", user_id=user_id, session_id=session_id
        )

    sys.stdout.write(
        f"Tabletop Concierge ready (session={session_id}, auth={auth_mode}). "
        "Type 'exit' to quit.\n"
    )
    try:
        while True:
            sys.stdout.write("\nYou > ")
            sys.stdout.flush()
            line = sys.stdin.readline()
            if not line:
                break
            query = line.strip()
            if query.lower() in {"exit", "quit"}:
                break
            if not query:
                continue
            replies = await run_turn(
                runner, user_id=user_id, session_id=session_id, prompt=query
            )
            for reply in replies:
                sys.stdout.write(f"\nConcierge > {reply}\n")
    finally:
        await consolidator.flush()


def cli() -> None:
    parser = argparse.ArgumentParser(description="Run the Tabletop Concierge ADK CLI.")
    parser.add_argument(
        "--session-id",
        default=f"game_night_{uuid.uuid4().hex[:8]}",
        help="Persistent SQLite session ID to start or resume.",
    )
    parser.add_argument("--user-id", default="default_host", help="Host user identifier.")
    args = parser.parse_args()
    asyncio.run(_interactive_loop(session_id=args.session_id, user_id=args.user_id))


if __name__ == "__main__":
    cli()
