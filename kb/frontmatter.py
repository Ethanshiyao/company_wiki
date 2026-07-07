"""YAML frontmatter parsing and serialization for markdown documents.

A document is `---\\n<yaml>\\n---\\n<body>`. We keep the body verbatim (byte for
byte) so that round-tripping a document only rewrites the frontmatter block, never
reflows prose — important because the docs ARE the source of truth and we want
clean git diffs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


@dataclass
class Document:
    """A parsed markdown document: frontmatter dict + verbatim body."""

    path: Path
    frontmatter: dict[str, Any]
    body: str

    def get(self, key: str, default: Any = None) -> Any:
        return self.frontmatter.get(key, default)

    def render(self) -> str:
        """Serialize back to text. Body is preserved verbatim."""
        if not self.frontmatter:
            return self.body
        fm = yaml.safe_dump(
            self.frontmatter,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        ).rstrip("\n")
        return f"---\n{fm}\n---\n{self.body}"

    def save(self) -> None:
        self.path.write_text(self.render(), encoding="utf-8")


def parse(text: str, path: Path | None = None) -> Document:
    """Parse text into a Document. Missing frontmatter yields an empty dict."""
    m = _FM_RE.match(text)
    if not m:
        return Document(path=path or Path("<memory>"), frontmatter={}, body=text)
    raw = m.group(1)
    try:
        fm = yaml.safe_load(raw) or {}
    except yaml.YAMLError as e:  # malformed frontmatter is a hard error
        raise ValueError(f"malformed frontmatter in {path}: {e}") from e
    if not isinstance(fm, dict):
        raise ValueError(f"frontmatter must be a mapping in {path}, got {type(fm)}")
    body = text[m.end():]
    return Document(path=path or Path("<memory>"), frontmatter=fm, body=body)


def load(path: Path) -> Document:
    return parse(path.read_text(encoding="utf-8"), path=path)
