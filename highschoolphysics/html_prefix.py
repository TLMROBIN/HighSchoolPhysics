"""Prefix raw attribute spans, preserving quoting, entities and script text."""

import re
from html.parser import HTMLParser

LOCAL = re.compile(
    r"^/(?:$|(?:app|login|logout|change-password|teacher|admin|sso|documents|question-bank|agent-hub|exams|exam-review|backup|export|review-pack|assets|api)(?:[/?#]|$))"
)
ATTR = re.compile(r"""([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]*)))?""")


class Parser(HTMLParser):
    def __init__(self, source, base):
        super().__init__(convert_charrefs=False)
        self.starts = [0] + [m.end() for m in re.finditer("\n", source)]
        self.insertions = []
        self.base = base

    def handle_starttag(self, tag, attrs):
        raw = self.get_starttag_text()
        line, col = self.getpos()
        pos = self.starts[line - 1] + col
        head = re.match(r"<[^\s/>]+", raw).end()
        if tag == "body" and "data-base-path" not in dict(attrs):
            self.insertions.append((pos + head, ' data-base-path="' + self.base + '"'))
        for m in ATTR.finditer(raw, head):
            if m[1].lower() not in ("href", "src", "action"):
                continue
            for i in (2, 3, 4):
                if m[i] and LOCAL.match(m[i]) and not m[i].startswith(self.base + "/"):
                    self.insertions.append((pos + m.start(i), self.base))


def prefix(source, base):
    if not base:
        return source
    parser = Parser(source, base)
    parser.feed(source)
    parser.close()
    out = []
    prev = 0
    for i, addition in parser.insertions:
        out.extend((source[prev:i], addition))
        prev = i
    return "".join(out) + source[prev:]
