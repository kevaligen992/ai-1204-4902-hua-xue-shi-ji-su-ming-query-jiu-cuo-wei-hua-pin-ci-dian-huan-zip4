"""跨模块改写与易制毒禁搜拦截台账 SQLite WAL 持久化与哈希链核验引擎。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from lab_cas_query.core.reagent_vault_db import ReagentVaultDB, atomic_write_json, canonical_sha256
from lab_cas_query.formula_query_builder.contracts import RewriteExpressionResult
from lab_cas_query.hazard_dict_release.contracts import LexiconRelease
from lab_cas_query.restricted_term_blocker.contracts import BlockDecision

from .contracts import (
    AuditExportManifest,
    ChainVerificationResult,
    LedgerAuditSummary,
    LedgerUpsertResult,
    PrecursorBlockTicket,
    RewriteLedgerEntry,
)

GENESIS_HASH = "0" * 64


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_conclusion_fingerprint(
    rewrite: RewriteExpressionResult,
    decision: BlockDecision,
    release: LexiconRelease,
) -> str:
    """对处置结论（动作、拦截标志、词典指纹与规则门控）计算确定性指纹，用于幂等重试判定。"""
    return canonical_sha256(
        {
            "canonical_cas": rewrite.canonical_cas,
            "lexicon_version": release.version,
            "lexicon_digest": release.digest,
            "verdict_action": decision.verdict_action,
            "is_blocked": bool(decision.is_blocked),
            "is_ood": bool(decision.is_ood),
            "winning_rule_id": decision.conflict_report.winning_rule_id,
            "spec_gate": decision.spec_assessment.to_dict() if decision.spec_assessment is not None else None,
        }
    )


def compute_ledger_entry_hash(
    entry_id: str,
    query_id: str,
    raw_query: str,
    normalized_expression: str,
    canonical_cas: str | None,
    lexicon_version: str,
    lexicon_digest: str,
    verdict_action: str,
    is_blocked: bool,
    is_ood: bool,
    prev_hash: str,
    recorded_at: str,
    revision: int = 0,
    conclusion_fingerprint: str = "",
    disposition_history: Sequence[dict[str, Any]] | None = None,
) -> str:
    """对单条审计台账及其前驱哈希计算防篡改 SHA-256 链签名（含改判修订证据）。"""
    return canonical_sha256(
        {
            "entry_id": entry_id,
            "query_id": query_id,
            "raw_query": raw_query,
            "normalized_expression": normalized_expression,
            "canonical_cas": canonical_cas,
            "lexicon_version": lexicon_version,
            "lexicon_digest": lexicon_digest,
            "verdict_action": verdict_action,
            "is_blocked": bool(is_blocked),
            "is_ood": bool(is_ood),
            "prev_hash": prev_hash,
            "recorded_at": recorded_at,
            "revision": int(revision),
            "conclusion_fingerprint": conclusion_fingerprint,
            "disposition_history": list(disposition_history or ()),
        }
    )


class AuditLedgerStore:
    """面向 SQLite WAL 的改写审计链与禁搜拦截单仓储引擎。"""

    def __init__(self, db: ReagentVaultDB) -> None:
        self.db = db

    def _latest_entry_hash(self, conn: Any) -> str:
        row = conn.execute(
            "SELECT entry_hash FROM rewrite_audit_ledger ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        return str(row["entry_hash"]) if row is not None else GENESIS_HASH

    def _hash_for_row(self, row: Any) -> str:
        history = json.loads(row["disposition_history_json"]) if row["disposition_history_json"] else []
        return compute_ledger_entry_hash(
            entry_id=str(row["entry_id"]),
            query_id=str(row["query_id"]),
            raw_query=str(row["raw_query"]),
            normalized_expression=str(row["normalized_expression"]),
            canonical_cas=str(row["canonical_cas"]) if row["canonical_cas"] is not None else None,
            lexicon_version=str(row["lexicon_version"]),
            lexicon_digest=str(row["lexicon_digest"]),
            verdict_action=str(row["verdict_action"]),
            is_blocked=bool(row["is_blocked"]),
            is_ood=bool(row["is_ood"]),
            prev_hash=str(row["prev_hash"]),
            recorded_at=str(row["recorded_at"]),
            revision=int(row["revision"]),
            conclusion_fingerprint=str(row["conclusion_fingerprint"]),
            disposition_history=history,
        )

    def _build_ticket(
        self,
        conn: Any,
        entry_id: str,
        query_id: str,
        requester: str,
        rewrite: RewriteExpressionResult,
        decision: BlockDecision,
        release: LexiconRelease,
        created_at: str,
    ) -> PrecursorBlockTicket:
        ticket_id = f"BLK-{uuid.uuid4().hex[:12].upper()}"
        conflict_summary = decision.conflict_report.to_dict()
        cas_label = decision.canonical_cas or "UNRESOLVED-OOD"
        name_label = decision.canonical_name or "未知试剂"
        conn.execute(
            """
            INSERT INTO block_tickets (
                ticket_id, entry_id, query_id, requester, raw_query,
                canonical_cas, canonical_name, verdict_action, winning_rule_id,
                lexicon_version, lexicon_digest, conflict_json, status,
                revoked_reason, revoked_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'EFFECTIVE', '', '', ?)
            """,
            (
                ticket_id,
                entry_id,
                query_id,
                requester,
                rewrite.raw_query,
                cas_label,
                name_label,
                decision.verdict_action,
                decision.conflict_report.winning_rule_id,
                release.version,
                release.digest,
                json.dumps(conflict_summary, ensure_ascii=False, sort_keys=True),
                created_at,
            ),
        )
        return PrecursorBlockTicket(
            ticket_id=ticket_id,
            entry_id=entry_id,
            query_id=query_id,
            requester=requester,
            raw_query=rewrite.raw_query,
            canonical_cas=cas_label,
            canonical_name=name_label,
            verdict_action=decision.verdict_action,
            winning_rule_id=decision.conflict_report.winning_rule_id,
            lexicon_version=release.version,
            lexicon_digest=release.digest,
            conflict_summary=conflict_summary,
            created_at=created_at,
        )

    def _revoke_tickets_for_query(
        self,
        conn: Any,
        query_id: str,
        reason: str,
        revoked_at: str,
    ) -> list[PrecursorBlockTicket]:
        rows = conn.execute(
            "SELECT * FROM block_tickets WHERE query_id = ? AND status = 'EFFECTIVE' ORDER BY rowid ASC",
            (query_id,),
        ).fetchall()
        revoked: list[PrecursorBlockTicket] = []
        for row in rows:
            conn.execute(
                "UPDATE block_tickets SET status = 'REVOKED', revoked_reason = ?, revoked_at = ? WHERE ticket_id = ?",
                (reason, revoked_at, str(row["ticket_id"])),
            )
            revoked.append(
                PrecursorBlockTicket(
                    ticket_id=str(row["ticket_id"]),
                    entry_id=str(row["entry_id"]),
                    query_id=str(row["query_id"]),
                    requester=str(row["requester"]),
                    raw_query=str(row["raw_query"]),
                    canonical_cas=str(row["canonical_cas"]),
                    canonical_name=str(row["canonical_name"]),
                    verdict_action=str(row["verdict_action"]),
                    winning_rule_id=str(row["winning_rule_id"]),
                    lexicon_version=str(row["lexicon_version"]),
                    lexicon_digest=str(row["lexicon_digest"]),
                    conflict_summary=json.loads(row["conflict_json"]),
                    created_at=str(row["created_at"]),
                    status="REVOKED",
                    revoked_reason=reason,
                    revoked_at=revoked_at,
                )
            )
        return revoked

    def _reseal_chain_from(self, conn: Any, start_rowid: int) -> None:
        """从指定物理行开始按落盘顺序重算 prev_hash/entry_hash，保证改判后哈希链连续可验。"""
        prior_row = conn.execute(
            "SELECT entry_hash FROM rewrite_audit_ledger WHERE rowid < ? ORDER BY rowid DESC LIMIT 1",
            (start_rowid,),
        ).fetchone()
        prev_hash = str(prior_row["entry_hash"]) if prior_row is not None else GENESIS_HASH
        rows = conn.execute(
            "SELECT * FROM rewrite_audit_ledger WHERE rowid >= ? ORDER BY rowid ASC",
            (start_rowid,),
        ).fetchall()
        for row in rows:
            entry_hash = self._hash_for_row(row)
            conn.execute(
                "UPDATE rewrite_audit_ledger SET prev_hash = ?, entry_hash = ? WHERE entry_id = ?",
                (prev_hash, entry_hash, str(row["entry_id"])),
            )
            prev_hash = entry_hash

    def upsert_rewrite_and_ticket(
        self,
        query_id: str,
        requester: str,
        rewrite: RewriteExpressionResult,
        decision: BlockDecision,
        release: LexiconRelease,
        revision_reason: str = "",
    ) -> LedgerUpsertResult:
        """按受理单 query_id 幂等写入；晚到规格补录触发改判并在原记录上重封，不新增第二条记录。"""
        fingerprint = compute_conclusion_fingerprint(rewrite, decision, release)
        recorded_at = _utc_now()
        conflict_count = len(decision.conflict_report.overridden_rules)
        payload_json = json.dumps(
            {
                "rewrite": rewrite.to_dict(),
                "decision": decision.to_dict(),
                "requester": requester,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM rewrite_audit_ledger WHERE query_id = ?",
                (query_id,),
            ).fetchone()

            if existing is not None and str(existing["conclusion_fingerprint"]) == fingerprint:
                # 同一受理单、同一处置结论的重试：原样返回，不新增第二条处置记录。
                entry = self._row_to_entry(existing)
                ticket_row = conn.execute(
                    "SELECT * FROM block_tickets WHERE query_id = ? AND status = 'EFFECTIVE' ORDER BY rowid DESC LIMIT 1",
                    (query_id,),
                ).fetchone()
                ticket = self._row_to_ticket(ticket_row) if ticket_row is not None else None
                return LedgerUpsertResult(
                    entry=entry,
                    ticket=ticket,
                    is_revision=False,
                    is_idempotent_replay=True,
                )

            if existing is None:
                entry_id = f"LED-{uuid.uuid4().hex[:12].upper()}"
                history: list[dict[str, Any]] = []
                prev_hash = self._latest_entry_hash(conn)
                entry_hash = compute_ledger_entry_hash(
                    entry_id=entry_id,
                    query_id=query_id,
                    raw_query=rewrite.raw_query,
                    normalized_expression=rewrite.normalized_expression,
                    canonical_cas=rewrite.canonical_cas,
                    lexicon_version=release.version,
                    lexicon_digest=release.digest,
                    verdict_action=decision.verdict_action,
                    is_blocked=decision.is_blocked,
                    is_ood=decision.is_ood,
                    prev_hash=prev_hash,
                    recorded_at=recorded_at,
                    revision=0,
                    conclusion_fingerprint=fingerprint,
                    disposition_history=history,
                )
                conn.execute(
                    """
                    INSERT INTO rewrite_audit_ledger (
                        entry_id, query_id, raw_query, normalized_expression, canonical_cas,
                        lexicon_version, lexicon_digest, verdict_action, is_blocked, is_ood,
                        cache_hit, conflict_count, prev_hash, entry_hash, payload_json, recorded_at,
                        revision, conclusion_fingerprint, disposition_history_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, '[]')
                    """,
                    (
                        entry_id,
                        query_id,
                        rewrite.raw_query,
                        rewrite.normalized_expression,
                        rewrite.canonical_cas,
                        release.version,
                        release.digest,
                        decision.verdict_action,
                        1 if decision.is_blocked else 0,
                        1 if decision.is_ood else 0,
                        1 if rewrite.cache_stats.cache_hit else 0,
                        conflict_count,
                        prev_hash,
                        entry_hash,
                        payload_json,
                        recorded_at,
                        fingerprint,
                    ),
                )
                ticket = (
                    self._build_ticket(conn, entry_id, query_id, requester, rewrite, decision, release, recorded_at)
                    if decision.is_blocked
                    else None
                )
                row = conn.execute(
                    "SELECT * FROM rewrite_audit_ledger WHERE entry_id = ?",
                    (entry_id,),
                ).fetchone()
                return LedgerUpsertResult(
                    entry=self._row_to_entry(row),
                    ticket=ticket,
                    is_revision=False,
                    is_idempotent_replay=False,
                )

            # 晚到证据导致结论变化：在原受理单上改判，原处置结论写入历史并保留原依据快照。
            entry_id = str(existing["entry_id"])
            prior_history = json.loads(existing["disposition_history_json"]) if existing["disposition_history_json"] else []
            prior_payload = json.loads(existing["payload_json"])
            prior_history.append(
                {
                    "revision": int(existing["revision"]),
                    "recorded_at": str(existing["recorded_at"]),
                    "verdict_action": str(existing["verdict_action"]),
                    "is_blocked": bool(existing["is_blocked"]),
                    "is_ood": bool(existing["is_ood"]),
                    "lexicon_version": str(existing["lexicon_version"]),
                    "lexicon_digest": str(existing["lexicon_digest"]),
                    "winning_rule_id": prior_payload.get("decision", {})
                    .get("conflict_report", {})
                    .get("winning_rule_id", ""),
                    "reason": prior_payload.get("decision", {}).get("reason", ""),
                    "decision_snapshot": prior_payload.get("decision", {}),
                    "revised_at": recorded_at,
                    "revision_reason": revision_reason or "LATE_SPEC_EVIDENCE_READJUDICATION",
                }
            )
            revoked = self._revoke_tickets_for_query(
                conn,
                query_id=query_id,
                reason=revision_reason or "LATE_SPEC_EVIDENCE_READJUDICATION",
                revoked_at=recorded_at,
            )
            conn.execute(
                """
                UPDATE rewrite_audit_ledger SET
                    raw_query = ?, normalized_expression = ?, canonical_cas = ?,
                    lexicon_version = ?, lexicon_digest = ?, verdict_action = ?,
                    is_blocked = ?, is_ood = ?, cache_hit = ?, conflict_count = ?,
                    payload_json = ?, recorded_at = ?, revision = revision + 1,
                    conclusion_fingerprint = ?, disposition_history_json = ?
                WHERE entry_id = ?
                """,
                (
                    rewrite.raw_query,
                    rewrite.normalized_expression,
                    rewrite.canonical_cas,
                    release.version,
                    release.digest,
                    decision.verdict_action,
                    1 if decision.is_blocked else 0,
                    1 if decision.is_ood else 0,
                    1 if rewrite.cache_stats.cache_hit else 0,
                    conflict_count,
                    payload_json,
                    recorded_at,
                    fingerprint,
                    json.dumps(prior_history, ensure_ascii=False, sort_keys=True),
                    entry_id,
                ),
            )
            start_rowid = int(
                conn.execute(
                    "SELECT rowid FROM rewrite_audit_ledger WHERE entry_id = ?",
                    (entry_id,),
                ).fetchone()["rowid"]
            )
            self._reseal_chain_from(conn, start_rowid)

            new_ticket = (
                self._build_ticket(conn, entry_id, query_id, requester, rewrite, decision, release, recorded_at)
                if decision.is_blocked
                else None
            )
            row = conn.execute(
                "SELECT * FROM rewrite_audit_ledger WHERE entry_id = ?",
                (entry_id,),
            ).fetchone()
            return LedgerUpsertResult(
                entry=self._row_to_entry(row),
                ticket=new_ticket,
                is_revision=True,
                is_idempotent_replay=False,
                revoked_tickets=tuple(revoked),
            )

    def append_rewrite_and_ticket(
        self,
        query_id: str,
        requester: str,
        rewrite: RewriteExpressionResult,
        decision: BlockDecision,
        release: LexiconRelease,
    ) -> tuple[RewriteLedgerEntry, PrecursorBlockTicket | None]:
        """兼容旧接口：按受理单幂等写入并返回台账记录与当前有效拦截单。"""
        outcome = self.upsert_rewrite_and_ticket(
            query_id=query_id,
            requester=requester,
            rewrite=rewrite,
            decision=decision,
            release=release,
        )
        return outcome.entry, outcome.ticket

    def _row_to_entry(self, row: Any) -> RewriteLedgerEntry:
        history = json.loads(row["disposition_history_json"]) if row["disposition_history_json"] else []
        return RewriteLedgerEntry(
            entry_id=str(row["entry_id"]),
            query_id=str(row["query_id"]),
            raw_query=str(row["raw_query"]),
            normalized_expression=str(row["normalized_expression"]),
            canonical_cas=str(row["canonical_cas"]) if row["canonical_cas"] is not None else None,
            lexicon_version=str(row["lexicon_version"]),
            lexicon_digest=str(row["lexicon_digest"]),
            verdict_action=str(row["verdict_action"]),
            is_blocked=bool(row["is_blocked"]),
            is_ood=bool(row["is_ood"]),
            cache_hit=bool(row["cache_hit"]),
            conflict_count=int(row["conflict_count"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            recorded_at=str(row["recorded_at"]),
            revision=int(row["revision"]),
            conclusion_fingerprint=str(row["conclusion_fingerprint"]),
            disposition_history=tuple(history),
        )

    def _row_to_ticket(self, row: Any) -> PrecursorBlockTicket:
        return PrecursorBlockTicket(
            ticket_id=str(row["ticket_id"]),
            entry_id=str(row["entry_id"]),
            query_id=str(row["query_id"]),
            requester=str(row["requester"]),
            raw_query=str(row["raw_query"]),
            canonical_cas=str(row["canonical_cas"]),
            canonical_name=str(row["canonical_name"]),
            verdict_action=str(row["verdict_action"]),
            winning_rule_id=str(row["winning_rule_id"]),
            lexicon_version=str(row["lexicon_version"]),
            lexicon_digest=str(row["lexicon_digest"]),
            conflict_summary=json.loads(row["conflict_json"]),
            created_at=str(row["created_at"]),
            status=str(row["status"]),
            revoked_reason=str(row["revoked_reason"]),
            revoked_at=str(row["revoked_at"]),
        )

    def get_entry_by_query_id(self, query_id: str) -> RewriteLedgerEntry | None:
        """按受理单流水号定位唯一处置记录（含改判历史）。"""
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rewrite_audit_ledger WHERE query_id = ?",
                (query_id,),
            ).fetchone()
            return self._row_to_entry(row) if row is not None else None

    def list_entries(self, lexicon_version: str | None = None, limit: int = 200) -> list[RewriteLedgerEntry]:
        with self.db.connection() as conn:
            if lexicon_version:
                rows = conn.execute(
                    "SELECT * FROM rewrite_audit_ledger WHERE lexicon_version = ? ORDER BY rowid ASC LIMIT ?",
                    (lexicon_version, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM rewrite_audit_ledger ORDER BY rowid ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_entry(r) for r in rows]

    def list_tickets(
        self,
        lexicon_version: str | None = None,
        limit: int = 200,
        status: str | None = None,
    ) -> list[PrecursorBlockTicket]:
        with self.db.connection() as conn:
            if lexicon_version and status:
                rows = conn.execute(
                    "SELECT * FROM block_tickets WHERE lexicon_version = ? AND status = ? ORDER BY rowid ASC LIMIT ?",
                    (lexicon_version, status, limit),
                ).fetchall()
            elif lexicon_version:
                rows = conn.execute(
                    "SELECT * FROM block_tickets WHERE lexicon_version = ? ORDER BY rowid ASC LIMIT ?",
                    (lexicon_version, limit),
                ).fetchall()
            elif status:
                rows = conn.execute(
                    "SELECT * FROM block_tickets WHERE status = ? ORDER BY rowid ASC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM block_tickets ORDER BY rowid ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_ticket(r) for r in rows]

    def verify_chain(self) -> ChainVerificationResult:
        """按落盘顺序逐条重算哈希链，识别任何篡改或断链记录。"""
        entries = self.list_entries(limit=100000)
        expected_prev = GENESIS_HASH
        broken: list[str] = []
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rewrite_audit_ledger ORDER BY rowid ASC LIMIT 100000"
            ).fetchall()
            for item, row in zip(entries, rows):
                recomputed = self._hash_for_row(row)
                if item.prev_hash != expected_prev or item.entry_hash != recomputed:
                    broken.append(item.entry_id)
                expected_prev = item.entry_hash
        return ChainVerificationResult(
            valid=len(broken) == 0,
            checked_entries=len(entries),
            broken_entry_ids=tuple(broken),
            latest_hash=expected_prev if entries else GENESIS_HASH,
        )

    def summarize(self) -> LedgerAuditSummary:
        entries = self.list_entries(limit=100000)
        tickets = self.list_tickets(limit=100000)
        effective_tickets = [ticket for ticket in tickets if ticket.status == "EFFECTIVE"]
        revoked_tickets = [ticket for ticket in tickets if ticket.status != "EFFECTIVE"]
        by_version: dict[str, int] = {}
        by_action: dict[str, int] = {}
        for item in entries:
            by_version[item.lexicon_version] = by_version.get(item.lexicon_version, 0) + 1
            by_action[item.verdict_action] = by_action.get(item.verdict_action, 0) + 1
        chain = self.verify_chain()
        return LedgerAuditSummary(
            total_entries=len(entries),
            blocked_entries=sum(1 for e in entries if e.is_blocked),
            ood_entries=sum(1 for e in entries if e.is_ood),
            cache_hit_entries=sum(1 for e in entries if e.cache_hit),
            ticket_count=len(tickets),
            effective_ticket_count=len(effective_tickets),
            revoked_ticket_count=len(revoked_tickets),
            revised_entry_count=sum(1 for e in entries if e.revision > 0),
            by_lexicon_version=by_version,
            by_verdict_action=by_action,
            chain_valid=chain.valid,
        )

    def export_atomic_bundle(
        self,
        output_path: str | Path,
        lexicon_version: str | None = None,
    ) -> AuditExportManifest:
        """将台账与拦截单以原子写入方式导出为可对账 JSON 审计包。"""
        entries = self.list_entries(lexicon_version=lexicon_version, limit=100000)
        tickets = self.list_tickets(lexicon_version=lexicon_version, limit=100000)
        chain = self.verify_chain()
        exported_at = _utc_now()
        bundle = {
            "exported_at": exported_at,
            "filter_lexicon_version": lexicon_version,
            "chain_verification": chain.to_dict(),
            "summary": self.summarize().to_dict(),
            "entries": [e.to_dict() for e in entries],
            "block_tickets": [t.to_dict() for t in tickets],
        }
        dest = atomic_write_json(output_path, bundle)
        return AuditExportManifest(
            export_path=str(dest),
            entry_count=len(entries),
            ticket_count=len(tickets),
            bundle_sha256=canonical_sha256(bundle),
            exported_at=exported_at,
        )
