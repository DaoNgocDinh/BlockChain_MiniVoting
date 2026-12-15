"""MiniVoting Node HTTP API scaffold aligned with MiniVoting v1.

Provides process health, strict request boundary enforcement (per-route body
size limits, Content-Encoding, Content-Type, strict JSON token validation
rejecting duplicate keys / BOM / NaN / Infinity / -0 / floats, strict GET
path/query/body validation, standardized error envelope, Cache-Control:
no-store), and route skeletons for client and peer APIs.

Consensus and persistent ledger endpoints intentionally return 503
CONSENSUS_NOT_READY until W2/W3 integration.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.runtime import ApiRuntimeError, NodeRuntime
from src.api.schemas import (
    DEFAULT_BLOCK_PAGE_LIMIT,
    MAX_BLOCK_PAGE_LIMIT,
    MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
    MAX_TX_OR_VOTE_BODY_BYTES,
    MAX_UINT,
    AccountView,
    BlockPage,
    BlockRecord,
    ConsensusView,
    ErrorResponse,
    FinalizedBlock,
    HealthResponse,
    Metrics,
    NodeId,
    NodeStatus,
    PeerReceipt,
    Proposal,
    RoundStatus,
    Transaction,
    TxLookup,
    TxSubmission,
    Vote,
)
from src.consensus.errors import ConsensusError
from src.network.config import NodeConfig, load_cluster_config
from src.network.peer_ingress import PeerIngressError, PeerIngressHandler, PeerIngressResponse
from src.network.transport import HttpPeerTransport, MessageKind
from src.storage.errors import (
    StorageBusyError,
    StorageConflictError,
    StorageNotFoundError,
    StorageUnavailableError,
)
from src.storage.repository import NodeStorage

_UNSIGNED_ASCII_DECIMAL_RE = re.compile(r"^[0-9]+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_UINT_STR = str(MAX_UINT)

POST_ROUTE_BODY_LIMITS: dict[str, int] = {
    "/transactions": MAX_TX_OR_VOTE_BODY_BYTES,
    "/peer/prepare": MAX_TX_OR_VOTE_BODY_BYTES,
    "/peer/commit": MAX_TX_OR_VOTE_BODY_BYTES,
    "/peer/propose": MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
    "/peer/finalized": MAX_PROPOSAL_OR_FINALIZED_BODY_BYTES,
}

# Allowed query parameter names per GET API route (empty set = no query allowed).
_GET_STATIC_ALLOWED_QUERY: dict[str, frozenset[str]] = {
    "/health": frozenset(),
    "/status": frozenset(),
    "/metrics": frozenset(),
    "/blocks": frozenset({"from_height", "limit"}),
    "/consensus/proposal": frozenset({"height"}),
    "/consensus/status": frozenset({"height"}),
}

_GET_DYNAMIC_API_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/transactions/[^/]+$"),
    re.compile(r"^/accounts/[^/]+$"),
    re.compile(r"^/blocks/[^/]+$"),
    re.compile(r"^/consensus/[^/]+$"),
)

_DOCS_EXEMPT_PATHS: frozenset[str] = frozenset(
    {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
)


class _MalformedJsonError(ValueError):
    """Raised on malformed UTF-8/JSON, BOM, duplicate keys, or NaN/Infinity."""


class _InvalidNumberTokenError(ValueError):
    """Raised on non-integer JSON tokens such as -0, fractions, or exponents."""


def _error_json_response(
    status_code: int,
    code: str,
    message: str,
    fields: list[dict[str, str]] | None = None,
    retry_after_s: int | None = None,
) -> JSONResponse:
    detail: dict[str, Any] = {"code": code, "message": message}
    if fields is not None:
        detail["fields"] = fields
    headers = {"Cache-Control": "no-store"}
    if retry_after_s is not None:
        headers["Retry-After"] = str(retry_after_s)
    return JSONResponse(
        status_code=status_code,
        content={"detail": detail},
        headers=headers,
    )


def _raise_invalid_request(path: str, reason: str) -> None:
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "code": "INVALID_REQUEST",
            "message": "Request validation failed.",
            "fields": [{"path": path, "reason": reason}],
        },
    )


def _parse_unsigned_decimal_param(
    raw: str,
    *,
    name: str,
    minimum: int,
    maximum: int,
) -> int:
    """Validate raw path/query integer using unsigned ASCII decimal digits only.

    Normalizes leading zeros and compares against str(maximum) before calling
    int() so arbitrarily long digit strings never hit Python's int conversion
    digit limit (HTTP 500).
    """
    if not _UNSIGNED_ASCII_DECIMAL_RE.fullmatch(raw):
        _raise_invalid_request(
            name,
            "Must be an unsigned ASCII decimal integer without sign, decimal point, or whitespace.",
        )
    normalized = raw.lstrip("0") or "0"
    max_str = str(maximum)
    if len(normalized) > len(max_str) or (len(normalized) == len(max_str) and normalized > max_str):
        _raise_invalid_request(name, f"Must be between {minimum} and {maximum}.")
    value = int(normalized)
    if value < minimum or value > maximum:
        _raise_invalid_request(name, f"Must be between {minimum} and {maximum}.")
    return value


def _validate_hash32_param(raw: str, *, name: str) -> str:
    if not _HEX64_RE.fullmatch(raw):
        _raise_invalid_request(name, "Must be exactly 64 lowercase hexadecimal characters.")
    return raw


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _MalformedJsonError(f"Duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_non_finite_constant(token: str) -> Any:
    raise _MalformedJsonError(f"Non-standard JSON constant not allowed: {token}")


def _reject_float_token(token: str) -> Any:
    raise _InvalidNumberTokenError(f"Non-integer JSON number token not allowed: {token}")


def _parse_strict_wire_int(token: str) -> int:
    """Validate JSON integer token bounds before calling int().

    Rejects -0, negative integers, and digit strings exceeding MAX_UINT
    (16 digits) before Python's int() conversion can trigger a 4300-digit
    ValueError.
    """
    if token == "-0":
        raise _InvalidNumberTokenError("Negative zero (-0) token is not allowed.")
    if token.startswith("-"):
        raise _InvalidNumberTokenError(f"Integer token out of UInt range [0, {MAX_UINT}].")
    if len(token) > len(_MAX_UINT_STR) or (
        len(token) == len(_MAX_UINT_STR) and token > _MAX_UINT_STR
    ):
        raise _InvalidNumberTokenError(f"Integer token exceeds MAX_UINT ({MAX_UINT}).")
    return int(token)


def _allowed_query_keys_for_get(path: str) -> frozenset[str] | None:
    if path in _GET_STATIC_ALLOWED_QUERY:
        return _GET_STATIC_ALLOWED_QUERY[path]
    if any(pattern.fullmatch(path) for pattern in _GET_DYNAMIC_API_PATTERNS):
        return frozenset()
    return None


class MiniVotingWireGuardMiddleware:
    """ASGI middleware enforcing MiniVoting v1 HTTP wire conventions.

    - Adds `Cache-Control: no-store` to dynamic API responses.
    - Rejects non-empty bodies and unexpected/duplicate query parameters on API GET routes (422).
    - Rejects unsupported `Content-Encoding` (415) and non-JSON `Content-Type` (415) on POST.
    - Enforces per-route actual byte limits while streaming body chunks, even when
      `Content-Length` is omitted or chunked transfer encoding is used (413).
    - Rejects UTF-8 BOM, invalid UTF-8, duplicate JSON keys, NaN/Infinity (400 MALFORMED_JSON),
      and `-0` / fractional / exponent numeric tokens before parsing loses token info
      (422 INVALID_REQUEST).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        on_tx_rejected: Callable[[], None] | None = None,
    ) -> None:
        self.app = app
        self._on_tx_rejected = on_tx_rejected

    def _record_tx_early_rejection(self, path: str) -> None:
        if path == "/transactions" and self._on_tx_rejected is not None:
            self._on_tx_rejected()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method: str = scope["method"].upper()
        path: str = scope["path"]
        headers = {k.lower(): v for k, v in scope.get("headers", ())}

        async def send_with_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                has_cc = any(k.lower() == b"cache-control" for k, _ in raw_headers)
                if not has_cc:
                    raw_headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": raw_headers}
            await send(message)

        if method == "GET" and path not in _DOCS_EXEMPT_PATHS:
            allowed_keys = _allowed_query_keys_for_get(path)
            if allowed_keys is not None:
                raw_qs = scope.get("query_string", b"").decode("latin-1")
                if raw_qs:
                    pairs = parse_qsl(raw_qs, keep_blank_values=True)
                    seen_keys: set[str] = set()
                    invalid_fields: list[dict[str, str]] = []
                    for key, _val in pairs:
                        if key not in allowed_keys:
                            invalid_fields.append(
                                {"path": key, "reason": "Unexpected query parameter."}
                            )
                        elif key in seen_keys:
                            invalid_fields.append(
                                {"path": key, "reason": "Duplicate query parameter."}
                            )
                        seen_keys.add(key)
                    if invalid_fields:
                        resp = _error_json_response(
                            status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "INVALID_REQUEST",
                            "Invalid query parameters.",
                            fields=invalid_fields,
                        )
                        await resp(scope, receive, send)
                        return

                # Reject non-empty GET request body (streaming check even without Content-Length).
                has_body = False
                while True:
                    msg = await receive()
                    if msg["type"] != "http.request":
                        break
                    if msg.get("body", b""):
                        has_body = True
                        break
                    if not msg.get("more_body", False):
                        break
                if has_body:
                    resp = _error_json_response(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        "INVALID_REQUEST",
                        "GET requests must not include a request body.",
                        fields=[{"path": "body", "reason": "Body is not allowed on GET requests."}],
                    )
                    await resp(scope, receive, send)
                    return

                async def empty_receive() -> Message:
                    return {"type": "http.request", "body": b"", "more_body": False}

                await self.app(scope, empty_receive, send_with_no_store)
                return

        if method == "POST" and path in POST_ROUTE_BODY_LIMITS:
            raw_qs = scope.get("query_string", b"").decode("latin-1")
            if raw_qs:
                pairs = parse_qsl(raw_qs, keep_blank_values=True)
                invalid_fields = [
                    {"path": key, "reason": "Unexpected query parameter."} for key, _ in pairs
                ]
                self._record_tx_early_rejection(path)
                resp = _error_json_response(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "INVALID_REQUEST",
                    "Query parameters are not allowed on this endpoint.",
                    fields=invalid_fields,
                )
                await resp(scope, receive, send)
                return

            encoding_raw = headers.get(b"content-encoding")
            if encoding_raw is not None:
                encoding = encoding_raw.decode("latin-1").strip().lower()
                if encoding and encoding != "identity":
                    self._record_tx_early_rejection(path)
                    resp = _error_json_response(
                        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                        "UNSUPPORTED_CONTENT_ENCODING",
                        "Only identity Content-Encoding is supported.",
                    )
                    await resp(scope, receive, send)
                    return

            content_type_raw = headers.get(b"content-type", b"").decode("latin-1")
            media_parts = [part.strip() for part in content_type_raw.split(";") if part.strip()]
            media_type = media_parts[0].lower() if media_parts else ""
            if media_type != "application/json":
                self._record_tx_early_rejection(path)
                resp = _error_json_response(
                    status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    "UNSUPPORTED_MEDIA_TYPE",
                    "Content-Type must be application/json.",
                )
                await resp(scope, receive, send)
                return

            for param in media_parts[1:]:
                if "=" in param:
                    pname, pval = [x.strip().lower() for x in param.split("=", 1)]
                    if pname == "charset" and pval.strip('"') != "utf-8":
                        self._record_tx_early_rejection(path)
                        resp = _error_json_response(
                            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                            "UNSUPPORTED_MEDIA_TYPE",
                            "Only UTF-8 charset is supported.",
                        )
                        await resp(scope, receive, send)
                        return

            limit = POST_ROUTE_BODY_LIMITS[path]
            chunks: list[bytes] = []
            total_bytes = 0
            while True:
                msg = await receive()
                if msg["type"] != "http.request":
                    break
                chunk = msg.get("body", b"")
                total_bytes += len(chunk)
                if total_bytes > limit:
                    self._record_tx_early_rejection(path)
                    resp = _error_json_response(
                        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        "PAYLOAD_TOO_LARGE",
                        f"Request body exceeds route limit of {limit} bytes.",
                    )
                    await resp(scope, receive, send)
                    return
                if chunk:
                    chunks.append(chunk)
                if not msg.get("more_body", False):
                    break

            body_bytes = b"".join(chunks)
            if body_bytes.startswith(b"\xef\xbb\xbf"):
                self._record_tx_early_rejection(path)
                resp = _error_json_response(
                    status.HTTP_400_BAD_REQUEST,
                    "MALFORMED_JSON",
                    "UTF-8 BOM is not allowed in JSON payloads.",
                )
                await resp(scope, receive, send)
                return

            try:
                text = body_bytes.decode("utf-8", errors="strict")
                json.loads(
                    text,
                    object_pairs_hook=_reject_duplicate_keys,
                    parse_float=_reject_float_token,
                    parse_int=_parse_strict_wire_int,
                    parse_constant=_reject_non_finite_constant,
                )
            except _InvalidNumberTokenError as exc:
                self._record_tx_early_rejection(path)
                resp = _error_json_response(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "INVALID_REQUEST",
                    str(exc),
                    fields=[{"path": "/", "reason": str(exc)}],
                )
                await resp(scope, receive, send)
                return
            except (UnicodeDecodeError, _MalformedJsonError, json.JSONDecodeError):
                self._record_tx_early_rejection(path)
                resp = _error_json_response(
                    status.HTTP_400_BAD_REQUEST,
                    "MALFORMED_JSON",
                    "Request body must be valid UTF-8 JSON without duplicate keys or NaN/Infinity.",
                )
                await resp(scope, receive, send)
                return

            scope.setdefault("state", {})["raw_body_len"] = len(body_bytes)
            body_sent = False

            async def replay_receive() -> Message:
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                return {"type": "http.request", "body": b"", "more_body": False}

            await self.app(scope, replay_receive, send_with_no_store)
            return

        await self.app(scope, receive, send_with_no_store)


# -----------------------------------------------------------------------------
# Strict GET Path & Query Dependencies
# -----------------------------------------------------------------------------


def _dep_tx_id(tx_id: str) -> str:
    return _validate_hash32_param(tx_id, name="tx_id")


def _dep_address(address: str) -> str:
    return _validate_hash32_param(address, name="address")


def _dep_block_height_path(height: str) -> int:
    return _parse_unsigned_decimal_param(height, name="height", minimum=0, maximum=MAX_UINT)


def _dep_consensus_height_path(height: str) -> int:
    return _parse_unsigned_decimal_param(height, name="height", minimum=1, maximum=MAX_UINT)


def _dep_consensus_height_query(request: Request) -> int:
    raw = request.query_params.get("height")
    if raw is None:
        _raise_invalid_request("height", "Missing required query parameter.")
    return _parse_unsigned_decimal_param(raw, name="height", minimum=1, maximum=MAX_UINT)


def _dep_blocks_pagination(request: Request) -> tuple[int, int]:
    raw_from = request.query_params.get("from_height")
    raw_limit = request.query_params.get("limit")
    from_height = (
        0
        if raw_from is None
        else _parse_unsigned_decimal_param(
            raw_from, name="from_height", minimum=0, maximum=MAX_UINT
        )
    )
    limit = (
        DEFAULT_BLOCK_PAGE_LIMIT
        if raw_limit is None
        else _parse_unsigned_decimal_param(
            raw_limit, name="limit", minimum=1, maximum=MAX_BLOCK_PAGE_LIMIT
        )
    )
    return from_height, limit


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def create_app(
    node_id: str | None = None,
    config_path: Path | str | None = None,
    *,
    storage: NodeStorage | None = None,
    peer_ingress: PeerIngressHandler | None = None,
    transport: HttpPeerTransport | None = None,
    runtime: NodeRuntime | None = None,
    live_mode: bool | None = None,
    genesis_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> FastAPI:
    """Create and configure a MiniVoting FastAPI instance for a specific validator node."""
    effective_config_path = config_path or os.environ.get("MINIVOTING_CONFIG_PATH") or None
    cluster_config = load_cluster_config(effective_config_path)

    identity = node_id or os.environ.get("NODE_ID", "node1")
    if identity not in cluster_config.nodes:
        valid_nodes = ", ".join(sorted(cluster_config.nodes.keys()))
        raise ValueError(f"NODE_ID must be {valid_nodes}")

    active_runtime = runtime
    if active_runtime is None:
        should_enable_live = _env_truthy("MINIVOTING_LIVE_MODE") if live_mode is None else live_mode
        if should_enable_live:
            effective_genesis = genesis_path or os.environ.get("MINIVOTING_GENESIS_PATH") or None
            effective_key = key_path or os.environ.get("MINIVOTING_KEY_PATH") or None
            active_runtime = NodeRuntime.from_files(
                node_id=identity,  # type: ignore[arg-type]
                config_path=effective_config_path,
                genesis_path=effective_genesis,
                key_path=effective_key,
            )

    if active_runtime is not None:
        cluster_config = active_runtime.cluster_config
        identity = active_runtime.node_id
        storage = active_runtime.storage
        peer_ingress = active_runtime.peer_ingress
        transport = active_runtime.transport

    node_config: NodeConfig = cluster_config.get_node(identity)

    lifespan_ctx = None
    if active_runtime is not None:

        @asynccontextmanager
        async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
            active_runtime.start(asyncio.get_running_loop())
            try:
                yield
            finally:
                await active_runtime.aclose()

        lifespan_ctx = _lifespan

    app = FastAPI(
        title=f"MiniVoting Node - {identity}",
        version="0.1.0",
        description=(
            "Four-validator PBFT-inspired blockchain node API aligned with MiniVoting v1. "
            "Unwired consensus/ledger endpoints return 503 CONSENSUS_NOT_READY."
        ),
        lifespan=lifespan_ctx,
    )
    on_tx_rejected_cb: Callable[[], None] | None = None
    if active_runtime is not None:
        runtime_ref = active_runtime

        def _on_tx_rejected() -> None:
            runtime_ref.tx_counters.record_submitted()
            runtime_ref.tx_counters.record_rejected()

        on_tx_rejected_cb = _on_tx_rejected

    app.add_middleware(MiniVotingWireGuardMiddleware, on_tx_rejected=on_tx_rejected_cb)

    app.state.cluster_config = cluster_config
    app.state.node_config = node_config
    app.state.node_id = identity
    app.state.runtime = active_runtime
    app.state.storage = storage
    app.state.peer_ingress = peer_ingress
    app.state.transport = transport

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if (
            active_runtime is not None
            and request.method.upper() == "POST"
            and request.url.path == "/transactions"
        ):
            active_runtime.tx_counters.record_submitted()
            active_runtime.tx_counters.record_rejected()
        fields: list[dict[str, str]] = []
        for err in exc.errors():
            loc = err.get("loc", ())
            if loc and loc[0] == "body":
                pointer = "/" + "/".join(str(part) for part in loc[1:])
            else:
                pointer = ".".join(str(part) for part in loc) or "request"
            fields.append({"path": pointer, "reason": str(err.get("msg", "Invalid value"))})
        return _error_json_response(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "INVALID_REQUEST",
            "Request validation failed.",
            fields=fields,
        )

    @app.exception_handler(ApiRuntimeError)
    async def api_runtime_error_handler(_request: Request, exc: ApiRuntimeError) -> JSONResponse:
        return _error_json_response(
            exc.status_code,
            exc.code,
            exc.message,
            retry_after_s=exc.retry_after_s,
        )

    @app.exception_handler(ConsensusError)
    async def consensus_error_handler(_request: Request, exc: ConsensusError) -> JSONResponse:
        retry_after = 2 if (exc.status_code == 429 or exc.code == "STORAGE_BUSY") else None
        return _error_json_response(
            exc.status_code,
            exc.code,
            exc.message,
            retry_after_s=retry_after,
        )

    @app.exception_handler(StorageBusyError)
    async def storage_busy_handler(_request: Request, exc: StorageBusyError) -> JSONResponse:
        return _error_json_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            exc.code,
            exc.message,
            retry_after_s=2,
        )

    @app.exception_handler(StorageUnavailableError)
    async def storage_unavailable_handler(
        _request: Request, exc: StorageUnavailableError
    ) -> JSONResponse:
        return _error_json_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            exc.code,
            exc.message,
        )

    @app.exception_handler(StorageNotFoundError)
    async def storage_not_found_handler(
        _request: Request, exc: StorageNotFoundError
    ) -> JSONResponse:
        http_status = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if exc.code == "CONSENSUS_NOT_READY"
            else status.HTTP_404_NOT_FOUND
        )
        return _error_json_response(http_status, exc.code, exc.message)

    @app.exception_handler(StorageConflictError)
    async def storage_conflict_handler(
        _request: Request, exc: StorageConflictError
    ) -> JSONResponse:
        return _error_json_response(status.HTTP_409_CONFLICT, exc.code, exc.message)

    @app.exception_handler(PeerIngressError)
    async def peer_ingress_error_handler(_request: Request, exc: PeerIngressError) -> JSONResponse:
        return _error_json_response(
            exc.status_code,
            exc.code,
            exc.message,
            retry_after_s=exc.retry_after_s,
        )

    def _peer_json_response(result: PeerIngressResponse) -> JSONResponse:
        return JSONResponse(
            status_code=result.status_code,
            content=result.receipt.model_dump(),
            headers={"Cache-Control": "no-store"},
        )

    def _record_inbound_peer(kind: MessageKind, msg: Any, request: Request) -> None:
        if transport is not None:
            raw_len = getattr(request.state, "raw_body_len", None)
            if not isinstance(raw_len, int):
                raw_len = len(
                    json.dumps(
                        msg.model_dump(),
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                    ).encode("utf-8")
                )
            transport.record_received(kind, raw_len)

    not_ready_exception = HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "CONSENSUS_NOT_READY",
            "message": "Consensus and persistent ledger are not implemented yet.",
        },
    )

    # -------------------------------------------------------------------------
    # Core Observability Endpoints
    # -------------------------------------------------------------------------

    @app.get(
        "/health",
        response_model=HealthResponse,
        summary="Process Health Check",
        tags=["Observability"],
    )
    def health() -> HealthResponse:
        """Returns 200 OK when process is running.

        A responding process does NOT indicate consensus quorum or ledger synchronization.
        """
        if active_runtime is not None:
            return active_runtime.get_health()
        return HealthResponse(
            status="ok",
            node_id=identity,  # type: ignore[arg-type]
            consensus_ready=False,
        )

    @app.get(
        "/status",
        response_model=NodeStatus,
        responses={503: {"model": ErrorResponse}},
        summary="Consensus & Ledger Status",
        tags=["Observability"],
    )
    def get_status() -> NodeStatus:
        """Returns current consensus state, tip hash, and sync state."""
        if active_runtime is None:
            raise not_ready_exception
        return active_runtime.get_status()

    @app.get(
        "/metrics",
        response_model=Metrics,
        responses={503: {"model": ErrorResponse}},
        summary="Node Metrics",
        tags=["Observability"],
    )
    def get_metrics() -> Metrics:
        """Returns per-process transaction and peer transport counters."""
        if active_runtime is None:
            raise not_ready_exception
        return active_runtime.get_metrics()

    # -------------------------------------------------------------------------
    # Client & Ledger Endpoints
    # -------------------------------------------------------------------------

    @app.post(
        "/transactions",
        response_model=TxSubmission,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            200: {"model": TxSubmission},
            400: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            415: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            429: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Submit Signed Transaction",
        tags=["Ledger"],
    )
    def submit_transaction(payload: Transaction) -> JSONResponse:
        """Submit signed transaction to local mempool.

        202 Accepted means queued locally, NOT yet committed.
        200 OK is returned when an identical valid tx_id is already committed.
        """
        if active_runtime is None:
            raise not_ready_exception
        http_status, submission = active_runtime.submit_transaction(payload)
        return JSONResponse(
            status_code=http_status,
            content=submission.model_dump(),
            headers={"Cache-Control": "no-store"},
        )

    @app.get(
        "/transactions/{tx_id}",
        response_model=TxLookup,
        responses={422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        summary="Query Transaction Status",
        tags=["Ledger"],
    )
    def get_transaction(tx_id: str = Depends(_dep_tx_id)) -> TxLookup:
        """Query local status (pending/proposed/committed/rejected/local-unknown)."""
        if active_runtime is not None:
            active_runtime.ensure_ledger_readable()
            return active_runtime.lookup_transaction(tx_id)
        if storage is None:
            raise not_ready_exception
        committed = storage.get_committed_transaction(tx_id)
        if committed is not None:
            return TxLookup(
                tx_id=tx_id,
                status="committed",
                observed_node_id=identity,  # type: ignore[arg-type]
                height=committed.height,
                block_hash=committed.block_hash,
                reason=None,
            )
        return TxLookup(
            tx_id=tx_id,
            status="local-unknown",
            observed_node_id=identity,  # type: ignore[arg-type]
            height=None,
            block_hash=None,
            reason=None,
        )

    @app.get(
        "/accounts/{address}",
        response_model=AccountView,
        responses={422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        summary="Query Committed Account State",
        tags=["Ledger"],
    )
    def get_account(address: str = Depends(_dep_address)) -> AccountView:
        """Query committed account balance and nonce snapshot."""
        if active_runtime is not None:
            active_runtime.ensure_ledger_readable()
        if storage is None:
            raise not_ready_exception
        return storage.get_account_view(address)

    @app.get(
        "/blocks",
        response_model=BlockPage,
        responses={422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
        summary="List Committed Blocks",
        tags=["Ledger"],
    )
    def list_blocks(pagination: tuple[int, int] = Depends(_dep_blocks_pagination)) -> BlockPage:
        """Paginated list of committed blocks in ascending height order."""
        if active_runtime is not None:
            active_runtime.ensure_ledger_readable()
        if storage is None:
            raise not_ready_exception
        from_height, limit = pagination
        return storage.list_block_summaries(from_height=from_height, limit=limit)

    @app.get(
        "/blocks/{height}",
        response_model=BlockRecord,
        responses={
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Get Block Record by Height",
        tags=["Ledger"],
    )
    def get_block(height: int = Depends(_dep_block_height_path)) -> BlockRecord:
        """Return GenesisRecord at height 0 or FinalizedBlock at positive height."""
        if active_runtime is not None:
            active_runtime.ensure_ledger_readable()
        if storage is None:
            raise not_ready_exception
        record = storage.get_block_record(height)
        if record is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "BLOCK_NOT_FOUND",
                    "message": f"Block at height {height} not found in local ledger.",
                },
            )
        return record

    # -------------------------------------------------------------------------
    # Consensus Pull & Inspection Endpoints
    # Static routes MUST be registered BEFORE dynamic /consensus/{height}.
    # -------------------------------------------------------------------------

    @app.get(
        "/consensus/proposal",
        response_model=Proposal,
        responses={
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Fetch Stored Proposal for Height",
        tags=["Consensus"],
    )
    def get_consensus_proposal(height: int = Depends(_dep_consensus_height_query)) -> Proposal:
        """Pull verified proposal stored for a round or committed block."""
        if active_runtime is not None:
            active_runtime.ensure_ledger_readable()
        if storage is None:
            raise not_ready_exception
        proposal = storage.get_proposal(height)
        if proposal is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "PROPOSAL_NOT_FOUND",
                    "message": f"Proposal at height {height} not found.",
                },
            )
        return proposal

    @app.get(
        "/consensus/status",
        response_model=RoundStatus,
        responses={
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Probe Peer Round Status",
        tags=["Consensus"],
    )
    def get_consensus_status(height: int = Depends(_dep_consensus_height_query)) -> RoundStatus:
        """Pull round status for slow probing when STALLED."""
        if active_runtime is None:
            raise not_ready_exception
        round_status = active_runtime.get_round_status(height)
        if round_status is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "ROUND_NOT_FOUND",
                    "message": f"Consensus round at height {height} not found.",
                },
            )
        return round_status

    @app.get(
        "/consensus/{height}",
        response_model=ConsensusView,
        responses={
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Inspect Consensus View for Height",
        tags=["Consensus"],
    )
    def get_consensus_view(height: int = Depends(_dep_consensus_height_path)) -> ConsensusView:
        """Return round status, proposal, voter IDs, certificate, and vote events."""
        if active_runtime is None:
            raise not_ready_exception
        view = active_runtime.get_consensus_view(height)
        if view is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": "ROUND_NOT_FOUND",
                    "message": f"Consensus view at height {height} not found.",
                },
            )
        return view

    # -------------------------------------------------------------------------
    # Peer Wire Consensus Endpoints
    # -------------------------------------------------------------------------

    @app.post(
        "/peer/propose",
        response_model=PeerReceipt,
        status_code=status.HTTP_200_OK,
        responses={
            400: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            415: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Receive Block Proposal from Leader",
        tags=["Peer Wire"],
    )
    def receive_propose(msg: Proposal, request: Request) -> JSONResponse:
        """Receive leader block proposal."""
        if peer_ingress is None:
            raise not_ready_exception
        _record_inbound_peer("propose", msg, request)
        return _peer_json_response(peer_ingress.handle_propose(msg))

    @app.post(
        "/peer/prepare",
        response_model=PeerReceipt,
        status_code=status.HTTP_200_OK,
        responses={
            202: {"model": PeerReceipt},
            400: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            415: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            429: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Receive PREPARE Vote",
        tags=["Peer Wire"],
    )
    def receive_prepare(msg: Vote, request: Request) -> JSONResponse:
        """Receive PREPARE vote from peer validator."""
        if peer_ingress is None:
            raise not_ready_exception
        _record_inbound_peer("prepare", msg, request)
        return _peer_json_response(peer_ingress.handle_vote(msg, expected_phase="PREPARE"))

    @app.post(
        "/peer/commit",
        response_model=PeerReceipt,
        status_code=status.HTTP_200_OK,
        responses={
            202: {"model": PeerReceipt},
            400: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            415: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            429: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Receive COMMIT Vote",
        tags=["Peer Wire"],
    )
    def receive_commit(msg: Vote, request: Request) -> JSONResponse:
        """Receive COMMIT vote from peer validator."""
        if peer_ingress is None:
            raise not_ready_exception
        _record_inbound_peer("commit", msg, request)
        return _peer_json_response(peer_ingress.handle_vote(msg, expected_phase="COMMIT"))

    @app.post(
        "/peer/finalized",
        response_model=PeerReceipt,
        status_code=status.HTTP_200_OK,
        responses={
            202: {"model": PeerReceipt},
            400: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            415: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
        summary="Receive Finalized Block & Commit Certificate",
        tags=["Peer Wire"],
    )
    def receive_finalized(msg: FinalizedBlock, request: Request) -> JSONResponse:
        """Receive finalized block with CommitCertificate for fast-path or sync."""
        if peer_ingress is None:
            raise not_ready_exception
        _record_inbound_peer("finalized", msg, request)
        return _peer_json_response(peer_ingress.handle_finalized(msg))

    return app


def create_live_app(
    node_id: NodeId | None = None,
    config_path: Path | str | None = None,
    *,
    genesis_path: Path | str | None = None,
    key_path: Path | str | None = None,
) -> FastAPI:
    """Create a fully wired live validator FastAPI application backed by disk genesis/keys."""
    return create_app(
        node_id=node_id,
        config_path=config_path,
        live_mode=True,
        genesis_path=genesis_path,
        key_path=key_path,
    )


app = create_app()
