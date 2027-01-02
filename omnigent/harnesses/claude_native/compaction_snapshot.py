"""Read the context a Claude Code compaction leaves, from its transcript records.

A compaction writes a ``compact_boundary`` system record and an ``isCompactSummary``
user record. The boundary's ``compactMetadata`` can also name recent records Claude
kept outside the summary. The live forwarder and the session importer both build
the post-compaction context from these records.
"""

from __future__ import annotations

import json
import logging
import mmap
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import BinaryIO, NamedTuple

from omnigent.harnesses.claude_native.submit_verification import transcript_timestamp

_logger = logging.getLogger(__name__)


def _is_boundary(record: Mapping[str, object]) -> bool:
    return record.get("type") == "system" and record.get("subtype") == "compact_boundary"


def _may_be_rebuilt(entry: Mapping[str, object]) -> bool:
    """Whether *entry* carries the markers of a record a compaction rebuilt."""
    if entry.get("isCompactSummary") is True:
        return False
    if entry.get("type") == "assistant":
        return entry.get("madeBy") == "other"
    return entry.get("type") == "user" and entry.get("rowSource") == "hook"


def _is_stamped_by(entry: Mapping[str, object], boundary: Mapping[str, object]) -> bool:
    written = transcript_timestamp(entry.get("timestamp"))
    compacted = transcript_timestamp(boundary.get("timestamp"))
    return written is not None and compacted is not None and written <= compacted


def _latest_boundary(
    transcript_path: Path,
    end: int | None,
    *,
    open_file: Callable[[Path], BinaryIO] | None = None,
) -> tuple[int, dict] | None:
    """Return the offset and record of the last ``compact_boundary`` before *end*."""
    with (
        transcript_path.open("rb") if open_file is None else open_file(transcript_path) as handle,
        mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):
        end = len(data) if end is None else end
        while (hit := data.rfind(b'"compact_boundary"', 0, end)) != -1:
            start = data.rfind(b"\n", 0, hit) + 1
            stop = data.find(b"\n", hit)
            try:
                record = json.loads(data[start : stop if stop != -1 else len(data)])
            except ValueError:
                record = None
            if isinstance(record, dict) and _is_boundary(record):
                return start, record
            end = start
    return None


def is_compaction_rewrite(
    entry: Mapping[str, object],
    transcript_path: Path,
    offset: int,
    *,
    open_file: Callable[[Path], BinaryIO] | None = None,
) -> bool:
    """
    Whether a compaction re-appended *entry*, so it is not a new turn.

    A compaction that keeps the conversation (``/compact shake``) writes its
    surviving records again after the boundary: copies name their original in
    ``copyOf``, and rebuilt ones are stamped no later than the boundary they
    follow, which no new record is.

    :param entry: Decoded transcript record.
    :param transcript_path: Transcript the record was read from.
    :param offset: Byte offset the record starts at.
    :param open_file: Optional opener for confined transcript reads.
    :returns: ``True`` for a copy or a rebuilt record.
    """
    if isinstance(entry.get("copyOf"), str):
        return True
    if not _may_be_rebuilt(entry):
        return False
    found = _latest_boundary(transcript_path, offset, open_file=open_file)
    return found is not None and _is_stamped_by(entry, found[1])


def compaction_kept_history(
    transcript_path: Path,
    *,
    not_before: float | None = None,
    open_file: Callable[[Path], BinaryIO] | None = None,
) -> bool:
    """
    Whether the latest compaction rewrote the conversation instead of summarizing it.

    Such a boundary never gets an ``isCompactSummary`` record.

    :param transcript_path: Claude transcript path.
    :param not_before: Ignore a boundary written before this Unix timestamp; it
        belongs to an earlier compaction.
    :param open_file: Optional opener for confined transcript reads.
    :returns: ``True`` when rewritten records, and no summary, follow the boundary.
    """
    found = _latest_boundary(transcript_path, None, open_file=open_file)
    if found is None:
        return False
    offset, boundary = found
    written = transcript_timestamp(boundary.get("timestamp"))
    if not_before is not None and (written is None or written < not_before):
        return False
    rewritten = False
    with transcript_path.open("rb") if open_file is None else open_file(transcript_path) as handle:
        handle.seek(offset)
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            if record.get("isCompactSummary") is True:
                return False
            rewritten = rewritten or isinstance(record.get("copyOf"), str)
            rewritten = rewritten or (_may_be_rebuilt(record) and _is_stamped_by(record, boundary))
    return rewritten


class PreservedCompactionSnapshot(NamedTuple):
    """A compaction's summary and the records it kept, in the order Claude resumes them."""

    # (record uuid, snapshot entry) for each record that reaches the model.
    entries: list[tuple[str, dict[str, object]]]
    # Every record the snapshot accounts for, including skipped hidden ones.
    covered: set[str]


def compaction_snapshot_message(
    role: object, message: Mapping[object, object], content: object
) -> dict[str, object]:
    """
    Build one snapshot entry from a Claude transcript record.

    Claude Code writes one record per content block and rejoins records that
    share ``message.id`` into one API message on resume, so that id travels
    with the snapshot as ``message_id``.
    """
    snapshot: dict[str, object] = {"type": "message", "role": role, "content": content}
    message_id = message.get("id")
    if isinstance(message_id, str) and message_id:
        snapshot["message_id"] = message_id
    return snapshot


def compaction_summary_boundary(
    records: Mapping[str, dict[str, object]], summary: Mapping[str, object]
) -> dict[str, object] | None:
    """Find the summary's boundary through optional Claude attachment records."""
    parent_uuid = summary.get("parentUuid")
    seen: set[str] = set()
    while isinstance(parent_uuid, str) and parent_uuid not in seen:
        seen.add(parent_uuid)
        parent = records.get(parent_uuid)
        if parent is None:
            return None
        if parent.get("type") == "system" and parent.get("subtype") == "compact_boundary":
            return parent
        if parent.get("type") != "attachment":
            return None
        parent_uuid = parent.get("parentUuid")
    return None


def read_transcript_records(
    transcript_path: Path,
    *,
    keep: Callable[[dict[str, object]], bool] | None = None,
    skip_undecodable: bool = False,
    transcript_root: Path | None = None,
) -> dict[str, dict[str, object]]:
    """Return a Claude transcript's records that carry a ``uuid``, keyed by it.

    A line that isn't valid JSON is skipped. One that isn't valid UTF-8 raises
    ``UnicodeDecodeError`` unless ``skip_undecodable``, as the transcript parser does.
    ``keep``, when given, picks the records to return. ``transcript_root``, set
    for a sandboxed session, confines the read to that root.
    """
    records: dict[str, dict[str, object]] = {}
    if transcript_root is None:
        opened = transcript_path.open("rb")
    else:
        from omnigent.harnesses.claude_native.bridge import open_transcript

        opened = open_transcript(transcript_path, transcript_root)
    with opened as transcript:
        for line in transcript:
            try:
                record = json.loads(line.decode("utf-8"))
            except UnicodeDecodeError:
                if not skip_undecodable:
                    raise
                continue
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get("uuid"), str):
                continue
            if keep is None or keep(record):
                records[record["uuid"]] = record
    return records


def preserved_compaction_snapshot(
    records: Mapping[str, dict[str, object]], summary_uuid: str
) -> PreservedCompactionSnapshot | None:
    """Return the summary and the records its compaction kept, or ``None`` if it kept none.

    Visibility matches claude_agent_sdk._internal.sessions._is_visible_message.

    :param records: The transcript's records by uuid, from :func:`read_transcript_records`.
    :param summary_uuid: The ``isCompactSummary`` record the snapshot is bound to.
    :raises ValueError: When the summary, its boundary, or a kept record is missing
        or malformed, so a caller can retry or fall back instead of dropping context.
    """
    summary = records.get(summary_uuid)
    if (
        summary is None
        or summary.get("type") != "user"
        or summary.get("isCompactSummary") is not True
        or not isinstance(summary.get("parentUuid"), str)
    ):
        raise ValueError("Claude compaction summary identity is not available")
    boundary = compaction_summary_boundary(records, summary)
    if boundary is None:
        raise ValueError("Claude compaction summary boundary is not available")
    metadata = boundary.get("compactMetadata")
    if not isinstance(metadata, dict):
        return None
    if "preservedMessages" not in metadata and "preservedSegment" not in metadata:
        return None
    preserved = metadata.get("preservedMessages")
    segment = metadata.get("preservedSegment")
    primary_is_valid = (
        isinstance(preserved, dict)
        and isinstance(preserved.get("anchorUuid"), str)
        and isinstance(preserved.get("uuids"), list)
        and all(isinstance(uid, str) for uid in preserved["uuids"])
    )
    segment_is_valid = (
        isinstance(segment, dict)
        and isinstance(segment.get("anchorUuid"), str)
        and isinstance(segment.get("headUuid"), str)
        and isinstance(segment.get("tailUuid"), str)
    )
    if not primary_is_valid and not segment_is_valid:
        raise ValueError("Invalid Claude preserved compaction metadata")

    if primary_is_valid:
        assert isinstance(preserved, dict)
        anchor = preserved.get("anchorUuid")
        retained_ids_value = preserved.get("uuids")
        if not isinstance(retained_ids_value, list) or not all(
            isinstance(uid, str) for uid in retained_ids_value
        ):
            raise ValueError("Invalid Claude preserved-message references")
        retained_ids = retained_ids_value
    else:
        assert isinstance(segment, dict)
        anchor = segment.get("anchorUuid")
        head, cursor = segment.get("headUuid"), segment.get("tailUuid")
        retained_ids = []
        seen: set[str] = set()
        while isinstance(cursor, str) and cursor not in seen:
            seen.add(cursor)
            retained_ids.append(cursor)
            if cursor == head:
                break
            retained = records.get(cursor)
            cursor = retained.get("parentUuid") if retained else None
        else:
            raise ValueError("Incomplete Claude preserved segment")
        retained_ids.reverse()

    if not isinstance(anchor, str):
        raise ValueError("Invalid Claude compaction summary reference")
    summary = records.get(anchor)
    if (
        summary is None
        or summary.get("type") != "user"
        or summary.get("isCompactSummary") is not True
        or compaction_summary_boundary(records, summary) != boundary
    ):
        raise ValueError("Claude compaction summary is not available yet")
    if anchor != summary_uuid:
        raise ValueError("Claude compaction summary does not match the active item")
    entries: list[tuple[str, dict[str, object]]] = []
    covered: set[str] = set()
    for uid in [anchor, *retained_ids]:
        if uid in covered:
            continue
        record = records.get(uid)
        if record is None:
            raise ValueError("Claude retained message is not available yet")
        covered.add(uid)
        role, message = record.get("type"), record.get("message")
        if record.get("isMeta") or record.get("isSidechain") or record.get("teamName"):
            continue
        if role not in ("user", "assistant"):
            continue
        if not isinstance(message, dict):
            raise ValueError("Claude retained message has no content")
        content = message.get("content")
        if not isinstance(content, (str, list)):
            raise ValueError("Claude retained message has no content")
        if not content:
            _logger.warning("Skipping empty Claude retained message")
            continue
        entries.append((uid, compaction_snapshot_message(role, message, content)))
    return PreservedCompactionSnapshot(entries, covered)
