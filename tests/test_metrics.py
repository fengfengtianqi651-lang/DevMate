"""obs.metrics：导入与路径归一化。"""

from types import SimpleNamespace

from starlette.requests import Request

from obs.metrics import PrometheusMiddleware, _normalize_path


def _request(path: str, route_path: str | None = None) -> Request:
    """构造带可选 route.path 的 Starlette Request。"""
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("test", 80),
        "client": ("127.0.0.1", 0),
        "root_path": "",
        "http_version": "1.1",
    }
    if route_path is not None:
        scope["route"] = SimpleNamespace(path=route_path)
    return Request(scope)


def test_prometheus_middleware_is_importable() -> None:
    """prometheus_client 已安装，中间件可导入。"""
    assert PrometheusMiddleware is not None


def test_normalize_path_uses_route_template() -> None:
    """有路由模板时用模板路径，避免标签基数爆炸。"""
    request = _request("/jobs/abc", route_path="/jobs/{job_id}")
    assert _normalize_path(request) == "/jobs/{job_id}"


def test_normalize_path_falls_back_to_url() -> None:
    """没有 route 时回退到原始 URL path。"""
    request = _request("/healthz")
    assert _normalize_path(request) == "/healthz"
