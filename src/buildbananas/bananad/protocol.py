"""JSON-RPC 2.0, one message per line: https://www.jsonrpc.org/specification.

Pure: what goes over the socket, and how a line is read; no I/O.
"""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
# Implementation-defined: the request was understood, and refused or failed. The
# message says why, for the user.
REFUSED = -32000

# A line holds one whole message, and a chat's history or comments can be long.
LINE_LIMIT = 16 * 1024 * 1024
SOCKET_NAME = "bananad.sock"

Id = str | int | float | None


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Request:
    method: str
    params: Mapping[str, Any]
    id: Id
    # A notification gets no reply, not even an error.
    notification: bool


def socket_path(env: Mapping[str, str] = os.environ) -> Path:
    runtime = env.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise RpcError(REFUSED, "XDG_RUNTIME_DIR is not set, so bananad has no socket")
    return Path(runtime) / "buildbananas" / SOCKET_NAME


def valid_id(value: object) -> bool:
    return value is None or (
        isinstance(value, str | int | float) and not isinstance(value, bool)
    )


def parse_request(item: object) -> Request:
    """One request of a line; raises with the request's id when it has a valid one."""
    if not isinstance(item, dict):
        raise RpcError(INVALID_REQUEST, "Invalid Request")
    method = item.get("method")
    params = item.get("params", {})
    if (
        item.get("jsonrpc") != "2.0"
        or not isinstance(method, str)
        or not valid_id(item.get("id"))
    ):
        raise RpcError(INVALID_REQUEST, "Invalid Request")
    if not isinstance(params, dict | list):
        raise RpcError(INVALID_REQUEST, "Invalid Request")
    if isinstance(params, list):
        raise RpcError(INVALID_PARAMS, "Params must be named, in an object")
    return Request(method, params, item.get("id"), "id" not in item)


def request(method: str, params: Mapping[str, Any], id: int) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": method, "params": dict(params), "id": id}


def notification(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": method, "params": dict(params)}


def result(id: Id, value: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "result": value, "id": id}


def error(id: Id, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "error": {"code": code, "message": message}, "id": id}


def encode(message: object) -> bytes:
    # JSON escapes newlines inside strings, so the line ends only at the end.
    return (
        json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    )


def decode(line: bytes) -> Any:
    """Raises `ValueError` for anything that is not JSON."""
    return json.loads(line)
