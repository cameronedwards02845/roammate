"""app/ics.py: iCalendar text, no app context or database."""

from datetime import datetime, timedelta, timezone

from app.ics import FeedEvent, escape, fold, render

UTC = timezone.utc
EST = timezone(timedelta(hours=-5))


def event(**fields):
    base = dict(uid="activity-1@roammate",
                start=datetime(2030, 1, 5, 18, 0, tzinfo=EST),
                end=datetime(2030, 1, 5, 20, 0, tzinfo=EST),
                summary="Lake trip", location="Thwing Center",
                description="A day out", url="https://example.edu/activity/1")
    base.update(fields)
    return FeedEvent(**base)


def test_text_is_escaped():
    assert escape("a;b,c\\d\ne") == "a\\;b\\,c\\\\d\\ne"
    assert escape(None) == ""


def test_short_lines_are_not_folded():
    assert fold("SUMMARY:short") == "SUMMARY:short"


def test_long_lines_fold_at_75_octets_with_a_leading_space():
    folded = fold("X" * 200)
    parts = folded.split("\r\n")
    assert all(len(part.encode()) <= 75 for part in parts)
    assert all(part.startswith(" ") for part in parts[1:])
    assert "".join(part[1:] if i else part for i, part in enumerate(parts)) == "X" * 200


def test_folding_never_splits_a_multibyte_character():
    folded = fold("é" * 100)            # two octets each
    for part in folded.split("\r\n"):
        part.encode("utf-8")            # would have raised on a split character
        assert len(part.encode()) <= 75


def test_render_writes_a_whole_calendar_with_crlf_and_utc():
    text = render("RoamMate", [event()], stamp=datetime(2030, 1, 1, tzinfo=UTC))

    assert text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n")
    assert text.endswith("END:VCALENDAR\r\n")
    assert "\n" not in text.replace("\r\n", "")
    assert "DTSTART:20300105T230000Z" in text        # 18:00 EST is 23:00 UTC
    assert "DTEND:20300106T010000Z" in text
    assert "UID:activity-1@roammate" in text
    assert "X-WR-CALNAME:RoamMate" in text


def test_missing_optional_fields_are_left_out():
    text = render("x", [event(location=None, description=None, url=None)],
                  stamp=datetime(2030, 1, 1, tzinfo=UTC))
    assert "LOCATION" not in text and "DESCRIPTION" not in text and "URL:" not in text


def test_an_empty_calendar_is_still_valid():
    text = render("x", [], stamp=datetime(2030, 1, 1, tzinfo=UTC))
    assert "BEGIN:VEVENT" not in text
    assert text.count("BEGIN:VCALENDAR") == 1
