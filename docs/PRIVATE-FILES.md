# What GitHub does not have, and how to get it back

GitHub holds the code, docs, Dockerfile and ops scripts. The items below are
kept off GitHub on purpose (see `.gitignore`) because they hold credentials,
phone numbers, Signal keys, or live state. **This file never contains the
values themselves.** It only says what each item is and where to get it.

## First choice: the backup USB

Every nightly snapshot on the encrypted backup drive (`SACLINE-BACKUP`)
contains the whole project folder, including every item below. `ops/backup.sh`
refuses to finish a snapshot unless `.env`, `config/priests.yaml`,
`data/state.json` and `signal-cli-data/` are inside it. Follow
`ops/RESTORE.md`. You need the drive's **passphrase** (written down when
the drive was set up; keep it with the parish's other important papers, not in
this repo).

## If the USB is lost too: rebuild each item by hand

| Item | What it holds | How to recreate it |
|---|---|---|
| `.env` | All settings and credentials | Copy `.env.example` to `.env` and fill in each line as below. |
| `RC_CLIENT_ID`, `RC_CLIENT_SECRET`, `RC_JWT`, `RC_SERVER_URL` | RingCentral app login | RingCentral Developer Console, under the parish's app. Make a new JWT credential for the admin user if the old one is gone. |
| `RC_MAIN_EXTENSION_ID`, `RC_ANSWERING_RULE_ID`, `RC_STATE_RULE_ID` | Which RingCentral extension and call rules the bot changes | Look them up in the RingCentral admin portal or with the API (see `README.md`). Not secret, but specific to the parish account. |
| `SIGNAL_BOT_NUMBER` | The bot's own Signal phone number | The parish number that the bot's Signal account is registered to. |
| `SMTP_*`, `ALERT_EMAIL_TO` | Email alerts | The sending mailbox's app password (made in that email account's security settings) and the address alerts go to. |
| `WEB_ADMIN_USERNAME`, `WEB_ADMIN_PASSWORD`, `FLASK_SECRET_KEY` | Dashboard login (dashboard is switched off) | Pick new ones. Make the secret key with `python3 -c "import secrets; print(secrets.token_hex(32))"`. |
| `TAILSCALE_IP` | The new machine's own Tailscale address | Run `tailscale ip -4` on the new machine (see `docs/MIGRATION.md`). |
| `config/priests.yaml` | The priests: names, Signal numbers, day off, order | Copy `config/priests.example.yaml` and fill it in from the parish priest list. |
| `config/former-priests.yaml` | Names for priests who have left, so old call-log entries still show a name (last 4 digits mapped to a name) | Optional. Without it, old entries show digits only. |
| `config/known-callers.yaml` | Labels for regular callers in the call log | Optional. Without it, callers show as numbers. |
| `config/staff-titles.yaml` | Staff titles used in call-log labels | Optional. |
| `data/` | Live state: whose turn it is, day-off overrides, vacations, call history | Starts empty and the bot rebuilds it. Rotation position, vacations, and history are lost; set the current rotation and any vacations again through Signal. |
| `signal-cli-data/` | The bot's Signal account keys | Cannot be recreated. Register or link the bot number again with signal-cli (see `docs/MIGRATION.md` and `docs/TROUBLESHOOTING.md`). Priests will see a "safety number changed" notice once. |

## Rules

- Never commit any of these files, and never paste their contents into an
  issue, chat, or this document.
- After rebuilding by hand, run `pytest` and then a test call before telling
  the priests the line is back.
