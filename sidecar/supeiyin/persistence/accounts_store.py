from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from supeiyin.domain.models import (
    AccountSnapshot,
    AccountUsageSummary,
    AzureAccount,
    QuotaPeriod,
    TtsMode,
    UsageEvent,
)
from supeiyin.usage.billing import estimate_billable_characters


class AccountsStoreMixin:
    def create_account(
        self,
        account: AzureAccount,
        *,
        client_request_id: str | None = None,
        payload_fingerprint: str | None = None,
    ) -> AzureAccount:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO accounts (
                    id, display_name, region, credential_id, credential_version, enabled,
                    initial_billable_characters, quota_characters, reset_cycle, note,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account.id,
                    account.display_name,
                    account.region,
                    account.credential_id,
                    account.credential_version,
                    int(account.enabled),
                    max(0, int(account.initial_billable_characters)),
                    max(1, int(account.quota_characters)),
                    account.reset_cycle,
                    account.note,
                    account.created_at.isoformat(),
                ),
            )
            if client_request_id and payload_fingerprint:
                connection.execute(
                    """
                    INSERT INTO account_commands (
                        account_id, client_request_id, payload_fingerprint, accepted_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        account.id,
                        client_request_id,
                        payload_fingerprint,
                        account.created_at.isoformat(),
                    ),
                )
        return account

    def get_account_command(self, client_request_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT account_id, client_request_id, payload_fingerprint, accepted_at
                FROM account_commands
                WHERE client_request_id = ?
                """,
                (client_request_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "account_id": row["account_id"],
            "client_request_id": row["client_request_id"],
            "payload_fingerprint": row["payload_fingerprint"],
            "accepted_at": row["accepted_at"],
        }

    def list_accounts(self) -> list[AzureAccount]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM accounts ORDER BY created_at").fetchall()
        return [
            AzureAccount(
                id=row["id"],
                display_name=row["display_name"],
                region=row["region"],
                credential_id=row["credential_id"],
                credential_version=int(row["credential_version"] or 1),
                enabled=bool(row["enabled"]),
                initial_billable_characters=int(row["initial_billable_characters"] or 0),
                quota_characters=int(row["quota_characters"] or 2_000_000),
                reset_cycle=row["reset_cycle"] or "none",
                note=row["note"] or "",
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]

    @staticmethod
    def _row_to_account(row: sqlite3.Row) -> AzureAccount:
        return AzureAccount(
            id=row["id"],
            display_name=row["display_name"],
            region=row["region"],
            credential_id=row["credential_id"],
            credential_version=int(row["credential_version"] or 1),
            enabled=bool(row["enabled"]),
            initial_billable_characters=int(row["initial_billable_characters"] or 0),
            quota_characters=int(row["quota_characters"] or 2_000_000),
            reset_cycle=row["reset_cycle"] or "none",
            note=row["note"] or "",
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def get_account(self, account_id: str) -> AzureAccount:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
        if row is None:
            raise KeyError(account_id)
        return self._row_to_account(row)

    def get_account_snapshot_for_job(self, job_id: str) -> AccountSnapshot:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM account_snapshots WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is not None:
            return self._account_snapshot_from_row(row)
        job = self.get_job(job_id)
        account = self.get_account(job.account_id)
        snapshot = AccountSnapshot(
            id=job.account_snapshot_id or f"account_snapshot_{job.id}",
            job_id=job.id,
            account_id=account.id,
            display_name=account.display_name,
            region=account.region,
            credential_id=account.credential_id,
            credential_version=account.credential_version,
            created_at=job.created_at,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT OR IGNORE INTO account_snapshots (
                    id, job_id, account_id, display_name, region,
                    credential_id, credential_version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot.id,
                    snapshot.job_id,
                    snapshot.account_id,
                    snapshot.display_name,
                    snapshot.region,
                    snapshot.credential_id,
                    snapshot.credential_version,
                    snapshot.created_at.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE jobs SET account_snapshot_id = ? WHERE id = ?",
                (snapshot.id, job.id),
            )
        return snapshot

    @staticmethod
    def _account_snapshot_from_row(row: sqlite3.Row) -> AccountSnapshot:
        return AccountSnapshot(
            id=row["id"],
            job_id=row["job_id"],
            account_id=row["account_id"],
            display_name=row["display_name"],
            region=row["region"],
            credential_id=row["credential_id"],
            credential_version=int(row["credential_version"] or 1),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def update_account(
        self,
        account_id: str,
        *,
        display_name: str | None = None,
        region: str | None = None,
        credential_id: str | None = None,
        credential_version: int | None = None,
        enabled: bool | None = None,
        initial_billable_characters: int | None = None,
        quota_characters: int | None = None,
        reset_cycle: str | None = None,
        note: str | None = None,
    ) -> AzureAccount:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            if row is None:
                raise KeyError(account_id)
            current = self._row_to_account(row)
            next_display_name = display_name if display_name is not None else current.display_name
            next_region = region if region is not None else current.region
            next_credential_id = (
                credential_id if credential_id is not None else current.credential_id
            )
            next_credential_version = (
                max(1, int(credential_version))
                if credential_version is not None
                else current.credential_version
            )
            next_enabled = enabled if enabled is not None else current.enabled
            next_initial = (
                max(0, int(initial_billable_characters))
                if initial_billable_characters is not None
                else current.initial_billable_characters
            )
            next_quota = (
                max(1, int(quota_characters))
                if quota_characters is not None
                else current.quota_characters
            )
            next_reset_cycle = reset_cycle if reset_cycle is not None else current.reset_cycle
            next_note = note if note is not None else current.note
            cursor = connection.execute(
                """
                UPDATE accounts SET display_name = ?, region = ?, credential_id = ?,
                    credential_version = ?, enabled = ?,
                    initial_billable_characters = ?, quota_characters = ?,
                    reset_cycle = ?, note = ?
                WHERE id = ?
                """,
                (
                    next_display_name,
                    next_region,
                    next_credential_id,
                    next_credential_version,
                    int(next_enabled),
                    next_initial,
                    next_quota,
                    next_reset_cycle,
                    next_note,
                    account_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(account_id)
        return self.get_account(account_id)

    def delete_account(self, account_id: str) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            if cursor.rowcount != 1:
                raise KeyError(account_id)

    def credential_snapshot_reference_count(self, credential_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS reference_count
                FROM account_snapshots
                WHERE credential_id = ?
                """,
                (credential_id,),
            ).fetchone()
        return int(row["reference_count"] or 0)

    def record_usage_event(
        self,
        *,
        account_id: str,
        job_id: str,
        scope: str,
        characters: int | None = None,
        text: str | None = None,
        text_characters: int | None = None,
        azure_billable_chars: int | None = None,
        submitted_billable_characters: int | None = None,
        provider_reported_chars: int | None = None,
        mode: TtsMode | str,
        region: str,
        voice_name: str,
        charge_basis: str = "success",
        request_id: str | None = None,
        logical_operation_id: str | None = None,
        physical_attempt_id: str | None = None,
        account_snapshot_id: str | None = None,
        quota_period: str | None = None,
        adjustment_characters: int = 0,
    ) -> bool:
        if text is not None:
            text_characters = len(text)
            azure_billable_chars = estimate_billable_characters(text)
        if text_characters is None:
            text_characters = characters or 0
        if azure_billable_chars is None:
            azure_billable_chars = characters if characters is not None else text_characters
        if characters is None:
            characters = azure_billable_chars
        if submitted_billable_characters is None:
            submitted_billable_characters = (
                azure_billable_chars if charge_basis != "adjustment" else 0
            )
        if azure_billable_chars <= 0:
            return False
        now = datetime.now(UTC)
        mode_value = mode.value if isinstance(mode, TtsMode) else str(mode)
        logical_operation_id = logical_operation_id or f"{job_id}:{scope}"
        physical_attempt_id = physical_attempt_id or (
            f"request:{request_id}" if request_id else f"logical:{logical_operation_id}"
        )
        if account_snapshot_id is None:
            try:
                account_snapshot_id = self.get_job(job_id).account_snapshot_id
            except KeyError:
                account_snapshot_id = None
        quota_period = quota_period or self._quota_period(account_id, now)
        event = UsageEvent(
            id=f"usage_attempt_{physical_attempt_id}",
            account_id=account_id,
            job_id=job_id,
            scope=scope,
            characters=azure_billable_chars,
            text_characters=text_characters,
            azure_billable_chars=azure_billable_chars,
            mode=mode_value,
            region=region,
            voice_name=voice_name,
            provider_reported_chars=provider_reported_chars,
            submitted_billable_characters=max(0, int(submitted_billable_characters)),
            charge_basis=charge_basis,
            request_id=request_id,
            logical_operation_id=logical_operation_id,
            physical_attempt_id=physical_attempt_id,
            account_snapshot_id=account_snapshot_id,
            quota_period=quota_period,
            adjustment_characters=int(adjustment_characters),
            created_at=now,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO usage_attempts (
                    id, account_id, account_snapshot_id, job_id,
                    logical_operation_id, physical_attempt_id, scope,
                    characters, text_characters, azure_billable_chars,
                    submitted_billable_characters, provider_reported_chars,
                    adjustment_characters,
                mode, region, voice_name, charge_basis, quota_period,
                note, request_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.account_id,
                    event.account_snapshot_id,
                    event.job_id,
                    event.logical_operation_id,
                    event.physical_attempt_id,
                    event.scope,
                    event.characters,
                    event.text_characters,
                    event.azure_billable_chars,
                    event.submitted_billable_characters,
                    event.provider_reported_chars,
                    event.adjustment_characters,
                    event.mode,
                    event.region,
                    event.voice_name,
                    event.charge_basis,
                    event.quota_period,
                    event.note,
                    event.request_id,
                    event.created_at.isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def _quota_period(self, account_id: str, at: datetime) -> str:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT current_period_id
                FROM account_quota_state
                WHERE account_id = ?
                """,
                (account_id,),
            ).fetchone()
        if row is not None:
            return str(row["current_period_id"])
        try:
            reset_cycle = self.get_account(account_id).reset_cycle.lower()
        except KeyError:
            return "lifetime"
        if reset_cycle == "monthly":
            return at.strftime("%Y-%m")
        if reset_cycle in {"yearly", "annual"}:
            return at.strftime("%Y")
        return "lifetime"

    def record_usage_adjustment(
        self,
        *,
        account_id: str,
        characters: int,
        note: str = "",
    ) -> UsageEvent:
        if int(characters) == 0:
            raise ValueError("usage adjustment cannot be zero")
        account = self.get_account(account_id)
        now = datetime.now(UTC)
        period = self._quota_period(account_id, now)
        adjustment_id = f"usage_adjustment_{uuid4().hex}"
        event = UsageEvent(
            id=adjustment_id,
            account_id=account_id,
            job_id=adjustment_id,
            scope="manual-adjustment",
            characters=0,
            text_characters=0,
            azure_billable_chars=0,
            mode="adjustment",
            region=account.region,
            voice_name="-",
            charge_basis="manual_adjustment",
            logical_operation_id=adjustment_id,
            physical_attempt_id=adjustment_id,
            quota_period=period,
            adjustment_characters=int(characters),
            note=note.strip(),
            created_at=now,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO usage_attempts (
                    id, account_id, account_snapshot_id, job_id,
                    logical_operation_id, physical_attempt_id, scope,
                    characters, text_characters, azure_billable_chars,
                    provider_reported_chars, adjustment_characters,
                    mode, region, voice_name, charge_basis, quota_period,
                    note, request_id, created_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, 0, 0, 0, NULL, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    event.id,
                    event.account_id,
                    event.job_id,
                    event.logical_operation_id,
                    event.physical_attempt_id,
                    event.scope,
                    event.adjustment_characters,
                    event.mode,
                    event.region,
                    event.voice_name,
                    event.charge_basis,
                    event.quota_period,
                    event.note,
                    event.created_at.isoformat(),
                ),
            )
        return event

    def start_new_quota_period(
        self,
        account_id: str,
        *,
        opening_balance: int = 0,
        timezone: str = "UTC",
    ) -> QuotaPeriod:
        self.get_account(account_id)
        now = datetime.now(UTC)
        period = QuotaPeriod(
            id=f"quota_period_{uuid4().hex}",
            account_id=account_id,
            starts_at=now,
            timezone=timezone.strip() or "UTC",
            opening_balance=max(0, int(opening_balance)),
            created_at=now,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT current_period_id FROM account_quota_state WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            if current is not None:
                connection.execute(
                    "UPDATE quota_periods SET closed_at = ? WHERE id = ?",
                    (now.isoformat(), current["current_period_id"]),
                )
            connection.execute(
                """
                INSERT INTO quota_periods (
                    id, account_id, starts_at, ends_at, timezone,
                    opening_balance, closed_at, created_at
                ) VALUES (?, ?, ?, NULL, ?, ?, NULL, ?)
                """,
                (
                    period.id,
                    period.account_id,
                    period.starts_at.isoformat(),
                    period.timezone,
                    period.opening_balance,
                    period.created_at.isoformat(),
                ),
            )
            connection.execute(
                """
                INSERT INTO account_quota_state (account_id, current_period_id)
                VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    current_period_id = excluded.current_period_id
                """,
                (account_id, period.id),
            )
        return period

    def get_quota_period(self, period_id: str) -> QuotaPeriod:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM quota_periods WHERE id = ?",
                (period_id,),
            ).fetchone()
        if row is None:
            raise KeyError(period_id)
        return QuotaPeriod(
            id=row["id"],
            account_id=row["account_id"],
            starts_at=datetime.fromisoformat(row["starts_at"]),
            timezone=row["timezone"],
            opening_balance=int(row["opening_balance"] or 0),
            ends_at=(
                datetime.fromisoformat(row["ends_at"]) if row["ends_at"] else None
            ),
            closed_at=(
                datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None
            ),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def account_usage_summary(self, account_id: str) -> AccountUsageSummary:
        try:
            account = self.get_account(account_id)
            initial_billable_characters = max(0, int(account.initial_billable_characters))
            quota_characters = max(1, int(account.quota_characters))
        except KeyError:
            # Older local ledgers and tests can contain usage events before an
            # account row exists. Keep summaries readable instead of failing.
            initial_billable_characters = 0
            quota_characters = 2_000_000
        quota_period = self._quota_period(account_id, datetime.now(UTC))
        try:
            opening_balance = self.get_quota_period(quota_period).opening_balance
        except KeyError:
            opening_balance = initial_billable_characters
        today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT
                    COALESCE(SUM(text_characters), 0) AS total_text_characters,
                    COALESCE(
                        SUM(azure_billable_chars + adjustment_characters),
                        0
                    ) AS total_billable_characters,
                    COALESCE(SUM(provider_reported_chars), 0)
                        AS provider_reported_characters,
                    COALESCE(SUM(submitted_billable_characters), 0)
                        AS submitted_billable_characters,
                    COALESCE(SUM(CASE WHEN mode = 'rest'
                        THEN azure_billable_chars + adjustment_characters ELSE 0 END), 0)
                        AS rest_billable_characters,
                    COALESCE(SUM(CASE WHEN mode = 'batch'
                        THEN azure_billable_chars + adjustment_characters ELSE 0 END), 0)
                        AS batch_billable_characters,
                    COALESCE(
                        SUM(CASE WHEN mode = 'preview'
                            THEN azure_billable_chars + adjustment_characters ELSE 0 END),
                        0
                    )
                        AS preview_billable_characters,
                    COALESCE(
                        SUM(CASE WHEN mode = 'recovery'
                            THEN azure_billable_chars + adjustment_characters ELSE 0 END),
                        0
                    )
                        AS recovery_billable_characters
                FROM usage_attempts
                WHERE account_id = ? AND quota_period = ?
                """,
                (account_id, quota_period),
            ).fetchone()
            today_row = connection.execute(
                """
                SELECT COALESCE(SUM(azure_billable_chars + adjustment_characters), 0)
                    AS today_billable_characters
                FROM usage_attempts
                WHERE account_id = ? AND created_at >= ?
                """,
                (account_id, today_start.isoformat()),
            ).fetchone()
        ledger_billable = int(row["total_billable_characters"] or 0)
        total_billable = max(0, ledger_billable + opening_balance)
        today_billable = int(today_row["today_billable_characters"] or 0)
        return AccountUsageSummary(
            account_id=account_id,
            total_characters=total_billable,
            total_text_characters=int(row["total_text_characters"] or 0),
            total_billable_characters=total_billable,
            submitted_billable_characters=int(
                row["submitted_billable_characters"] or 0
            ),
            provider_reported_characters=int(row["provider_reported_characters"] or 0),
            rest_billable_characters=int(row["rest_billable_characters"] or 0),
            batch_billable_characters=int(row["batch_billable_characters"] or 0),
            preview_billable_characters=int(row["preview_billable_characters"] or 0),
            recovery_billable_characters=int(row["recovery_billable_characters"] or 0),
            today_billable_characters=max(0, today_billable),
            daily_quota_characters=1_000_000,
            daily_warning_threshold=800_000,
            daily_critical_threshold=1_000_000,
            quota_characters=quota_characters,
            warning_threshold=round(quota_characters * 0.8),
            critical_threshold=round(quota_characters * 0.95),
            quota_period=quota_period,
        )

    def update_usage_provider_reported_chars(
        self,
        *,
        job_id: str,
        scope: str,
        provider_reported_chars: int,
        logical_operation_id: str | None = None,
    ) -> bool:
        if provider_reported_chars <= 0:
            return False
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE usage_attempts
                SET provider_reported_chars = ?, charge_basis = ?
                WHERE logical_operation_id = ?
                """,
                (
                    int(provider_reported_chars),
                    "provider_reported",
                    logical_operation_id or f"{job_id}:{scope}",
                ),
            )
        return cursor.rowcount > 0

    def list_account_usage_events(
        self,
        account_id: str,
        *,
        job_id: str | None = None,
        limit: int = 20,
    ) -> list[UsageEvent]:
        with self._connect() as connection:
            clauses = ["account_id = ?"]
            params: list[object] = [account_id]
            if job_id is not None:
                clauses.append("job_id = ?")
                params.append(job_id)
            params.append(limit)
            rows = connection.execute(
                f"""
                SELECT * FROM usage_attempts
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._usage_event_from_row(row) for row in rows]

    def account_usage_ledger(
        self,
        account_id: str,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, object]:
        page = max(1, page)
        page_size = min(200, max(1, page_size))
        offset = (page - 1) * page_size
        with self._connect() as connection:
            total_row = connection.execute(
                """
                SELECT COUNT(*) AS total FROM (
                    SELECT job_id FROM usage_attempts WHERE account_id = ? GROUP BY job_id
                )
                """,
                (account_id,),
            ).fetchone()
            rows = connection.execute(
                """
                SELECT
                    usage_attempts.job_id AS job_id,
                    COALESCE(jobs.display_name,
                        CASE
                            WHEN usage_attempts.job_id LIKE 'preview%' THEN '试听'
                            ELSE usage_attempts.job_id
                        END
                    ) AS job_name,
                    MIN(usage_attempts.mode) AS mode,
                    MAX(usage_attempts.region) AS region,
                    MAX(usage_attempts.voice_name) AS voice_name,
                    COUNT(*) AS event_count,
                    SUM(usage_attempts.text_characters) AS text_characters,
                    SUM(
                        usage_attempts.azure_billable_chars
                        + usage_attempts.adjustment_characters
                    ) AS azure_billable_chars,
                    SUM(usage_attempts.submitted_billable_characters)
                        AS submitted_billable_characters,
                    SUM(COALESCE(usage_attempts.provider_reported_chars, 0))
                        AS provider_reported_chars,
                    MAX(usage_attempts.created_at) AS created_at
                FROM usage_attempts
                LEFT JOIN jobs ON jobs.id = usage_attempts.job_id
                WHERE usage_attempts.account_id = ?
                GROUP BY usage_attempts.job_id
                ORDER BY created_at DESC, usage_attempts.job_id DESC
                LIMIT ? OFFSET ?
                """,
                (account_id, page_size, offset),
            ).fetchall()
        return {
            "page": page,
            "page_size": page_size,
            "total": int(total_row["total"] or 0),
            "items": [
                {
                    "job_id": row["job_id"],
                    "job_name": row["job_name"],
                    "mode": row["mode"],
                    "region": row["region"],
                    "voice_name": row["voice_name"],
                    "event_count": int(row["event_count"] or 0),
                    "text_characters": int(row["text_characters"] or 0),
                    "azure_billable_chars": int(row["azure_billable_chars"] or 0),
                    "submitted_billable_characters": int(
                        row["submitted_billable_characters"] or 0
                    ),
                    "provider_reported_chars": int(row["provider_reported_chars"] or 0),
                    "created_at": row["created_at"],
                }
                for row in rows
            ],
        }

    @staticmethod
    def _usage_event_from_row(row: sqlite3.Row) -> UsageEvent:
        return UsageEvent(
            id=row["id"],
            account_id=row["account_id"],
            job_id=row["job_id"],
            scope=row["scope"],
            characters=int(row["characters"]),
            text_characters=int(row["text_characters"] or row["characters"] or 0),
            azure_billable_chars=int(row["azure_billable_chars"] or row["characters"] or 0),
            mode=row["mode"],
            region=row["region"],
            voice_name=row["voice_name"],
            provider_reported_chars=(
                int(row["provider_reported_chars"])
                if row["provider_reported_chars"] is not None
                else None
            ),
            submitted_billable_characters=int(
                row["submitted_billable_characters"] or 0
            ),
            charge_basis=row["charge_basis"],
            request_id=row["request_id"],
            logical_operation_id=row["logical_operation_id"],
            physical_attempt_id=row["physical_attempt_id"],
            account_snapshot_id=row["account_snapshot_id"],
            quota_period=row["quota_period"],
            adjustment_characters=int(row["adjustment_characters"] or 0),
            note=row["note"] or "",
            created_at=datetime.fromisoformat(row["created_at"]),
        )
