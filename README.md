# signal-calendar

Watches your Signal 1:1 chats (through a `signal-cli` linked device) for plans with a time
attached, and proposes them in **Note to Self**:

> 📅 Climbing with Sam: Sat 02 Jan, 19:00–21:00 @ Movement
> From Sam: "climb saturday 7pm at movement?"
> React 👍 to add it to your calendar, 👎 to skip.

👍 adds the event to one CalDAV calendar (built for Radicale). 👎 or no reaction within
48 h means nothing happens.

## What it can and cannot do

- **Reads:** 1:1 text messages, including the ones you send. It ignores groups, stories,
  attachments and Note to Self text.
- **Model:** a local Ollama model, called with a JSON schema and **no tools**. The chat is
  passed as data to classify, and code validates every field the model returns. The time
  must be in the next year, and titles are cleaned and capped. Messages with no time words
  never reach the model.
- **Writes:**
  1. A Signal message to **your own Note to Self**. The recipient is fixed in code.
  2. After your 👍, one CalDAV `PUT` with `If-None-Match: *`, so it never overwrites. It
     never deletes.

  Don't rely on the code alone for that. CalDAV servers such as Radicale have no
  create-only permission: write access includes DELETE. Put a proxy in front that holds the
  credentials and passes only `PUT` + `If-None-Match: *` to the one calendar, and give
  this service no password. The NixOS module in lando's config does exactly that.
- **Keeps:** chat text for 48 h in a local SQLite file, then deletes it.

## Configuration (environment)

| Variable | Example |
|---|---|
| `SIGNAL_URL` | `http://127.0.0.1:8686` (signal-cli `daemon --http`) |
| `SIGNAL_ACCOUNT` | `+15551234567` |
| `OLLAMA_URL`, `OLLAMA_MODEL` | `http://10.10.0.11:11434`, `gpt-oss:20b` |
| `CALDAV_COLLECTION_URL` | `http://127.0.0.1:5232/lando/personal/` |
| `CALDAV_USER`, `RADICALE_PASSWORD` | optional: leave unset when a proxy adds the credentials (recommended, see below) |
| `TIMEZONE` | `America/Chicago` |
| `STATE_DIRECTORY` | set by systemd's `StateDirectory=` |
| `MIN_CONFIDENCE`, `DEBOUNCE_SECONDS` | `0.7`, `600` |

## Tests

```
python -m unittest discover -s tests
```
