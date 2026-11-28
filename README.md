🎋 Souzu
=======

A simple service to monitor Bambu printers on the local network and deliver print status notifications to a Slack channel.

On start, Souzu listens for Bambu printer advertisements on the local network. For each printer, if it has a corresponding access code in its config file, it tries to monitor the MQTT stream from the printer.

Souzu does not poll for status reports — it relies on the printer's own MQTT telemetry stream, keeping the load on the printer minimal. It can also send pause, resume, and cancel commands via Slack action buttons.

## Configuration

Put a configuration file in `~/.config/souzu.json`:

```json
{
  "printers": {
    "PRINTER_SERIAL_NUMBER": {
      "access_code": "ACCESS_CODE",
      "filename_prefix": "prefix for log file names (optional)"
    },
    "OTHER_PRINTER_SERIAL_NUMBER": {
      "access_code": "ACCESS_CODE",
      "ip_address": "hardcoded ip address (optional)"
    }
  },
  "slack": {
    "access_token": "SLACK_ACCESS_TOKEN",
    "print_notification_channel": "SOME_CHANNEL_ID",
    "error_notification_channel": "SOME_CHANNEL_ID"
  }
}
```

### Status lights

Souzu can drive a [Kwartzlab 3D printer status light](https://github.com/kwartzlab/Kwartz3dPStatus) controller. Give the controller's address, and give each printer the number that the controller knows it by (1 to 9):

```json
{
  "printers": {
    "PRINTER_SERIAL_NUMBER": {
      "access_code": "ACCESS_CODE",
      "status_light_id": 1
    }
  },
  "status_light": {
    "host": "CONTROLLER_IP_ADDRESS"
  }
}
```

The light shows whether a print is running, and whether someone has claimed it in Slack. Souzu sends the full state again every minute, so the lights recover after the controller restarts. Printers without a `status_light_id` are skipped.

### Editing the config over Slack

With socket mode enabled (both `access_token` and `app_token` set), members of the admin user group (`slack.admin_user_group`, default `3dprinterteam`) can manage the config with a slash command:

- `/souzu config` shows the current config. Secrets are redacted.
- `/souzu config edit` opens an editor. Leave a `<redacted>` placeholder as it is to keep that secret.

A saved change is validated, the previous file is kept as `souzu.json.bak`, and the change is announced in the error notification channel. Under the systemd service, Souzu then restarts to apply it; otherwise restart it manually.

This requires a `/souzu` slash command in the Slack app configuration, which adds the `commands` bot scope. Reinstall the app to the workspace after adding it.

### Printer status board

Souzu keeps a pinned message in the print notification channel that shows which printers are available, and when the next busy printer will be done. It edits the message when a printer changes state, so the updates do not notify anyone. When Souzu stops, it changes the message to say that printer status is unknown.

To pin the message, the Slack app needs the `pins:write` bot scope. Without it, the message still updates, and you can pin it yourself. A channel bookmark that links to the message also makes it easy to find.

With socket mode enabled, `/souzu status` (or a bare `/souzu`) shows the same status as a reply that only you can see.

## Installation

Install [uv](https://github.com/astral-sh/uv).

To install from GitHub:

```sh
uv tool install git+https://github.com/kwartzlab/souzu
```

Then run `souzu monitor` to start the service.

### Updating

Souzu includes a simple self-updater that wraps uv. Run `souzu update` to update to the latest version.

### Systemd service

Souzu includes definitions for several systemd units, which can be installed with `souzu install`.

To enable a service that runs the Souzu monitor service on boot:

```sh
systemctl --user enable souzu-monitor.service
systemctl --user start souzu-monitor.service  # if you want to start the service immediately
```

To enable a service that automatically updates and restarts Souzu, checking for updates every 5 minutes:

```sh
systemctl --user enable --now souzu-update.timer
```

(yes, checking for updates every 5 minutes is excessive, but we're using it as a poor man's continuous deployment)

## Developing

Install [uv](https://github.com/astral-sh/uv).

To install git pre-commit hooks for linting and formatting:

```sh
./install-hooks.sh
```

To run from the source tree:

```sh
uv run souzu
```

To build and install locally:

```sh
./build.sh -i
```

To build and push to a remote host over SSH, assuming the remote host also has `uv` installed:

```sh
./build.sh -p host
```