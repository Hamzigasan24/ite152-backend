from __future__ import annotations

from contextvars import ContextVar

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")
client_ip_ctx: ContextVar[str] = ContextVar("client_ip", default="-")


def get_request_id() -> str:
    return request_id_ctx.get()


def get_client_ip() -> str:
    return client_ip_ctx.get()
