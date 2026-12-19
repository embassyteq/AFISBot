import hashlib
import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

from data.cloud_sync import AFISCloudSync
from routes.risk_set import build_user_risk_policy, normalize_trade_pair

HEARTBEAT_TTL_SECONDS = 45
PAGE_SIZE = 1000
ALLOWED_TRADE_PAIRS = ("All Pairs", "GBPUSD", "XAUUSD")


class WorkerShardCoordinator:
    """
    Dynamic consistent-hash shard coordinator backed by Supabase.
    """

    def __init__(self, worker_id: str = ""):
        env_id = (
            worker_id
            or os.getenv("WORKER_ID", "").strip()
            or os.getenv("RAILWAY_REPLICA_ID", "").strip()
        )
        if not env_id:
            host = socket.gethostname()
            env_id = f"{host}-{uuid.uuid4().hex[:8]}"
        self.worker_id = env_id
        self.shard_index = 0
        self.total_shards = 1
        self.coordination_healthy = False

    def heartbeat_and_resolve_shard(
        self, cloud: AFISCloudSync, active_count: int = 0
    ) -> Tuple[int, int]:
        if not cloud.client:
            self.coordination_healthy = False
            self.shard_index, self.total_shards = 0, 1
            return 0, 1

        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(seconds=HEARTBEAT_TTL_SECONDS)).isoformat()
        try:
            cloud.client.table("afis_workers").upsert(
                {
                    "worker_id": self.worker_id,
                    "last_seen": now.isoformat(),
                    "active_accounts": int(active_count),
                }
            ).execute()

            cloud.client.table("afis_workers").delete().lt("last_seen", cutoff).execute()

            res = cloud.client.table("afis_workers").select("worker_id").gte("last_seen", cutoff).execute()
            live_ids = sorted({str(r["worker_id"]).strip() for r in (res.data or []) if r.get("worker_id")})
            if self.worker_id not in live_ids:
                live_ids.append(self.worker_id)
                live_ids.sort()

            self.total_shards = max(1, len(live_ids))
            self.shard_index = live_ids.index(self.worker_id)
            self.coordination_healthy = True
        except Exception as e:
            logging.warning("Shard coordinator fallback [%s]: %s", self.worker_id, e)
            self.coordination_healthy = False
            self.shard_index, self.total_shards = 0, 1

        return self.shard_index, self.total_shards
    def owns_username(self, username: str) -> bool:
        if not self.coordination_healthy:
            return False
        if self.total_shards <= 1:
            return True
        clean = (username or "").strip().lower().encode("utf-8")
        bucket = int(hashlib.md5(clean).hexdigest()[:8], 16) % self.total_shards
        return bucket == self.shard_index

    @property
    def is_leader(self) -> bool:
        return self.coordination_healthy and self.shard_index == 0

    def claim_account_lease(self, cloud: AFISCloudSync, username: str, lease_seconds: int = 300) -> bool:
        if not cloud.client or not self.coordination_healthy or not username:
            return False
        try:
            res = cloud.client.rpc(
                "afis_claim_worker_account",
                {
                    "p_username": str(username),
                    "p_worker_id": self.worker_id,
                    "p_lease_seconds": max(90, min(int(lease_seconds), 900)),
                },
            ).execute()
            data = res.data
            if isinstance(data, bool):
                return data
            if isinstance(data, list) and data:
                first = data[0]
                if isinstance(first, bool):
                    return first
                if isinstance(first, dict):
                    return bool(next(iter(first.values()), False))
            if isinstance(data, dict):
                return bool(next(iter(data.values()), False))
            return False
        except Exception as exc:
            logging.critical("Account lease claim failed for %s; account skipped: %s", username, exc)
            return False

    def fetch_shard_ctrader_accounts(self, cloud: AFISCloudSync) -> List[dict]:
        if not cloud.client or not self.coordination_healthy:
            return []
        try:
            res = cloud.client.rpc(
                "afis_fetch_worker_accounts",
                {"p_shard_index": int(self.shard_index), "p_total_shards": int(self.total_shards)},
            ).execute()
            return list(res.data or [])
        except Exception as exc:
            logging.critical("Worker account RPC unavailable; trading disabled on this shard: %s", exc)
            return []
    def fetch_paginated_telegram_recipients(
        self, cloud: AFISCloudSync
    ) -> List[dict]:
        if not cloud.client or not self.is_leader:
            return []

        recipients: List[dict] = []
        seen_chats: set = set()
        now_utc = datetime.now(timezone.utc)
        admin_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        offset = 0

        while True:
            res = (
                cloud.client.table("afis_users")
                .select(
                    "username, is_owner, license_active, expires_at, "
                    "telegram_chat_id, bot_running, min_rr, trade_pair"
                )
                .range(offset, offset + PAGE_SIZE - 1)
                .execute()
            )
            rows = res.data or []
            if not rows:
                break

            for row in rows:
                uname = str(row.get("username") or "").strip()
                if not uname:
                    continue
                is_own = bool(row.get("is_owner", False))
                if not is_own:
                    if not row.get("license_active", False):
                        continue
                    if row.get("expires_at"):
                        exp = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
                        if exp <= now_utc:
                            continue

                running = bool(row.get("bot_running", True)) if row.get("bot_running") is not None else True
                if not running:
                    continue

                cid = str(row.get("telegram_chat_id") or (admin_chat if is_own else "")).strip()
                if cid and cid not in seen_chats:
                    seen_chats.add(cid)
                    policy = build_user_risk_policy(row)
                    recipients.append(
                        {
                            "username": "AFISBot",
                            "chat_id": cid,
                            "min_rr": policy.get("min_rr"),
                            "trade_pair": normalize_trade_pair(policy.get("trade_pair")),
                        }
                    )

            if len(rows) < PAGE_SIZE:
                break
            offset += PAGE_SIZE

        if admin_chat and admin_chat not in seen_chats:
            recipients.append(
                {
                    "username": "AFISBot",
                    "chat_id": admin_chat,
                    "min_rr": None,
                    "trade_pair": "All Pairs",
                }
            )
        return recipients


def extract_inline_user_settings(row: dict) -> dict:
    return build_user_risk_policy(row)
