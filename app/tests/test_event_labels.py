"""Every backend event type must have a label in the UI timeline.

Guards against a new EventType silently showing up as "Unknown" in the
frontend (which is how WEBHOOK_SENT / WEBHOOK_FAILED went unnoticed).
"""

import re
from pathlib import Path

from db.models.execution_event import EventType

TIMELINE = Path(__file__).resolve().parents[2] / "frontend" / "src" / "components" / "EventTimeline.jsx"


def _labelled_event_types() -> set[str]:
    source = TIMELINE.read_text(encoding="utf-8")
    block = re.search(r"const eventConfig = \{(.*?)\n\};", source, re.DOTALL)
    assert block, "eventConfig not found in EventTimeline.jsx"
    return set(re.findall(r"^  ([A-Z_]+): \{", block.group(1), re.MULTILINE))


def test_every_event_type_has_a_ui_label():
    missing = {e.value for e in EventType} - _labelled_event_types()
    assert not missing, f"EventTimeline.jsx has no label for: {sorted(missing)}"


def test_ui_has_no_labels_for_unknown_event_types():
    extra = _labelled_event_types() - {e.value for e in EventType}
    assert not extra, f"EventTimeline.jsx labels event types the backend never emits: {sorted(extra)}"
