"""Scrobble tools — pending plays and Last.fm submission."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from pydantic import Field

from clickwheel import actions
from clickwheel.config import Config
from clickwheel.db import Database
from clickwheel.mcp._runtime import (
    MUTATION_OPEN_WORLD,
    READ_ONLY,
    format_count,
    mcp,
    open_session,
    render,
)
from clickwheel.mcp.models import ScrobbleRecord, SubmitScrobblesResult


@contextmanager
def _scrobble_session() -> Iterator[tuple[Config, Database]]:
    try:
        with open_session() as session:
            yield session
    except actions.ScrobbleCacheError as exc:
        raise ToolError(str(exc)) from exc


def _held_message(count: int) -> str:
    if not count:
        return ""
    return (
        f" {count} unconfirmed listens. Check Last.fm history. "
        "Clickwheel holds these listens to prevent duplicates."
    )


@mcp.tool(title="Get pending scrobbles", annotations=READ_ONLY)
def get_pending_scrobbles() -> Annotated[CallToolResult, list[ScrobbleRecord]]:
    """Cached iPod plays that haven't yet been submitted to Last.fm. Each
    entry has `artist`, `title`, `album`, `timestamp` (unix seconds), and
    `duration_seconds`.

    When to use: the user asks what's pending, or before deciding whether
    to call `submit_scrobbles`.

    After this: `submit_scrobbles` to push them, optionally with
    `dry_run=true` first to preview.
    """
    with _scrobble_session() as (_cfg, db):
        result = actions.read_pending_scrobbles(db)
        held = _held_message(actions.unconfirmed_scrobbles(db))
        if not result:
            return render(
                "No pending scrobbles. Connect the iPod and call "
                "`submit_scrobbles` to pull recent plays." + held,
                result,
            )
        text = (
            f"{format_count(len(result), 'scrobble')} pending. "
            "Call `submit_scrobbles` to push to Last.fm."
        )
        return render(text + held, result)


@mcp.tool(title="Submit scrobbles", annotations=MUTATION_OPEN_WORLD)
def submit_scrobbles(
    dry_run: Annotated[
        bool,
        Field(
            description=(
                "If true, just count what would be sent without actually "
                "submitting to Last.fm."
            ),
        ),
    ] = False,
) -> Annotated[CallToolResult, SubmitScrobblesResult]:
    """Pull recent plays from the iPod and submit them to Last.fm.

    Workflow inside this one tool:
    1. Reads the iPod for any new plays (caching them in the local DB).
    2. Submits all unsent scrobbles to Last.fm in batches of 50.
    3. Returns counts.

    Requires both the iPod to be mounted (to pick up new plays) and Last.fm
    to be configured (api key, secret, session key in
    ~/.clickwheel/config.yaml). The CLI's `clickwheel scrobble --auth` runs
    one-time setup.

    When to use: the user wants to update Last.fm with their iPod listening
    history. Don't run repeatedly in a session — once submitted, scrobbles
    are flagged and won't re-send.

    After a successful submission, offer to eject the iPod. If submissions
    failed, surface that count in plain language ("3 scrobbles couldn't
    send right now — they'll retry next time").
    """
    with _scrobble_session() as (cfg, db):
        plays_status = actions.collect_ipod_plays(cfg, db)

        if dry_run:
            pending = actions.read_pending_scrobbles(db)
            held = actions.unconfirmed_scrobbles(db)
            data = {
                "unconfirmed": held,
                "dry_run": True,
                "plays_found_on_ipod": plays_status["plays_found"],
                "newly_cached": plays_status["new_cached"],
                "pending_total": len(pending),
                "oldest_age_days": plays_status["oldest_age_days"],
            }
            text = (
                f"Dry run: {format_count(len(pending), 'scrobble')} ready, "
                f"{plays_status['new_cached']} newly cached from iPod. "
                "Re-run without dry_run to actually send."
            )
            return render(text + _held_message(held), data)

        result = actions.submit_pending_scrobbles(cfg, db)

        if result.unconfirmed:
            text = (
                f"Sent {result.submitted}, {result.failed} failed. "
                f"{result.remaining_pending} still pending."
                + _held_message(result.unconfirmed)
            )
        elif result.submitted > 0 and result.failed == 0:
            text = (
                f"Submitted {format_count(result.submitted, 'scrobble')} "
                "to Last.fm. Offer to eject the iPod when the user is "
                "ready to unplug."
            )
        elif result.submitted == 0 and result.failed == 0:
            text = "No scrobbles to submit."
        else:
            text = (
                f"Sent {result.submitted}, but {result.failed} failed. "
                f"{result.remaining_pending} still pending — try again later."
            )

        data = {
            "unconfirmed": result.unconfirmed,
            "submitted": result.submitted,
            "failed": result.failed,
            "remaining_pending": result.remaining_pending,
            "newly_cached": plays_status["new_cached"],
            "plays_found_on_ipod": plays_status["plays_found"],
        }
        return render(text, data)
