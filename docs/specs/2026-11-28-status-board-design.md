# Printer Status Board Design

## Overview

Members want to see which printers are free, and when the next busy printer will be free, without reading back through the notification channel. Souzu keeps one status message in the print notification channel, pins it, and edits it in place when a printer changes state. A `/souzu status` slash command shows the same content as an ephemeral reply.

## Background

Slack has no clean place for a bot to show live status in a channel:

- A channel topic change posts a notice in the channel each time.
- A message edit posts no notice and sends no notification. A pin posts a notice once.

So the board is one bot-owned message that is pinned once and then only edited. Members can also add a channel bookmark that links to the message.

The space's policy is that any member can take a completed print off the bed. So a printer is available as soon as its print ends, whatever the claim state.

## Content

```
:large_green_circle: 2 of 3 printers available
:white_check_mark: Alpha: available
:progress_bar: Bravo: printing, done around 3:30 PM
:white_check_mark: Charlie: available
Updated 2:14 PM
```

When no printer is available, the summary line names the earliest ETA: `:red_circle: All printers busy. Next one done around 3:30 PM`. A paused print has no ETA, so if all printers are busy and none has an ETA, the summary only says that all printers are busy.

- A printer with no current job is available. A running job shows its ETA. A paused job shows `:warning: paused`.
- Times use Slack's `<!date^…>` token, so each member sees their own local time and the text does not go stale between edits. ETAs are rounded with the same rules as the thread messages. As in the thread messages, ETAs eight hours or more away also show the day.
- The board shows no owners. A mention that an edit adds can notify the user, and the board must not send notifications.
- Printers are sorted by name. The board shows only the printers that Souzu has discovered.

## Architecture

### `src/souzu/status_board.py` (new)

`StatusBoard` holds a reference to each printer's `(BambuDevice, PrinterState)` and owns the Slack message.

- `register(device, state)` adds a printer and marks the board dirty.
- `changed()` marks the board dirty. It is synchronous and cheap, so the job tracker can call it after each state transition.
- `render()` gives the fallback text and the Block Kit blocks. `/souzu status` uses it too.
- `start()` starts a task that waits until the board is dirty, waits 2 seconds more so that changes that arrive together (for example, all printers loading their state at startup) give one edit, then publishes. If the rendered content (without the "Updated" line) is the same as the last published content, it makes no API call. If a publish fails, the task tries again after 60 seconds.
- `stop()` cancels the task and waits for it, then edits the message to say that Souzu is not running and printer status is unknown. `monitor()` calls it on shutdown, so a stopped service does not leave a board that says printers are available. The task is not part of the `wait()` in `monitor()`, so an error in the board cannot stop the monitor.

### Message lifecycle

The board stores the message's channel and `ts` in `$XDG_STATE_HOME/souzu/status_board.json`, so a restart edits the same message.

On publish:

1. If there is a stored message in the configured channel, edit it.
2. If the edit fails with `message_not_found`, `cant_update_message` or `edit_window_closed` (for example, someone deleted the message), or if there is no stored message or the configured channel changed, post a new message and pin it.
3. Other edit errors are logged, and the task tries again later. It does not post a new message, because the error can be transient and a second board would be noise.

Pinning needs the `pins:write` scope. If the pin fails, Souzu logs a warning and continues; the message still updates.

### Changes to existing code

- `SlackApiError` gets an `error` attribute with Slack's error code, so callers can tell a deleted message from a transient failure.
- `SlackClient.pin_message(channel, ts)` calls `pins.add`. It ignores `already_pinned`.
- `round_eta()` in `job_tracking` gives the rounded ETA and whether to show the day. `_format_eta` and the board both use it.
- `monitor_printer_status` takes an optional `StatusBoard`. It registers its state after it loads the state file, and calls `changed()` after each report that causes a transition.
- `monitor()` creates the board, calls `start()` before the printer tasks start, and calls `stop()` on shutdown.
- The `/souzu` command handler gets `status` as a subcommand, available to all users. A bare `/souzu` also shows status.

## Limitations

- A printer that loses its MQTT connection while idle still shows as available. The job tracker does not see connection changes today.
- ETAs come from the estimate at print start or resume, as in the thread messages. The board does not follow later estimate changes from the printer.
