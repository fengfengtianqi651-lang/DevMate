"""gateway/limiter.py —— SlowAPI 限流器（按 tenant_id 分桶 + Redis 多副本共享）"""
from __future__ import annotations

from slowapi import Limiter
from slowapi.util import get_remote_address

from infra.settings import get_settings

_s = get_settings()


def bucket_for(request) -> str:
    """限流维度：把 API key 映射到租户，按 tenant_id 分桶；无 key 时按来源 IP。"""
    api_key = request.headers.get("X-API-Key")
    tenant = _s.api_keys.get(api_key) if api_key else None
    return f"tenant:{tenant}" if tenant else get_remote_address(request)


_tenant_key = bucket_for

limiter = Limiter(
    key_func=_tenant_key,
    storage_uri=_s.redis_url,
    enabled=_s.ratelimit_enabled,      # 开关：false 时限流整体不生效
    default_limits=[],                 # 按路由单独设（@limiter.limit(...)）
)
