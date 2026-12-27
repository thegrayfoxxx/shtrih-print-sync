"""Ответы SDK и итог по товарам и строкам описания."""

from collections.abc import Iterable
from dataclasses import dataclass, field

from shtrih_print_sdk import (
    CatalogEntryStatus,
)

from ...application.results import UploadResult
from .client import ScaleError
from .records import CheckedRecord


def expected_status(*, verify: bool) -> CatalogEntryStatus:
    return CatalogEntryStatus.VERIFIED if verify else CatalogEntryStatus.ACKNOWLEDGED


def record_replies[K](
    statuses: dict[K, CatalogEntryStatus],
    expected: list[K],
    replies: Iterable[tuple[K, CatalogEntryStatus]],
    label: str,
) -> None:
    """Не засчитывать пропущенные, чужие и повторные ответы как успех."""
    requested = set(expected)
    pending = requested.copy()
    invalid = False
    for key, status in replies:
        if key not in pending:
            invalid = True
            if key in requested:
                statuses[key] = CatalogEntryStatus.UNKNOWN
            continue
        pending.remove(key)
        statuses[key] = status
    if invalid or pending:
        raise ScaleError(f"Неполный или некорректный набор результатов записи {label}.")


@dataclass
class WriteLog:
    plu: dict[int, CatalogEntryStatus] = field(default_factory=dict)
    lines: dict[tuple[int, int], CatalogEntryStatus] = field(default_factory=dict)

    def result(self, checked: list[CheckedRecord]) -> UploadResult:
        matched = verified = accepted = partial_count = unknown = not_sent = failed = 0
        total_lines = 0
        status = CatalogEntryStatus
        for record in checked:
            parts = [
                self.lines.get((line.message_number, line.line_number), status.NOT_SENT)
                for line in record.message_changes
            ]
            total_lines += len(parts)
            if record.target != record.previous:
                assert record.target is not None
                parts.append(self.plu.get(record.target.number, status.NOT_SENT))
            successes = sum(
                part in (status.VERIFIED, status.ACKNOWLEDGED) for part in parts
            )
            if not parts:
                matched += 1
            elif successes == len(parts):
                if status.ACKNOWLEDGED in parts:
                    accepted += 1
                else:
                    verified += 1
            elif successes:
                partial_count += 1
            elif status.UNKNOWN in parts:
                unknown += 1
            elif all(part in (status.NOT_SENT, status.SKIPPED) for part in parts):
                not_sent += 1
            else:
                failed += 1
        return UploadResult(
            confirmed=matched + verified,
            written=verified + accepted,
            accepted=accepted,
            partial=partial_count,
            unknown=unknown,
            not_sent=not_sent,
            failed=failed,
            verified_lines=sum(s is status.VERIFIED for s in self.lines.values()),
            accepted_lines=sum(s is status.ACKNOWLEDGED for s in self.lines.values()),
            total_lines=total_lines,
        )
