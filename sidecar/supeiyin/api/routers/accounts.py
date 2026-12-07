from __future__ import annotations

import asyncio
import hashlib
import time
from csv import DictWriter
from dataclasses import replace
from io import StringIO
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Response, status

from supeiyin.api import app as app_module
from supeiyin.api.context import AppContext
from supeiyin.api.schemas import (
    CreateAccountPayload,
    PreviewVoicePayload,
    QuotaPeriodResetPayload,
    UpdateAccountPayload,
    UsageAdjustmentPayload,
    _csv_safe_row,
    _payload_fingerprint,
)
from supeiyin.api.serializers import (
    _account_health_payload,
    _serialize_account,
    _serialize_account_detail,
    _serialize_usage_summary,
)
from supeiyin.api.system_probes import (
    _default_preview_text,
    _load_account_secret,
    _load_account_secret_sync,
)
from supeiyin.domain.models import AzureAccount, VoiceSettings
from supeiyin.engine.errors import (
    AuthenticationError,
    AzureServiceError,
    NetworkConnectError,
    NetworkReadError,
    RateLimitError,
)
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.text.ssml import build_ssml


def build_accounts_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    repository = ctx.repository
    database_executor = ctx.database_executor
    credentials = ctx.credentials
    catalog_factory = ctx.catalog_factory
    catalog_cache = ctx.catalog_cache
    batch_capability_cache = ctx.batch_capability_cache
    account_create_lock = ctx.account_create_lock
    timing_recorder = ctx.timing_recorder

    @router.post("/accounts", status_code=status.HTTP_201_CREATED)
    async def create_account(payload: CreateAccountPayload) -> dict[str, object]:
        def persist() -> AzureAccount:
            fingerprint = _payload_fingerprint(payload)
            request_id = payload.client_request_id
            with account_create_lock:
                if request_id:
                    existing = repository.get_account_command(request_id)
                    if existing is not None:
                        if existing["payload_fingerprint"] != fingerprint:
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    "client_request_id 已被另一份账号请求占用；"
                                    "原账号和密钥未被覆盖。"
                                ),
                            )
                        try:
                            return repository.get_account(str(existing["account_id"]))
                        except KeyError as exc:
                            raise HTTPException(
                                status_code=409,
                                detail=("账号幂等记录存在但关联账号缺失，请先导出诊断包。"),
                            ) from exc
                request_digest = (
                    hashlib.sha256(f"account:{request_id}".encode()).hexdigest()[:24]
                    if request_id
                    else None
                )
                credential_id = credentials.put(
                    payload.api_key,
                    credential_id=(
                        f"credential_request_{request_digest}" if request_digest else None
                    ),
                )
                account = AzureAccount.new(
                    display_name=payload.display_name,
                    region=payload.region,
                    credential_id=credential_id,
                    initial_billable_characters=payload.initial_billable_characters,
                    quota_characters=payload.quota_characters,
                    reset_cycle=payload.reset_cycle,
                    note=payload.note,
                )
                if request_digest:
                    account = replace(account, id=f"account_request_{request_digest}")
                try:
                    repository.create_account(
                        account,
                        client_request_id=request_id,
                        payload_fingerprint=fingerprint if request_id else None,
                    )
                except BaseException:
                    credentials.delete(credential_id)
                    raise
                return account

        account = await database_executor.run(persist)
        return _serialize_account(account)

    @router.get("/accounts")
    async def list_accounts() -> list[dict[str, object]]:
        accounts = await database_executor.run(repository.list_accounts)
        return [_serialize_account(account) for account in accounts]

    @router.get("/accounts/{account_id}")
    async def get_account(account_id: str) -> dict[str, object]:
        try:
            account = await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        api_key = await asyncio.to_thread(
            credentials.get,
            account.credential_id,
        )
        return await database_executor.run(
            _serialize_account_detail,
            account,
            api_key=api_key,
            repository=repository,
        )

    @router.patch("/accounts/{account_id}")
    async def update_account(account_id: str, payload: UpdateAccountPayload) -> dict[str, object]:
        try:
            account = await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        should_clear_batch_cache = payload.api_key is not None or (
            payload.region is not None and payload.region != account.region
        )
        next_credential_id = account.credential_id
        next_credential_version = account.credential_version
        if payload.api_key is not None:
            next_credential_id = await asyncio.to_thread(credentials.put, payload.api_key)
            next_credential_version += 1
        try:
            updated = await database_executor.run(
                repository.update_account,
                account_id,
                display_name=payload.display_name,
                region=payload.region,
                credential_id=next_credential_id,
                credential_version=next_credential_version,
                enabled=payload.enabled,
                initial_billable_characters=payload.initial_billable_characters,
                quota_characters=payload.quota_characters,
                reset_cycle=payload.reset_cycle,
                note=payload.note,
            )
        except KeyError as exc:
            if next_credential_id != account.credential_id:
                await asyncio.to_thread(credentials.delete, next_credential_id)
            raise HTTPException(status_code=404, detail="account not found") from exc
        if (
            next_credential_id != account.credential_id
            and await database_executor.run(
                repository.credential_snapshot_reference_count,
                account.credential_id,
            )
            == 0
        ):
            await asyncio.to_thread(credentials.delete, account.credential_id)
        if should_clear_batch_cache and batch_capability_cache is not None:
            batch_capability_cache.clear_account(account.credential_id)
            batch_capability_cache.clear_account(next_credential_id)
        if should_clear_batch_cache:
            catalog_cache.delete(account_id)
        return _serialize_account(updated)

    @router.get("/accounts/{account_id}/usage-summary")
    async def account_usage_summary(account_id: str) -> dict[str, object]:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        summary = await database_executor.run(repository.account_usage_summary, account_id)
        return _serialize_usage_summary(summary)

    @router.post(
        "/accounts/{account_id}/usage-adjustments",
        status_code=status.HTTP_201_CREATED,
    )
    async def create_usage_adjustment(
        account_id: str,
        payload: UsageAdjustmentPayload,
    ) -> dict[str, object]:
        try:
            event = await database_executor.run(
                repository.record_usage_adjustment,
                account_id=account_id,
                characters=payload.characters,
                note=payload.note,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        return {
            "id": event.id,
            "account_id": event.account_id,
            "job_id": event.job_id,
            "scope": event.scope,
            "mode": event.mode,
            "adjustment_characters": event.adjustment_characters,
            "quota_period": event.quota_period,
            "note": event.note,
            "created_at": event.created_at.isoformat(),
        }

    @router.post(
        "/accounts/{account_id}/quota-periods/reset",
        status_code=status.HTTP_201_CREATED,
    )
    async def reset_account_quota_period(
        account_id: str,
        payload: QuotaPeriodResetPayload,
    ) -> dict[str, object]:
        try:
            period = await database_executor.run(
                repository.start_new_quota_period,
                account_id,
                opening_balance=payload.opening_balance,
                timezone=payload.timezone,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        return {
            "id": period.id,
            "account_id": period.account_id,
            "starts_at": period.starts_at.isoformat(),
            "ends_at": period.ends_at.isoformat() if period.ends_at else None,
            "timezone": period.timezone,
            "opening_balance": period.opening_balance,
            "closed_at": period.closed_at.isoformat() if period.closed_at else None,
            "created_at": period.created_at.isoformat(),
        }

    @router.get("/accounts/{account_id}/usage-ledger")
    async def account_usage_ledger(
        account_id: str,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, object]:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        return await database_executor.run(
            repository.account_usage_ledger,
            account_id,
            page=page,
            page_size=page_size,
        )

    @router.get("/accounts/{account_id}/usage-events")
    async def account_usage_events(
        account_id: str,
        job_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        events = await database_executor.run(
            repository.list_account_usage_events,
            account_id,
            job_id=job_id,
            limit=limit,
        )
        return [
            {
                "id": event.id,
                "job_id": event.job_id,
                "scope": event.scope,
                "characters": event.characters,
                "text_characters": event.text_characters,
                "azure_billable_chars": event.azure_billable_chars,
                "submitted_billable_characters": event.submitted_billable_characters,
                "provider_reported_chars": event.provider_reported_chars,
                "adjustment_characters": event.adjustment_characters,
                "mode": event.mode,
                "region": event.region,
                "voice_name": event.voice_name,
                "charge_basis": event.charge_basis,
                "quota_period": event.quota_period,
                "note": event.note,
                "request_id": event.request_id,
                "created_at": event.created_at.isoformat(),
            }
            for event in events
        ]

    @router.get("/accounts/{account_id}/usage-ledger.csv")
    async def account_usage_ledger_csv(account_id: str) -> Response:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc

        def load_all_ledger_items() -> list[dict[str, object]]:
            all_items: list[dict[str, object]] = []
            page = 1
            batch_size = 200
            while True:
                ledger = repository.account_usage_ledger(
                    account_id,
                    page=page,
                    page_size=batch_size,
                )
                items = list(ledger["items"])
                all_items.extend(items)
                if len(items) < batch_size or len(all_items) >= int(ledger["total"]):
                    break
                page += 1
            return all_items

        items = await database_executor.run(load_all_ledger_items)
        stream = StringIO()
        fieldnames = [
            "job_id",
            "job_name",
            "mode",
            "region",
            "voice_name",
            "event_count",
            "text_characters",
            "azure_billable_chars",
            "submitted_billable_characters",
            "provider_reported_chars",
            "created_at",
        ]
        writer = DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(_csv_safe_row(item, fieldnames) for item in items)
        return Response(content=stream.getvalue(), media_type="text/csv; charset=utf-8")

    @router.delete("/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_account(account_id: str) -> Response:
        try:
            account = await database_executor.run(repository.get_account, account_id)
            await database_executor.run(repository.delete_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        if (
            await database_executor.run(
                repository.credential_snapshot_reference_count,
                account.credential_id,
            )
            == 0
        ):
            await asyncio.to_thread(credentials.delete, account.credential_id)
        catalog_cache.delete(account_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post("/accounts/{account_id}/test")
    async def test_account(account_id: str) -> dict[str, object]:
        with timing_recorder.measure("credential_decrypt"):
            account, api_key = await _load_account_secret(
                repository,
                credentials,
                account_id,
            )
        usage = await database_executor.run(repository.account_usage_summary, account.id)
        health_started = time.perf_counter()
        try:
            voices_started = time.perf_counter()
            try:
                voices = await catalog_factory(api_key, account.region).list_voices()
            finally:
                timing_recorder.record(
                    "voices_list",
                    (time.perf_counter() - voices_started) * 1000,
                )
        except AuthenticationError as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="invalid_key",
                last_error=str(exc),
            )
        except RateLimitError as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="rate_limited",
                last_error=str(exc),
            )
        except (NetworkConnectError, NetworkReadError) as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="unreachable",
                last_error=str(exc),
            )
        except AzureServiceError as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="azure_error",
                last_error=str(exc),
            )
        finally:
            timing_recorder.record(
                "azure_account_health",
                (time.perf_counter() - health_started) * 1000,
            )
        return _account_health_payload(
            usage=usage,
            voice_count=len(voices),
            status_value="ok",
            last_error=None,
        )

    @router.get("/accounts/{account_id}/voices")
    async def list_account_voices(
        account_id: str,
        refresh: bool = True,
    ) -> list[dict[str, object]]:
        if refresh:
            with timing_recorder.measure("credential_decrypt"):
                account, api_key = await _load_account_secret(
                    repository,
                    credentials,
                    account_id,
                )
            voices_started = time.perf_counter()
            try:
                voices = await catalog_factory(api_key, account.region).list_voices()
            finally:
                elapsed_ms = (time.perf_counter() - voices_started) * 1000
                timing_recorder.record(
                    "voices_list",
                    elapsed_ms,
                )
                # voices/list is also the startup account-health probe; record
                # both requested stages without making a duplicate Azure call.
                timing_recorder.record("azure_account_health", elapsed_ms)
            await asyncio.to_thread(catalog_cache.put, account, voices)
        else:
            try:
                account = await database_executor.run(repository.get_account, account_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="account not found") from exc
            if not account.enabled:
                raise HTTPException(status_code=422, detail="账号已停用")
            with timing_recorder.measure("cached_voices_read"):
                voices = await asyncio.to_thread(catalog_cache.get, account)
        return [
            {
                "short_name": voice.short_name,
                "locale": voice.locale,
                "gender": voice.gender,
                "local_name": voice.local_name,
                "voice_type": voice.voice_type,
                "sample_rate_hertz": voice.sample_rate_hertz,
                "styles": list(voice.styles),
            }
            for voice in voices
        ]

    @router.post("/accounts/{account_id}/preview")
    async def preview_voice(account_id: str, payload: PreviewVoicePayload) -> dict[str, object]:
        account, api_key = await _load_account_secret(
            repository,
            credentials,
            account_id,
        )
        voice = VoiceSettings(
            short_name=payload.voice.short_name,
            output_format=payload.voice.output_format,
            rate=payload.voice.rate,
            pitch_hz=payload.voice.pitch_hz,
            volume=payload.voice.volume,
            style=payload.voice.style,
            style_degree=payload.voice.style_degree,
        )
        text = (payload.text or _default_preview_text(payload.language)).strip()
        if not text:
            text = _default_preview_text(payload.language)
        preview_dir = repository.database_path.parent / "previews"
        preview_dir.mkdir(parents=True, exist_ok=True)
        safe_voice = safe_output_name(voice.short_name.replace(":", "_"))
        output_path = preview_dir / (
            f"preview_{safe_voice}_{uuid4().hex[:8]}{output_extension(voice.output_format)}"
        )
        try:
            result = await app_module.RestSynthesizer(api_key, account.region).synthesize(
                ssml=build_ssml(text, language=payload.language, settings=voice),
                output_path=output_path,
                output_format=voice.output_format,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"{type(exc).__name__}: {exc}"[:500],
            ) from exc
        await database_executor.run(
            repository.record_usage_event,
            account_id=account.id,
            job_id=f"preview-{uuid4().hex}",
            scope="preview",
            text=text,
            mode="preview",
            region=account.region,
            voice_name=voice.short_name,
            charge_basis="success",
            request_id=result.request_id,
        )
        return {
            "audio_path": str(result.output_path),
            "byte_size": result.byte_size,
            "request_id": result.request_id,
            "elapsed_seconds": result.elapsed_seconds,
        }

    return router
