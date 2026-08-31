from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    data = json.loads(sys.stdin.read())
    key = str(data.get("api_key") or "").strip()
    region = str(data.get("region") or "").strip() or "eastus"
    if not key:
        raise SystemExit("input config does not contain api_key")

    repo_root = Path(__file__).resolve().parents[1] / "sidecar"
    sys.path.insert(0, str(repo_root))

    from supeiyin.accounts.credentials import CredentialStore
    from supeiyin.domain.models import AzureAccount
    from supeiyin.persistence.repository import Repository

    data_dir = (
        Path(os.environ["LOCALAPPDATA"])
        / "com.inkforge.supeiyin"
        / "sidecar"
    )
    repository = Repository(data_dir / "jobs.db")
    credentials = CredentialStore()

    existing = repository.list_accounts()
    for account in existing:
        if account.display_name == "河豚一号" and account.region == region:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "account_id": account.id,
                        "region": account.region,
                        "created": False,
                    },
                    ensure_ascii=False,
                )
            )
            return 0

    credential_id = credentials.put(key)
    account = AzureAccount.new(
        display_name="河豚一号",
        region=region,
        credential_id=credential_id,
    )
    repository.create_account(account)
    print(
        json.dumps(
            {
                "ok": True,
                "account_id": account.id,
                "region": account.region,
                "created": True,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
