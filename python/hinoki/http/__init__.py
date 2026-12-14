"""HTTP action decorators: ``@http.get("/tasks")`` and the other verbs.

    from hinoki import http

    @http.get("/tasks/{task_id}", access=member_only, errors=(NotFound,))
    async def one(task_id: UUID) -> TaskOut: ...

The implementation lives in ``hinoki.routing`` with the route model; this
package is the public surface for the verbs and HTTP request/response types.
``query`` is the HTTP QUERY method: a safe request that carries a body.
``websocket`` declares an action served over an upgraded connection (see
``hinoki.websocket``). ``Static`` serves a directory of files.
"""

from hinoki.http.answer import Answer, ResponseSpec
from hinoki.http.cors import Cors
from hinoki.http.middleware import Middleware, MiddlewareRequest, Next
from hinoki.http.request import Request
from hinoki.http.response import HTML, Redirect, Response, set_cookie
from hinoki.http.static import Static
from hinoki.http.stream import Event, EventStream, File, Stream
from hinoki.parsers import UploadedFile
from hinoki.routing import delete, get, patch, post, put, query
from hinoki.sources import XML, Deferred, Form, Query
from hinoki.websocket import CloseCode, WebSocket, WebSocketClosed, websocket

__all__ = [
    "HTML",
    "XML",
    "Answer",
    "CloseCode",
    "Cors",
    "Deferred",
    "Event",
    "EventStream",
    "File",
    "Form",
    "Middleware",
    "MiddlewareRequest",
    "Next",
    "Query",
    "Redirect",
    "Request",
    "Response",
    "ResponseSpec",
    "Static",
    "Stream",
    "UploadedFile",
    "WebSocket",
    "WebSocketClosed",
    "delete",
    "get",
    "patch",
    "post",
    "put",
    "query",
    "set_cookie",
    "websocket",
]
