"""Apply verified byte spans without rendering the surrounding source."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Edit:
    start: int
    expected: bytes
    replacement: bytes

    @property
    def end(self):
        return self.start + len(self.expected)


def apply_edits(original, edits):
    result = original
    right = len(original)
    seen = set()
    for edit in sorted(edits, key=lambda item: item.start, reverse=True):
        if not 0 <= edit.start <= edit.end <= right or edit.start in seen:
            raise ValueError("Edits overlap or extend beyond the source.")
        if original[edit.start:edit.end] != edit.expected:
            raise ValueError("Source bytes changed at the edit anchor.")
        result = result[:edit.start] + edit.replacement + result[edit.end:]
        right = edit.start
        seen.add(edit.start)
    return result


def select_edit(source, spans, expected, replacement):
    matches = {start for start, end in spans if source[start:end] == expected}
    if len(matches) != 1:
        raise ValueError("Anchor must match exactly one complete syntax node in the selected range.")
    return Edit(matches.pop(), expected, replacement)
