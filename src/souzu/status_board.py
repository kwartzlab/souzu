"""A pinned Slack message that shows which printers are available."""

import json
import logging
from asyncio import CancelledError, Event, Task, create_task, sleep
from contextlib import suppress
from datetime import datetime
from typing import Any

from anyio import Path as AsyncPath
from attrs import frozen
from xdg_base_dirs import xdg_state_home

from souzu.bambu.discovery import BambuDevice
from souzu.config import CONFIG
from souzu.job_tracking import (
    JobState,
    PrinterState,
    _format_date_time,
    _format_time,
    round_eta,
)
from souzu.slack.client import SlackApiError, SlackClient

_STATE_FILE = AsyncPath(xdg_state_home() / "souzu" / "status_board.json")

# Edit errors after which the message cannot be edited again, so a new message
# replaces it. Other errors can be transient, and a new message would be spam.
_REPLACE_ON_ERRORS = frozenset(
    {"message_not_found", "cant_update_message", "edit_window_closed"}
)

_DEBOUNCE_SECONDS = 2.0
_RETRY_SECONDS = 60.0

_OFFLINE_TEXT = ":zzz: Souzu is not running, so printer status is unknown."


@frozen
class _BoardMessage:
    channel: str
    ts: str


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _slack_date(time: datetime, token_format: str, fallback: str) -> str:
    """Format a time that each Slack client shows in its user's own timezone."""
    return f"<!date^{int(time.timestamp())}^{token_format}|{fallback}>"


def _slack_eta(eta: datetime) -> str:
    rounded_eta, far = round_eta(eta)
    if far:
        return _slack_date(
            rounded_eta,
            "{date_short_pretty} at {time}",
            _format_date_time(rounded_eta),
        )
    return _slack_date(rounded_eta, "{time}", _format_time(rounded_eta))


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


class StatusBoard:
    """A Slack message that shows the status of each printer.

    The message is posted and pinned once, then edited when a printer changes
    state. Edits do not notify channel members.
    """

    def __init__(
        self,
        slack: SlackClient,
        state_file: AsyncPath = _STATE_FILE,
        debounce_seconds: float = _DEBOUNCE_SECONDS,
        retry_seconds: float = _RETRY_SECONDS,
    ) -> None:
        self._slack = slack
        self._state_file = state_file
        self._debounce_seconds = debounce_seconds
        self._retry_seconds = retry_seconds
        self._printers: dict[str, tuple[BambuDevice, PrinterState]] = {}
        self._dirty = Event()
        self._message: _BoardMessage | None = None
        self._published: list[dict[str, Any]] | None = None
        self._task: Task[None] | None = None

    def register(self, device: BambuDevice, state: PrinterState) -> None:
        """Show a printer on the board. The board reads ``state`` when it renders."""
        self._printers[device.device_id] = (device, state)
        self.changed()

    def changed(self) -> None:
        """Mark the board for an update soon."""
        self._dirty.set()

    def _content(self) -> tuple[str, list[dict[str, Any]]]:
        """Return the fallback text and the blocks, without the update time."""
        printers = sorted(
            self._printers.values(), key=lambda p: p[0].device_name.casefold()
        )
        if not printers:
            text = "No printers found yet."
            return text, [_section(text)]

        lines: list[str] = []
        available = 0
        offline = 0
        etas: list[datetime] = []
        for device, state in printers:
            name = f"*{_escape(device.device_name)}*"
            job = state.current_job
            if state.connection is None or not state.connection.connected:
                offline += 1
                lines.append(f":electric_plug: {name}: offline")
            elif job is None:
                available += 1
                lines.append(f":white_check_mark: {name}: available")
            elif job.state == JobState.PAUSED:
                lines.append(f":warning: {name}: paused")
            elif job.eta is not None:
                etas.append(job.eta)
                lines.append(
                    f":progress_bar: {name}: printing, "
                    f"done around {_slack_eta(job.eta)}"
                )
            else:
                lines.append(f":progress_bar: {name}: printing")

        total = len(printers)
        if available:
            plural = "" if total == 1 else "s"
            text = f"{available} of {total} printer{plural} available"
            summary = f":large_green_circle: *{text}*"
        else:
            if offline == total:
                text = "All printers offline"
            elif offline:
                text = "No printers available"
            else:
                text = "All printers busy"
            summary = f":red_circle: *{text}.*"
            if etas:
                summary += f" Next one done around {_slack_eta(min(etas))}"
        return f"Printer status: {text}", [
            _section(summary),
            _section("\n".join(lines)),
        ]

    def render(self) -> tuple[str, list[dict[str, Any]]]:
        """Return the fallback text and the blocks of the board as of now."""
        text, blocks = self._content()
        now = datetime.now(tz=CONFIG.timezone)
        updated = _slack_date(
            now, "{date_short_pretty} at {time}", _format_date_time(now)
        )
        context = {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"Updated {updated}"}],
        }
        return text, [*blocks, context]

    def start(self) -> None:
        """Start a task that updates the Slack message when the board changes."""
        self._task = create_task(self._run())

    async def stop(self) -> None:
        """Stop the update task, then edit the message to say status is unknown."""
        if self._task is not None:
            self._task.cancel()
            with suppress(CancelledError):
                await self._task
            self._task = None
        await self._mark_offline()

    async def _run(self) -> None:
        self._message = await self._load()
        while True:
            await self._dirty.wait()
            # Wait for more changes, so that changes that come together (for
            # example, when all printers load their state) give one edit.
            await sleep(self._debounce_seconds)
            self._dirty.clear()
            try:
                await self._publish()
            except Exception:
                logging.exception("Failed to update the status board")
                await sleep(self._retry_seconds)
                self._dirty.set()

    async def _publish(self) -> None:
        """Edit the Slack message to show the board, or post it if necessary."""
        channel = CONFIG.slack.print_notification_channel
        if channel is None:
            return
        message = (
            self._message
            if self._message and self._message.channel == channel
            else None
        )
        _, content = self._content()
        if message is not None and content == self._published:
            return
        text, blocks = self.render()

        if message is not None:
            try:
                await self._slack.edit_message(channel, message.ts, text, blocks=blocks)
            except SlackApiError as e:
                if e.error not in _REPLACE_ON_ERRORS:
                    raise
                logging.warning(
                    f"Cannot edit the status board message ({e.error}), "
                    "posting a new one"
                )
            else:
                self._published = content
                return

        ts = await self._slack.post_to_channel(channel, text, blocks=blocks)
        if ts is None:
            return
        self._message = _BoardMessage(channel=channel, ts=ts)
        self._published = content
        await self._save()
        try:
            await self._slack.pin_message(channel, ts)
        except SlackApiError as e:
            logging.warning(f"Failed to pin the status board message: {e}")

    async def _mark_offline(self) -> None:
        if self._message is None:
            return
        try:
            await self._slack.edit_message(
                self._message.channel,
                self._message.ts,
                _OFFLINE_TEXT,
                blocks=[_section(_OFFLINE_TEXT)],
            )
        except SlackApiError as e:
            logging.warning(f"Failed to mark the status board offline: {e}")
        self._published = None

    async def _load(self) -> _BoardMessage | None:
        try:
            if not await self._state_file.exists():
                return None
            data = json.loads(await self._state_file.read_text())
            return _BoardMessage(channel=data["channel"], ts=data["ts"])
        except (OSError, ValueError, KeyError, TypeError):
            logging.exception(f"Failed to load {self._state_file}")
            return None

    async def _save(self) -> None:
        if self._message is None:
            return
        data = {"channel": self._message.channel, "ts": self._message.ts}
        try:
            await self._state_file.parent.mkdir(parents=True, exist_ok=True)
            await self._state_file.write_text(json.dumps(data))
        except OSError:
            logging.exception(f"Failed to save {self._state_file}")
