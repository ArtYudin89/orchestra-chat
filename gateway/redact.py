"""Redact values before they reach history, events or logs."""
import json
from pathlib import Path
import re

SECRET = re.compile(
    r"(?i)(?:sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|\b\d{8,12}:[a-z0-9_-]{30,}"
    r"|bearer\s+[a-z0-9._~-]{12,}|(?:token|api[_-]?key|password)\s*[=:]\s*[^\s,;]{8,})"
)


MASK = "[REDACTED]"

# Suffixes that could become a SECRET match when the next CLI chunk arrives.
# A complete match is also retained until its terminating character is known.
_STARTS = ("sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "bearer",
           "token", "apikey", "api-key", "api_key", "password")
_PARTIAL = re.compile(
    r"(?i)(?:sk-[a-z0-9_-]*|gh[pousr]_[a-z0-9]*|\b\d{1,12}(?::[a-z0-9_-]*)?"
    r"|bearer(?:\s+[a-z0-9._~-]*)?|(?:token|api[_-]?key|password)(?:\s*"
    r"(?:[=:]\s*[^\s,;]*)?)?)\Z"
)


class Redactor:
    def __init__(self, values=()):
        self.values = tuple(sorted({value for value in values if value}, key=len, reverse=True))
        self.literals = re.compile("|".join(re.escape(value) for value in self.values)) if self.values else None

    @classmethod
    def load(cls, local, token, environ, home=None):
        values = [token, environ.get("BRAIN_MCP_TOKEN")]
        directories = {local}
        if environ.get("ORCH_PULT_DIR"):
            directories.add(Path(environ["ORCH_PULT_DIR"]) / ".local")
        for directory in directories:
            for path in directory.glob("*.token"):
                try:
                    values.append(path.read_text(encoding="utf-8-sig").strip())
                except (OSError, UnicodeError):
                    continue
        # Droid can surface the contents of its runtime settings through tool output.
        try:
            key_file = Path(home or Path.home()) / ".cline/data/secrets.json"
            key = json.loads(key_file.read_text(encoding="utf-8-sig")).get("openAiApiKey")
            if isinstance(key, str):
                values.append(key.strip())
        except (OSError, ValueError, AttributeError):
            pass
        return cls(values)

    def redact_text(self, text):
        # Scan the original text for both rules. A replacement made by one rule
        # must not hide the start of an overlapping match from the other.
        spans = self.spans(text)
        if not spans:
            return text
        parts, previous = [], 0
        for start, end in spans:
            parts.extend((text[previous:start], MASK))
            previous = end
        parts.append(text[previous:])
        return "".join(parts)

    def spans(self, text):
        matches = list(SECRET.finditer(text))
        if self.literals:
            matches.extend(self.literals.finditer(text))
        merged = []
        for match in sorted(matches, key=lambda item: item.start()):
            start, end = match.span()
            if merged and start < merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        return merged

    def value(self, value):
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            return {self.redact_text(key): self.value(item) for key, item in value.items()}
        return value

    def stream(self):
        return RedactedStream(self)


class RedactedStream:
    def __init__(self, redactor):
        self.redactor = redactor
        self.pending = ""

    def feed(self, delta):
        text = self.pending + delta
        boundary = len(text)
        suffix = _PARTIAL.search(text)
        if suffix:
            boundary = suffix.start()
        lower = text.lower()
        for prefix in _STARTS + self.redactor.values:
            source = lower if prefix in _STARTS else text
            for length in range(min(len(prefix) - 1, len(text)), 0, -1):
                if source.endswith(prefix[:length]):
                    boundary = min(boundary, len(text) - length)
                    break
        for start, end in self.redactor.spans(text):
            if start < boundary < end or end == len(text):
                boundary = min(boundary, start)
        self.pending = text[boundary:]
        return self.redactor.redact_text(text[:boundary])

    def finish(self):
        text, self.pending = self.pending, ""
        return self.redactor.redact_text(text)
