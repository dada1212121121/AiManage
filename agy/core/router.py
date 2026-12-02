"""Pure standard-library Micro-Router for AiManage.

Zero-dependency, sub-millisecond declarative routing engine with dynamic
path parameter extraction, middleware hooks, and unified error boundaries.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("agy.router")
_INTERNAL_ERROR_MSG = "服务器内部处理失败，请查看运行日志"


class Request:
    """Unified HTTP Request Context."""
    __slots__ = ("method", "path", "query", "body", "headers", "params")

    def __init__(
        self,
        method: str,
        path: str,
        query: Dict[str, str],
        body: Dict[str, Any],
        headers: Dict[str, str],
        params: Optional[Dict[str, str]] = None,
    ):
        self.method = method.upper()
        self.path = path
        self.query = query
        self.body = body or {}
        self.headers = headers or {}
        self.params = params or {}

    def get(self, key: str, default: Any = None) -> Any:
        """Helper to get from body, then params, then query."""
        if key in self.body:
            return self.body[key]
        if key in self.params:
            return self.params[key]
        if key in self.query:
            return self.query[key]
        return default


class Response:
    """Unified HTTP Response Object."""
    __slots__ = ("status", "data", "content_type", "headers")

    def __init__(
        self,
        data: Any,
        status: int = 200,
        content_type: str = "application/json; charset=utf-8",
        headers: Optional[Dict[str, str]] = None,
    ):
        self.status = status
        self.data = data
        self.content_type = content_type
        self.headers = headers or {}

    @classmethod
    def json(cls, data: Any, status: int = 200, headers: Optional[Dict[str, str]] = None) -> Response:
        return cls(data=data, status=status, content_type="application/json; charset=utf-8", headers=headers)

    @classmethod
    def error(cls, message: str, status: int = 400, detail: Optional[str] = None) -> Response:
        payload = {"ok": False, "error": message, "message": message}
        if detail:
            payload["detail"] = detail
        return cls(data=payload, status=status)


class Router:
    """High-performance Declarative HTTP Router."""

    def __init__(self):
        # Static exact-match routes: {METHOD: {PATH: Handler}}
        self._static: Dict[str, Dict[str, Callable]] = {
            "GET": {},
            "POST": {},
            "PUT": {},
            "DELETE": {},
            "HEAD": {},
        }
        # Dynamic regex routes: {METHOD: [(Regex, [param_names], Handler)]}
        self._dynamic: Dict[str, List[Tuple[re.Pattern, List[str], Callable]]] = {
            "GET": [],
            "POST": [],
            "PUT": [],
            "DELETE": [],
            "HEAD": [],
        }

    def add_route(self, method: str, pattern: str, handler: Callable):
        method = method.upper()
        if method not in self._static:
            self._static[method] = {}
            self._dynamic[method] = []

        # If pattern has no parameters like {name}, register as O(1) static route
        if "{" not in pattern:
            self._static[method][pattern] = handler
            return

        # Parse parameter names e.g. /api/platform/{platform}/{action}
        param_names: List[str] = []

        def repl(match):
            param_names.append(match.group(1))
            return r"([^/]+)"

        regex_str = "^" + re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", repl, pattern) + "$"
        compiled = re.compile(regex_str)
        self._dynamic[method].append((compiled, param_names, handler))

    def get(self, pattern: str):
        def decorator(fn: Callable):
            self.add_route("GET", pattern, fn)
            return fn
        return decorator

    def post(self, pattern: str):
        def decorator(fn: Callable):
            self.add_route("POST", pattern, fn)
            return fn
        return decorator

    def put(self, pattern: str):
        def decorator(fn: Callable):
            self.add_route("PUT", pattern, fn)
            return fn
        return decorator

    def delete(self, pattern: str):
        def decorator(fn: Callable):
            self.add_route("DELETE", pattern, fn)
            return fn
        return decorator

    def dispatch(self, req: Request) -> Response:
        method = req.method
        path = req.path

        # 1. Fast static match O(1)
        static_map = self._static.get(method)
        if static_map and path in static_map:
            handler = static_map[path]
            try:
                res = handler(req)
                return self._ensure_response(res)
            except Exception:
                logger.exception("Unhandled error in route %s %s", method, path)
                return Response.error(_INTERNAL_ERROR_MSG, status=500)

        # 2. Dynamic pattern match
        dynamic_list = self._dynamic.get(method)
        if dynamic_list:
            for pattern, param_names, handler in dynamic_list:
                m = pattern.match(path)
                if m:
                    extracted = dict(zip(param_names, m.groups()))
                    req.params = extracted
                    try:
                        res = handler(req)
                        return self._ensure_response(res)
                    except Exception:
                        logger.exception("Unhandled error in route %s %s", method, path)
                        return Response.error(_INTERNAL_ERROR_MSG, status=500)

        return Response.error(f"Endpoint not found: {method} {path}", status=404)

    @staticmethod
    def _ensure_response(res: Any) -> Response:
        if isinstance(res, Response):
            return res
        if isinstance(res, tuple):
            if len(res) == 2:
                return Response.json(res[0], status=res[1])
            if len(res) == 3:
                return Response(data=res[0], status=res[1], headers=res[2])
        # Default dict/list/primitive as JSON 200
        return Response.json(res)
