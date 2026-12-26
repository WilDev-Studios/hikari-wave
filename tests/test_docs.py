"""Tests for the examples in the documentation."""

from __future__ import annotations

from pathlib import Path

import ast
import hikariwave
import pytest
import re

ROOT = Path(__file__).parent.parent
PAGES = [ROOT / "README.md", ROOT / "docs/index.md", *sorted((ROOT / "docs/pages/guides").glob("*.md"))]


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.stem)
def test_examples(page):
    text = page.read_text(encoding="utf-8")

    for example in re.findall(r"```python\n(.*?)```", text, re.DOTALL):
        compile(example, page.name, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

    for name in set(re.findall(r"\bhikariwave\.([A-Z]\w+)", text)):
        assert hasattr(hikariwave, name), f"{page.name} mentions `{name}`"


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.stem)
def test_links(page):
    for link in re.findall(r"\]\(([^)#]+\.md)[^)]*\)", page.read_text(encoding="utf-8")):
        assert (page.parent / link).is_file(), f"{page.name} links to {link}"


def test_every_event_is_explained():
    guide = (ROOT / "docs/pages/guides/events.md").read_text(encoding="utf-8")
    bases = {"AudioEvent", "BotEvent", "MemberEvent", "VoiceEvent", "WaveEvent"}

    for name in hikariwave.__all__:
        if name.endswith("Event") and name not in bases:
            assert f"`{name}`" in guide
