"""Google Calendar through Google's Calendar API (OAuth on your own Google Cloud project).

One-time setup: `python -m home_agent google-auth` (see README). The token is stored in ~/.home-agent/.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import HOME_DIR

SCOPES = ["https://www.googleapis.com/auth/calendar.events", "https://www.googleapis.com/auth/calendar.readonly"]
CLIENT_SECRET = HOME_DIR / "google_client_secret.json"
TOKEN = HOME_DIR / "google_token.json"


def authorize() -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not CLIENT_SECRET.exists():
        raise SystemExit(f"Put your OAuth client file at {CLIENT_SECRET} first (see README).")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
    creds = flow.run_local_server(port=0)
    TOKEN.write_text(creds.to_json())
    TOKEN.chmod(0o600)
    print(f"Saved Google token to {TOKEN}")


def available() -> bool:
    return TOKEN.exists()


class Calendar:
    def __init__(self, tz: str):
        self.tz = ZoneInfo(tz)
        self._svc = None

    def _service(self):
        if self._svc is None:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
            if not creds.valid and creds.refresh_token:
                creds.refresh(Request())
                Path(TOKEN).write_text(creds.to_json())
            self._svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._svc

    def _dt(self, s: str) -> datetime:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=self.tz)

    def _list(self, start: str, end: str, calendar_id: str, query: str | None) -> str:
        res = self._service().events().list(
            calendarId=calendar_id, timeMin=self._dt(start).isoformat(), timeMax=self._dt(end).isoformat(),
            singleEvents=True, orderBy="startTime", maxResults=100, q=query or None,
        ).execute()
        lines = []
        for ev in res.get("items", []):
            s = ev["start"].get("dateTime", ev["start"].get("date"))
            e = ev["end"].get("dateTime", ev["end"].get("date"))
            loc = f" @ {ev['location']}" if ev.get("location") else ""
            lines.append(f"- {s} → {e}: {ev.get('summary', '(no title)')}{loc} [id {ev['id']}]")
        return "\n".join(lines) or "No events in that range."

    def _free(self, start: str, end: str, min_minutes: int) -> str:
        s, e = self._dt(start), self._dt(end)
        body = {"timeMin": s.isoformat(), "timeMax": e.isoformat(), "items": [{"id": "primary"}]}
        busy = self._service().freebusy().query(body=body).execute()["calendars"]["primary"]["busy"]
        slots, cursor = [], s
        for b in busy:
            bs, be = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
            if bs - cursor >= timedelta(minutes=min_minutes):
                slots.append((cursor, bs))
            cursor = max(cursor, be)
        if e - cursor >= timedelta(minutes=min_minutes):
            slots.append((cursor, e))
        fmt = lambda d: d.astimezone(self.tz).strftime("%a %b %d %I:%M %p")
        return "\n".join(f"- {fmt(a)} → {fmt(b)}" for a, b in slots) or "No free slots of that length."

    def _create(self, summary, start, end, location, description, attendees, calendar_id) -> str:
        body = {
            "summary": summary,
            "start": {"dateTime": self._dt(start).isoformat(), "timeZone": str(self.tz)},
            "end": {"dateTime": self._dt(end).isoformat(), "timeZone": str(self.tz)},
        }
        if location:
            body["location"] = location
        if description:
            body["description"] = description
        if attendees:
            body["attendees"] = [{"email": a} for a in attendees]
        ev = self._service().events().insert(
            calendarId=calendar_id, body=body, sendUpdates="all" if attendees else "none"
        ).execute()
        return f"Created “{ev.get('summary')}” {ev['start'].get('dateTime')} [id {ev['id']}] {ev.get('htmlLink', '')}"

    def _delete(self, event_id: str, calendar_id: str) -> str:
        self._service().events().delete(calendarId=calendar_id, eventId=event_id, sendUpdates="none").execute()
        return "Deleted."

    async def list_events(self, start, end, calendar_id="primary", query=None):
        return await asyncio.to_thread(self._list, start, end, calendar_id, query)

    async def free_slots(self, start, end, min_minutes=30):
        return await asyncio.to_thread(self._free, start, end, min_minutes)

    async def create_event(self, summary, start, end, location=None, description=None, attendees=None,
                           calendar_id="primary"):
        return await asyncio.to_thread(self._create, summary, start, end, location, description, attendees, calendar_id)

    async def delete_event(self, event_id, calendar_id="primary"):
        return await asyncio.to_thread(self._delete, event_id, calendar_id)
