"""M7 跨模块改写审计台账与易制毒禁搜拦截单公开服务。"""

from __future__ import annotations

from pathlib import Path

from lab_cas_query.core.reagent_vault_db import ReagentVaultDB
from lab_cas_query.formula_query_builder.contracts import RewriteExpressionResult
from lab_cas_query.hazard_dict_release.contracts import LexiconRelease
from lab_cas_query.restricted_term_blocker.contracts import BlockDecision

from .audit_ledger_store import AuditLedgerStore
from .contracts import (
    AuditExportManifest,
    ChainVerificationResult,
    LedgerAuditSummary,
    LedgerUpsertResult,
    PrecursorBlockTicket,
    RewriteLedgerEntry,
)


class ChemicalRewriteLedgerService:
    """提供改写结果与拦截单持久化落盘、受理单改判、版本追溯、哈希链核验及原子导出。"""

    def __init__(self, db: ReagentVaultDB) -> None:
        self.db = db
        self._store = AuditLedgerStore(db)

    def record_execution(
        self,
        query_id: str,
        requester: str,
        rewrite: RewriteExpressionResult,
        decision: BlockDecision,
        release: LexiconRelease,
    ) -> tuple[RewriteLedgerEntry, PrecursorBlockTicket | None]:
        """写入单次检索改写台账，若命中管控拦截或 OOD 拒识则同步签发拦截单。"""
        outcome = self._store.upsert_rewrite_and_ticket(
            query_id=query_id,
            requester=requester,
            rewrite=rewrite,
            decision=decision,
            release=release,
        )
        return outcome.entry, outcome.ticket

    def record_or_readjudicate(
        self,
        query_id: str,
        requester: str,
        rewrite: RewriteExpressionResult,
        decision: BlockDecision,
        release: LexiconRelease,
        revision_reason: str = "",
    ) -> LedgerUpsertResult:
        """按受理单幂等落盘：结论不变则原样重放，晚到证据改判则在原记录上修订并重封哈希链。"""
        return self._store.upsert_rewrite_and_ticket(
            query_id=query_id,
            requester=requester,
            rewrite=rewrite,
            decision=decision,
            release=release,
            revision_reason=revision_reason,
        )

    def get_acceptance_order(self, query_id: str) -> RewriteLedgerEntry | None:
        """按受理单流水号查询唯一处置记录及其完整改判历史。"""
        return self._store.get_entry_by_query_id(query_id)

    def list_entries(self, lexicon_version: str | None = None, limit: int = 200) -> list[RewriteLedgerEntry]:
        """按词典版本或全量列出改写审计记录。"""
        return self._store.list_entries(lexicon_version=lexicon_version, limit=limit)

    def list_block_tickets(
        self,
        lexicon_version: str | None = None,
        limit: int = 200,
        status: str | None = None,
    ) -> list[PrecursorBlockTicket]:
        """查询已签发的易制毒/剧毒/OOD 禁搜拦截单，可按 EFFECTIVE/REVOKED 状态过滤。"""
        return self._store.list_tickets(lexicon_version=lexicon_version, limit=limit, status=status)

    def verify_integrity_chain(self) -> ChainVerificationResult:
        """核验审计链 SHA-256 前驱链接完整性。"""
        return self._store.verify_chain()

    def get_summary(self) -> LedgerAuditSummary:
        """返回台账与拦截单分版本、分动作的汇总统计。"""
        return self._store.summarize()

    def export_audit_json(
        self,
        output_path: str | Path,
        lexicon_version: str | None = None,
    ) -> AuditExportManifest:
        """原子导出可复核 JSON 审计包。"""
        return self._store.export_atomic_bundle(output_path=output_path, lexicon_version=lexicon_version)

    def trace_cas_history(self, canonical_cas: str, limit: int = 100) -> list[RewriteLedgerEntry]:
        """按标准 CAS 号回溯不同词典版本下的历史改写与拦截处置轨迹。"""
        target = canonical_cas.strip()
        return [
            entry
            for entry in self._store.list_entries(limit=limit)
            if entry.canonical_cas == target
        ]

    def count_blocked_by_version(self) -> dict[str, int]:
        """按危化品词典版本号统计当前仍有效（未被改判作废）的禁搜或 OOD 拦截单次数。"""
        counts: dict[str, int] = {}
        for ticket in self._store.list_tickets(limit=100000, status="EFFECTIVE"):
            counts[ticket.lexicon_version] = counts.get(ticket.lexicon_version, 0) + 1
        return counts
