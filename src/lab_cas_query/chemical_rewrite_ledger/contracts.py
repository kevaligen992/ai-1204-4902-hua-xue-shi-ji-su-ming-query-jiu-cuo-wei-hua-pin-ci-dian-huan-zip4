"""M7 化学改写审计台账与易制毒禁搜拦截单数据结构契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RewriteLedgerEntry:
    """持久化在 SQLite WAL 中的单条改写与拦截审计链记录（同一受理单 query_id 唯一）。"""

    entry_id: str
    query_id: str
    raw_query: str
    normalized_expression: str
    canonical_cas: str | None
    lexicon_version: str
    lexicon_digest: str
    verdict_action: str
    is_blocked: bool
    is_ood: bool
    cache_hit: bool
    conflict_count: int
    prev_hash: str
    entry_hash: str
    recorded_at: str
    revision: int = 0
    conclusion_fingerprint: str = ""
    disposition_history: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "query_id": self.query_id,
            "raw_query": self.raw_query,
            "normalized_expression": self.normalized_expression,
            "canonical_cas": self.canonical_cas,
            "lexicon_version": self.lexicon_version,
            "lexicon_digest": self.lexicon_digest,
            "verdict_action": self.verdict_action,
            "is_blocked": self.is_blocked,
            "is_ood": self.is_ood,
            "cache_hit": self.cache_hit,
            "conflict_count": self.conflict_count,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "recorded_at": self.recorded_at,
            "revision": self.revision,
            "conclusion_fingerprint": self.conclusion_fingerprint,
            "disposition_history": [dict(item) for item in self.disposition_history],
        }


@dataclass(frozen=True)
class PrecursorBlockTicket:
    """易制毒/剧毒/OOD 禁搜拦截单，绑定词典版本摘要与规则冲突明细。"""

    ticket_id: str
    entry_id: str
    query_id: str
    requester: str
    raw_query: str
    canonical_cas: str
    canonical_name: str
    verdict_action: str
    winning_rule_id: str
    lexicon_version: str
    lexicon_digest: str
    conflict_summary: dict[str, Any]
    created_at: str
    status: str = "EFFECTIVE"
    revoked_reason: str = ""
    revoked_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "entry_id": self.entry_id,
            "query_id": self.query_id,
            "requester": self.requester,
            "raw_query": self.raw_query,
            "canonical_cas": self.canonical_cas,
            "canonical_name": self.canonical_name,
            "verdict_action": self.verdict_action,
            "winning_rule_id": self.winning_rule_id,
            "lexicon_version": self.lexicon_version,
            "lexicon_digest": self.lexicon_digest,
            "conflict_summary": dict(self.conflict_summary),
            "created_at": self.created_at,
            "status": self.status,
            "revoked_reason": self.revoked_reason,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class LedgerUpsertResult:
    """同一受理单台账写入/改判结果，保证重试幂等且不新增第二条处置记录。"""

    entry: RewriteLedgerEntry
    ticket: PrecursorBlockTicket | None
    is_revision: bool
    is_idempotent_replay: bool
    revoked_tickets: tuple[PrecursorBlockTicket, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry": self.entry.to_dict(),
            "block_ticket": self.ticket.to_dict() if self.ticket is not None else None,
            "is_revision": self.is_revision,
            "is_idempotent_replay": self.is_idempotent_replay,
            "revoked_tickets": [ticket.to_dict() for ticket in self.revoked_tickets],
        }


@dataclass(frozen=True)
class ChainVerificationResult:
    """审计链防篡改哈希逐条核验结果。"""

    valid: bool
    checked_entries: int
    broken_entry_ids: tuple[str, ...] = field(default_factory=tuple)
    latest_hash: str = "GENESIS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "checked_entries": self.checked_entries,
            "broken_entry_ids": list(self.broken_entry_ids),
            "latest_hash": self.latest_hash,
        }


@dataclass(frozen=True)
class LedgerAuditSummary:
    """按词典版本与处置动作聚合的台账审计汇总。"""

    total_entries: int
    blocked_entries: int
    ood_entries: int
    cache_hit_entries: int
    ticket_count: int
    effective_ticket_count: int
    revoked_ticket_count: int
    revised_entry_count: int
    by_lexicon_version: dict[str, int]
    by_verdict_action: dict[str, int]
    chain_valid: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_entries": self.total_entries,
            "blocked_entries": self.blocked_entries,
            "ood_entries": self.ood_entries,
            "cache_hit_entries": self.cache_hit_entries,
            "ticket_count": self.ticket_count,
            "effective_ticket_count": self.effective_ticket_count,
            "revoked_ticket_count": self.revoked_ticket_count,
            "revised_entry_count": self.revised_entry_count,
            "by_lexicon_version": dict(self.by_lexicon_version),
            "by_verdict_action": dict(self.by_verdict_action),
            "chain_valid": self.chain_valid,
        }


@dataclass(frozen=True)
class AuditExportManifest:
    """原子 JSON 审计导出清单与文件校验摘要。"""

    export_path: str
    entry_count: int
    ticket_count: int
    bundle_sha256: str
    exported_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "entry_count": self.entry_count,
            "ticket_count": self.ticket_count,
            "bundle_sha256": self.bundle_sha256,
            "exported_at": self.exported_at,
        }
