"""Static files the suite would otherwise never look at.

A merge once dropped a single "}" from css/activity.css. Nothing failed --
the app imports and every route renders -- but browsers that support CSS
nesting read every rule after it as nested inside the unclosed one, so the
activity calendar, clash flags and everything else below it lost their
styles. This catches that class of break before it ships.
"""

import pathlib
import re

import pytest

STATIC = pathlib.Path(__file__).resolve().parent.parent / "app" / "static"
STYLESHEETS = sorted(STATIC.rglob("*.css"))


@pytest.mark.parametrize("path", STYLESHEETS, ids=lambda p: str(p.relative_to(STATIC)))
def test_every_stylesheet_has_balanced_braces(path):
    css = re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)
    depth, line = 0, 1
    for char in css:
        if char == "\n":
            line += 1
        depth += (char == "{") - (char == "}")
        assert depth >= 0, f"{path.name}: unexpected '}}' near line {line}"
    assert depth == 0, f"{path.name}: {depth} unclosed '{{'"


@pytest.mark.parametrize("path", STYLESHEETS, ids=lambda p: str(p.relative_to(STATIC)))
def test_no_merge_markers_in_stylesheets(path):
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)", path.read_text(), re.M)
