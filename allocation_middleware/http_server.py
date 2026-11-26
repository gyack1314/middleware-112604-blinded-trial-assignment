"""Standard-library JSON HTTP adapter for the allocation service."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .errors import ERROR_CLASSES
from .service import AllocationService

ROUTE_KINDS = {
    "/v1/plans": "plan",
    "/plans": "plan",
    "/plan": "plan",
    "/open": "plan",
    "/v1/arrivals": "arrive",
    "/arrivals": "arrive",
    "/arrive": "arrive",
    "/allocate": "arrive",
    "/allocation": "arrive",
    "/allocations": "arrive",
    "/assign": "arrive",
    "/check-in": "arrive",
    "/checkin": "arrive",
    "/checkins": "arrive",
    "/sign-in": "arrive",
    "/v1/presentations": "show",
    "/presentations": "show",
    "/show": "show",
    "/confirm": "show",
    "/confirm-show": "show",
    "/shown": "show",
    "/v1/returns": "return_slot",
    "/returns": "return_slot",
    "/return_slot": "return_slot",
    "/return-slots": "return_slot",
    "/terminal": "return_slot",
    "/terminal-state": "return_slot",
    "/v1/pauses": "pause_sequence",
    "/pauses": "pause_sequence",
    "/pause": "pause_sequence",
    "/v1/endings": "end_stratum",
    "/end": "end_stratum",
    "/close": "end_stratum",
    "/end-stratum": "end_stratum",
    "/v1/reveals": "reveal",
    "/reveal": "reveal",
    "/unblind": "reveal",
    "/v1/restart": "restart",
    "/restart": "restart",
    "/v1/inspect": "inspect",
    "/inspect": "inspect",
    "/v1/conflicts/resolve": "resolve_conflict",
    "/conflict/resolve": "resolve_conflict",
}

OPERATOR_KINDS = {"plan", "pause_sequence", "end_stratum", "restart", "resolve_conflict"}
ANALYST_KINDS = {"reveal"}


def default_tokens_from_env() -> Dict[str, Dict[str, Any]]:
    tokens: Dict[str, Dict[str, Any]] = {}
    operator = os.environ.get("ALLOCATION_OPERATOR_TOKEN")
    analyst = os.environ.get("ALLOCATION_ANALYST_TOKEN")
    if operator:
        tokens[operator] = {"identity": "operator-local", "roles": {"operator"}}
    if analyst:
        tokens[analyst] = {"identity": "analysis-local", "roles": {"analyst"}}
    site_tokens = os.environ.get("ALLOCATION_SITE_TOKENS_JSON")
    if site_tokens:
        try:
            raw = json.loads(site_tokens)
            for token, site in raw.items():
                tokens[token] = {"identity": f"site:{site}", "roles": {"site"}, "site": site}
        except (json.JSONDecodeError, AttributeError):
            pass
    return tokens


def normalize_api_path(path: str) -> str:
    """Map common /api prefixes to the canonical local routes."""

    if path.startswith("/api/v1/"):
        return "/v1/" + path[len("/api/v1/") :]
    if path.startswith("/api/") and path != "/api":
        candidate = "/" + path[len("/api/") :]
        if candidate in ROUTE_KINDS or candidate.startswith("/sites/") or candidate.startswith("/site/"):
            return candidate
    return path


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    state_path: Optional[str | Path] = None,
    service: Optional[AllocationService] = None,
    tokens: Optional[Dict[str, Dict[str, Any]]] = None,
) -> ThreadingHTTPServer:
    svc = service or AllocationService(state_path or os.environ.get("ALLOCATION_STATE_PATH"))
    auth_tokens = tokens if tokens is not None else default_tokens_from_env()

    class Handler(BaseHTTPRequestHandler):
        server_version = "AllocationMiddleware/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # quieter tests
            if os.environ.get("ALLOCATION_HTTP_DEBUG"):
                super().log_message(fmt, *args)

        @property
        def service(self) -> AllocationService:
            return self.server.service  # type: ignore[attr-defined]

        def _send_json(self, payload: Any, status: int = 200, headers: Optional[Dict[str, str]] = None) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            if not raw.strip():
                return {}, None
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return None, {"code": "invalid_json", "message": f"请求不是有效 JSON：{exc}"}
            if not isinstance(value, dict):
                return None, {"code": "invalid_request", "message": "JSON 根节点必须是对象"}
            return value, None

        def _identity(self) -> Optional[Dict[str, Any]]:
            header = self.headers.get("Authorization", "")
            token = header[7:].strip() if header.startswith("Bearer ") else self.headers.get("X-API-Key")
            if not token:
                return None
            return auth_tokens.get(token)

        def _authorize(self, kind: str, body: Dict[str, Any]) -> bool:
            if not auth_tokens:
                # Local zero-configuration mode.  Do not force authorized=True:
                # a plan-level ``analysts`` list still controls named access.
                return True
            identity = self._identity()
            roles = set((identity or {}).get("roles", set()))
            if identity is None:
                self._send_json(
                    {"ok": False, "error": {"code": "unauthorized", "message": "缺少或无法识别凭据"}},
                    401,
                    {"WWW-Authenticate": "Bearer"},
                )
                return False
            if kind in OPERATOR_KINDS and "operator" not in roles:
                self._send_json({"ok": False, "error": {"code": "forbidden", "message": "需要操作员权限"}}, 403)
                return False
            if kind in ANALYST_KINDS and not (roles & {"analyst", "operator"}):
                self._send_json({"ok": False, "error": {"code": "forbidden", "message": "需要分析方权限"}}, 403)
                return False
            if kind == "reveal":
                body.setdefault("analyst", identity.get("identity"))
                if "operator" in roles:
                    body["authorized"] = True
            if "site" in body and identity.get("site") and "operator" not in roles:
                if body["site"] != identity["site"]:
                    self._send_json({"ok": False, "error": {"code": "site_mismatch", "message": "站点凭据不能操作其他站点"}}, 403)
                    return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = normalize_api_path(parsed.path.rstrip("/") or "/")
            query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}

            if path in {"/healthz", "/health"}:
                self._send_json({"ok": True, "status": "healthy"})
                return
            if path in {"/", "/v1", "/api", "/api/v1", "/entries", "/api/entries"}:
                payload = self.service.discovery(public=False)
                host = self.headers.get("Host", f"127.0.0.1:{self.server.server_address[1]}")
                base_url = f"http://{host}"
                payload["base_url"] = base_url
                payload["absolute_endpoints"] = {
                    key: base_url + value
                    for key, value in payload.get("endpoints", {}).items()
                    if isinstance(value, str) and value.startswith("/") and "{" not in value
                }
                self._send_json(payload)
                return

            parts = [part for part in path.split("/") if part]
            try:
                if len(parts) == 3 and parts[0] == "v1" and parts[1] == "references":
                    site = None
                    identity = self._identity()
                    if identity and identity.get("site") and "operator" not in identity.get("roles", set()):
                        site = identity["site"]
                    self._send_json(self.service.get_reference(parts[2], site=site))
                    return
                site_suffixes = {"references", "assignments", "slots", "numbers", "refs"}
                # /v1/sites/{site}/references, /sites/{site}, /site/{site}/refs ...
                if len(parts) >= 2 and parts[-1] in site_suffixes:
                    site = parts[-2]
                    self._send_json(self.service.site_references(site, trial=query.get("trial")))
                    return
                if len(parts) == 2 and parts[0] in {"sites", "site", "stations"}:
                    self._send_json(self.service.site_references(parts[1], trial=query.get("trial")))
                    return
                if path in {"/v1/site-references", "/site-references"} and query.get("site"):
                    self._send_json(
                        self.service.site_references(query["site"], trial=query.get("trial"))
                    )
                    return
                if len(parts) >= 5 and parts[0] == "v1" and parts[1] == "trials" and parts[3] == "strata":
                    self._send_json(
                        self.service.inspect_stratum(parts[2], parts[4])
                    )
                    return
                if path in {"/v1/reveals", "/reveal"}:
                    if not self._authorize("reveal", query):
                        return
                    result = self.service.reveal(query)
                    status = 200 if result.get("final") else 409
                    self._send_json(result, status)
                    return
                if path in {"/v1/inspect", "/inspect"}:
                    self._send_json(self.service.inspect(query))
                    return
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", "internal_error")
                cls = ERROR_CLASSES.get(code)
                status = getattr(cls, "http_status", 500) if cls else 500
                self._send_json({"ok": False, "error": getattr(exc, "to_dict", lambda: {"message": str(exc)})()}, status)
                return
            self._send_json({"ok": False, "error": {"code": "not_found", "message": path}}, 404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = normalize_api_path(parsed.path.rstrip("/") or "/")
            body, error = self._read_json()
            if error is not None:
                self._send_json({"ok": False, "error": error}, 400)
                return
            assert body is not None

            if path in {"/v1/messages", "/messages", "/message"}:
                envelope = self.service.dispatch(body)
                status = self._status_from_envelope(envelope)
                self._send_json(envelope, status)
                return

            kind = ROUTE_KINDS.get(path)
            if kind is None:
                self._send_json({"ok": False, "error": {"code": "not_found", "message": path}}, 404)
                return
            if not self._authorize(kind, body):
                return
            identity = self._identity()
            envelope = self.service.dispatch(kind, body)
            if envelope.get("ok") and kind in {"arrive", "show", "return_slot"}:
                is_operator = bool(identity and "operator" in identity.get("roles", set()))
                if not is_operator or body.get("public_only"):
                    requesting_site = body.get("site") or (identity or {}).get("site")
                    envelope["result"] = self.service.site_facing_result(
                        envelope["result"], requesting_site=requesting_site
                    )
            status = self._status_from_envelope(envelope)
            if isinstance(envelope.get("result"), dict) and envelope["result"].get("participant_conflict"):
                status = 409
            self._send_json(envelope, status)

        @staticmethod
        def _status_from_envelope(envelope: Dict[str, Any]) -> int:
            if envelope.get("ok"):
                result = envelope.get("result") or {}
                if isinstance(result, dict) and result.get("frozen"):
                    return 409
                return 200
            code = (envelope.get("error") or {}).get("code")
            cls = ERROR_CLASSES.get(code or "")
            return getattr(cls, "http_status", 400) if cls else 400

    server = ThreadingHTTPServer((host, port), Handler)
    server.service = svc  # type: ignore[attr-defined]
    server.tokens = auth_tokens  # type: ignore[attr-defined]
    return server


def run_server(host: str = "127.0.0.1", port: int = 8000, state_path: Optional[str] = None) -> None:
    server = create_server(host, port, state_path=state_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
