"""Forward the live A2A flow's trace context to an LLM router that requires it (Nasiko).

Nasiko's LLM router rejects any model call whose W3C `traceparent` does not belong to a live
flow (an A2A request in progress). In this agent, model calls run inside durable Diagrid
workflow activities, outside the request's context, and a run resumed after a crash has no
request at all. So: remember the traceparent of the latest inbound A2A request, add it to
every outbound request to the router host, and if none has arrived yet (just after a
restart), wait for one: re-sending message/send with the same run id supplies it.

Only active when OPENAI_BASE_URL is set. Header values are never logged. One live flow per
process, which fits this demo (one run at a time).
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from urllib.parse import urlparse

import httpx

_HOST = urlparse(os.environ.get("OPENAI_BASE_URL", "")).hostname
WAIT_SECONDS = int(os.environ.get("ROUTER_FLOW_WAIT_SECONDS", "600"))
_state = {"traceparent": None}
_arrived = threading.Event()


def set_traceparent(value: str | None) -> None:
    if value:
        _state["traceparent"] = value
        _arrived.set()


def _wait_for_flow() -> str | None:
    if not _arrived.is_set():
        print(">>> Router: waiting for a live A2A request (re-send message/send with the same "
              "id) before calling the model", flush=True)
        _arrived.wait(WAIT_SECONDS)
    return _state["traceparent"]


def install() -> bool:
    if not _HOST:
        return False
    send, asend = httpx.Client.send, httpx.AsyncClient.send

    def patched_send(self, request, *args, **kwargs):
        if request.url.host == _HOST:
            tp = _wait_for_flow()
            if tp:
                request.headers["traceparent"] = tp
        return send(self, request, *args, **kwargs)

    async def patched_asend(self, request, *args, **kwargs):
        if request.url.host == _HOST:
            tp = await asyncio.to_thread(_wait_for_flow)
            if tp:
                request.headers["traceparent"] = tp
        return await asend(self, request, *args, **kwargs)

    httpx.Client.send, httpx.AsyncClient.send = patched_send, patched_asend
    print(">>> Router: forwarding the live A2A flow's traceparent on model calls", flush=True)
    return True
