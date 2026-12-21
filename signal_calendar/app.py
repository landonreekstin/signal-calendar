"""signal-calendar: propose calendar events from Signal chats, add them on 👍.

Three network peers, and nothing else:
  signal-cli  (SSE in, JSON-RPC `send` out: only ever to lando's own Note to Self)
  Ollama      (one /api/chat call per conversation, no tools, JSON schema output)
  Radicale    (one CalDAV PUT per approved event, If-None-Match: *, never overwrite)
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from . import core
from .store import Store, now_s

log = logging.getLogger("signal-calendar")


@dataclass
class Config:
    signal_url: str
    account: str
    ollama_url: str
    model: str
    caldav_collection_url: str  # e.g. http://127.0.0.1:5232/lando/personal/
    # Optional: in the NixOS setup a localhost gatekeeper adds the credentials, so the
    # service itself holds none and cannot reach Radicale except through it.
    caldav_user: str | None
    caldav_password: str | None
    tz: ZoneInfo
    state_dir: str
    min_confidence: float = 0.7
    debounce: int = 600
    keep_seconds: int = 48 * 3600
    proposal_ttl: int = 48 * 3600

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ

        def need(k: str) -> str:
            v = e.get(k, "").strip()
            if not v:
                sys.exit(f"signal-calendar: {k} is not set")
            return v

        url = need("CALDAV_COLLECTION_URL")
        return cls(
            signal_url=need("SIGNAL_URL").rstrip("/"),
            account=need("SIGNAL_ACCOUNT"),
            ollama_url=need("OLLAMA_URL").rstrip("/"),
            model=need("OLLAMA_MODEL"),
            caldav_collection_url=url if url.endswith("/") else url + "/",
            caldav_user=e.get("CALDAV_USER") or None,
            caldav_password=e.get("RADICALE_PASSWORD") or None,
            tz=ZoneInfo(need("TIMEZONE")),
            state_dir=need("STATE_DIRECTORY").split(":")[0],
            min_confidence=float(e.get("MIN_CONFIDENCE", "0.7")),
            debounce=int(e.get("DEBOUNCE_SECONDS", "600")),
        )


class SignalClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.http = httpx.Client(timeout=30)
        self.self_ids: set[str] = {cfg.account}

    def learn_own_uuid(self) -> None:
        """Add lando's own ACI to the set of ids that mean "me" (events often carry only UUIDs)."""
        try:
            res = self.rpc("listAccounts", {})
            # The account's own UUID, if signal-cli reports it.
            for acc in res or []:
                if isinstance(acc, dict) and acc.get("number") == self.cfg.account and acc.get("uuid"):
                    self.self_ids.add(acc["uuid"])
        except Exception as exc:  # noqa: BLE001 - best effort
            log.debug("listAccounts failed: %s", exc)

    def rpc(self, method: str, params: dict) -> object:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        r = self.http.post(f"{self.cfg.signal_url}/api/v1/rpc", json=body)
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            raise RuntimeError(f"signal-cli {method}: {data['error']}")
        return data.get("result")

    def note_to_self(self, text: str) -> int:
        """Send to Note to Self. The recipient is fixed here, never taken from model output."""
        res = self.rpc("send", {"account": self.cfg.account, "noteToSelf": True, "message": text})
        ts = res.get("timestamp") if isinstance(res, dict) else None
        if not isinstance(ts, int):
            raise RuntimeError(f"signal-cli send returned no timestamp: {res!r}")
        return ts

    def events(self, stop: threading.Event):
        """Yield parsed JSON objects from the SSE stream, reconnecting forever."""
        backoff = 2
        url = f"{self.cfg.signal_url}/api/v1/events"
        while not stop.is_set():
            try:
                with httpx.stream(
                    "GET", url, params={"account": self.cfg.account},
                    timeout=httpx.Timeout(10, read=None),
                ) as r:
                    r.raise_for_status()
                    log.info("listening on signal-cli events")
                    backoff = 2
                    data: list[str] = []
                    for line in r.iter_lines():
                        if stop.is_set():
                            return
                        if line.startswith("data:"):
                            data.append(line[5:].lstrip())
                        elif line == "" and data:
                            try:
                                yield json.loads("\n".join(data))
                            except json.JSONDecodeError:
                                pass
                            data = []
            except Exception as exc:  # noqa: BLE001
                log.warning("signal-cli event stream: %s; retrying in %ss", exc, backoff)
                stop.wait(backoff)
                backoff = min(backoff * 2, 60)


class Ollama:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.http = httpx.Client(timeout=httpx.Timeout(10, read=300))

    def extract(self, prompt: str) -> object:
        body = {
            "model": self.cfg.model,
            "stream": False,
            "format": core.EVENT_SCHEMA,
            "options": {"temperature": 0},
            # gpt-oss takes a reasoning level; other thinking models take a bool.
            "think": "medium" if self.cfg.model.startswith("gpt-oss") else True,
            "messages": [
                {"role": "system", "content": core.SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            # No "tools": the model can only answer with JSON.
        }
        r = self.http.post(f"{self.cfg.ollama_url}/api/chat", json=body)
        r.raise_for_status()
        return r.json().get("message", {}).get("content", "")


class CalDAV:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        auth = (cfg.caldav_user, cfg.caldav_password) if cfg.caldav_user and cfg.caldav_password else None
        self.http = httpx.Client(timeout=30, auth=auth)

    def create(self, uid: str, ics: str) -> str:
        """PUT one new event. Returns 'added', 'exists', or raises."""
        url = f"{self.cfg.caldav_collection_url}{uid}.ics"
        r = self.http.put(
            url,
            content=ics.encode(),
            headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"},
        )
        if r.status_code in (200, 201, 204):
            return "added"
        if r.status_code == 412:
            return "exists"
        raise RuntimeError(f"CalDAV PUT {r.status_code}: {r.text[:200]}")


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.store = Store(os.path.join(cfg.state_dir, "state.sqlite3"))
        self.signal = SignalClient(cfg)
        self.ollama = Ollama(cfg)
        self.caldav = CalDAV(cfg)
        self.stop = threading.Event()

    # -- inbound ------------------------------------------------------------------

    def listen(self) -> None:
        self.signal.learn_own_uuid()
        for event in self.signal.events(self.stop):
            try:
                item = core.parse_event(event, self.signal.self_ids)
                if isinstance(item, core.ChatMessage):
                    self.store.add_message(item.peer, item.peer_name, item.ts, item.from_me, item.text, now_s())
                elif isinstance(item, core.Reaction):
                    self.on_reaction(item)
            except Exception:  # noqa: BLE001
                log.exception("handling an event failed")

    def on_reaction(self, r: core.Reaction) -> None:
        verdict = core.reaction_verdict(r.emoji)
        if verdict is None:
            return
        p = self.store.pending_by_note(r.target_ts)
        if p is None:
            return
        if verdict == "skip":
            self.store.set_status(p.id, "skipped")
            log.info("proposal %s skipped", p.id)
            return
        try:
            result = self.caldav.create(p.uid, p.ics)
        except Exception as exc:  # noqa: BLE001
            log.error("adding proposal %s failed: %s", p.id, exc)
            self.safe_note(f"⚠️ Couldn't add \"{p.title}\" to the calendar. React 👍 again to retry.")
            return
        self.store.set_status(p.id, "added")
        log.info("proposal %s %s", p.id, result)
        self.safe_note(f"✓ Added \"{p.title}\" to your calendar.")

    def safe_note(self, text: str) -> None:
        try:
            self.signal.note_to_self(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("Note to Self failed: %s", exc)

    # -- the periodic work ----------------------------------------------------------

    def tick(self) -> None:
        now = now_s()
        self.store.expire(now, self.cfg.keep_seconds, self.cfg.proposal_ttl)
        for peer, name in self.store.due_peers(now, self.cfg.debounce):
            self.evaluate(peer, name or "Them", now)

    def evaluate(self, peer: str, name: str, now: int) -> None:
        lines = self.store.transcript(peer)
        if not lines or not any(core.mentions_time(t) for _, _, t in lines):
            self.store.mark_done(peer)
            return
        local_now = datetime.now(self.cfg.tz)
        prompt = core.build_prompt(name, lines, local_now)
        try:
            raw = self.ollama.extract(prompt)
        except Exception as exc:  # noqa: BLE001
            # gaming-pc off or busy: keep the chat queued and try again later.
            log.info("LLM unavailable (%s); will retry %s later", exc, peer[:8])
            self.store.retry_later(peer, now + 900)
            return
        proposals = core.validate(raw, self.cfg.tz, local_now, self.cfg.min_confidence)
        self.store.mark_done(peer)
        quote = next((t for _, me, t in reversed(lines) if not me), "")
        for p in proposals:
            start = p.start_epoch(self.cfg.tz)
            if self.store.is_duplicate(peer, start):
                continue
            uid = core.new_uid()
            desc = f"From a Signal chat with {name}. Added by signal-calendar."
            pid = self.store.add_proposal(peer, p.title, start, core.to_ics(p, uid, desc, local_now), uid, now)
            try:
                note_ts = self.signal.note_to_self(core.proposal_text(p, name, quote))
            except Exception as exc:  # noqa: BLE001
                log.warning("sending proposal %s failed: %s", pid, exc)
                self.store.set_status(pid, "failed")
                continue
            self.store.set_sent(pid, note_ts)
            log.info("proposed %s for %s", pid, peer[:8])

    def run(self) -> None:
        threading.Thread(target=self.listen, name="listen", daemon=True).start()
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("tick failed")
            self.stop.wait(60)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(message)s")
    # httpx logs every request URL at INFO, and the events URL carries the phone number.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    app = App(Config.from_env())
    signal.signal(signal.SIGTERM, lambda *_: app.stop.set())
    app.run()


if __name__ == "__main__":
    main()
