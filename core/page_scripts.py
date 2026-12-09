"""Tests: a page's HTML together with the static script files it loads.

The app's JavaScript lives in static/js/*.js (cached by the browser) rather than inside each page, so a test
that checks a page's behaviour code reads both."""
import re

from django.contrib.staticfiles import finders


def with_scripts(html: str) -> str:
    parts = [html]
    for src in re.findall(r'<script src="/static/([^"?]+)', html):
        path = finders.find(src)
        if path:
            with open(path, encoding="utf-8") as fh:
                parts.append(fh.read())
    return "\n".join(parts)
