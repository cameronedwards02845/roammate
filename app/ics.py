"""iCalendar (RFC 5545) output for EXT-CAL-002, free of the database so it can
be unit-tested the way activity_rules is (NFR-SOFT-002).

Hand-written rather than a dependency: the app only ever emits VEVENTs with
UTC times, which needs escaping and line folding and nothing else. Every
calendar app -- Google, Apple, Outlook -- reads this subset.
"""

from collections import namedtuple
from datetime import timezone

PRODID = "-//RoamMate//Activity calendar//EN"

# One event. start and end are timezone-aware; uid must stay the same for the
# same event across fetches, which is how a subscribed calendar updates an
# event in place instead of duplicating it.
FeedEvent = namedtuple("FeedEvent", "uid start end summary location description url")

# Subscribed calendars ask for this refresh interval. Google ignores it and
# refreshes on its own schedule (every few hours); Apple and Outlook honour it.
REFRESH = "PT1H"


def escape(text):
    """TEXT values: backslash, semicolon and comma are escaped, newlines
    become the two characters backslash-n."""
    return (str(text or "")
            .replace("\\", "\\\\")
            .replace(";", "\\;")
            .replace(",", "\\,")
            .replace("\r\n", "\\n")
            .replace("\n", "\\n"))


def fold(line, limit=75):
    """Split a content line at `limit` octets, continuing with a space.

    Counted in UTF-8 octets, as the RFC requires, and never splitting a
    multi-byte character.
    """
    parts, current, size = [], "", 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > limit:
            parts.append(current)
            current, size = " ", 1
        current += char
        size += width
    parts.append(current)
    return "\r\n".join(parts)


def _utc(moment):
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def render(name, events, stamp):
    """A whole VCALENDAR as text. `stamp` is an aware datetime, normally now."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{escape(name)}",
        f"REFRESH-INTERVAL;VALUE=DURATION:{REFRESH}",
        f"X-PUBLISHED-TTL:{REFRESH}",
    ]
    for event in events:
        lines += [
            "BEGIN:VEVENT",
            f"UID:{event.uid}",
            f"DTSTAMP:{_utc(stamp)}",
            f"DTSTART:{_utc(event.start)}",
            f"DTEND:{_utc(event.end)}",
            f"SUMMARY:{escape(event.summary)}",
        ]
        if event.location:
            lines.append(f"LOCATION:{escape(event.location)}")
        if event.description:
            lines.append(f"DESCRIPTION:{escape(event.description)}")
        if event.url:
            lines.append(f"URL:{event.url}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)
