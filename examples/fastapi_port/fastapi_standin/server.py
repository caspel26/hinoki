"""A stand-in for the old Pantry API, built on the standard library only.

FastAPI is not installed in this repository, so ``hinoki parity`` needs something
to ask. This server replays what ``old_app/main.py`` answers, in the bytes FastAPI
and pydantic write them (compact JSON, an ``input`` key in each ``422`` entry).
It is a walk-through aid and proves nothing about FastAPI itself: in a real port
``--ref`` points at the running old application instead.

    uv run python -m fastapi_standin.server --port 8000
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

TOKEN = "demo-token"  # synthetic
PARSE_INT = "Input should be a valid integer, unable to parse string as an integer"

type Answer = tuple[int, Any]


def entry(
    kind: str, loc: list[str], msg: str, value: Any, **ctx: int
) -> dict[str, Any]:
    found: dict[str, Any] = {"type": kind, "loc": loc, "msg": msg, "input": value}
    return found | ({"ctx": ctx} if ctx else {})


def invalid(*entries: dict[str, Any]) -> Answer:
    return 422, {"detail": list(entries)}


def check_int(
    value: Any, loc: list[str], low: int, high: int | None = None
) -> list[dict[str, Any]]:
    if isinstance(value, str) and value.lstrip("-").isdigit():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool):
        return [entry("int_parsing", loc, PARSE_INT, value)]
    if value < low:
        message = f"Input should be greater than or equal to {low}"
        return [entry("greater_than_equal", loc, message, value, ge=low)]
    if high is not None and value > high:
        message = f"Input should be less than or equal to {high}"
        return [entry("less_than_equal", loc, message, value, le=high)]
    return []


def check_item(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return [
            entry(
                "model_attributes_type",
                ["body"],
                "Input should be a valid dictionary or object to extract fields from",
                body,
            )
        ]
    problems: list[dict[str, Any]] = []
    name = body.get("name")
    if "name" not in body:
        problems.append(entry("missing", ["body", "name"], "Field required", body))
    elif not isinstance(name, str):
        problems.append(
            entry(
                "string_type", ["body", "name"], "Input should be a valid string", name
            )
        )
    elif len(name) > 20:
        message = "String should have at most 20 characters"
        problems.append(
            entry("string_too_long", ["body", "name"], message, name, max_length=20)
        )
    if "qty" not in body:
        problems.append(entry("missing", ["body", "qty"], "Field required", body))
    else:
        problems += check_int(body["qty"], ["body", "qty"], 1)
    return problems


class Pantry:
    """The same dictionary of items the old application kept."""

    def __init__(self) -> None:
        self.items: dict[int, dict[str, Any]] = {1: {"name": "tea", "qty": 2, "id": 1}}

    def list_items(self, query: dict[str, list[str]]) -> Answer:
        limit = query.get("limit", ["20"])[0]
        if problems := check_int(limit, ["query", "limit"], 1, 100):
            return invalid(*problems)
        return 200, list(self.items.values())[: int(limit)]

    def read_item(self, raw_id: str) -> Answer:
        if problems := check_int(raw_id, ["path", "item_id"], -(2**63)):
            return invalid(*problems)
        item = self.items.get(int(raw_id))
        return (200, item) if item else (404, {"detail": "Item not found"})

    def create_item(self, authorization: str | None, body: Any) -> Answer:
        if authorization is None:
            return 401, {"detail": "Not authenticated"}
        if authorization != f"Bearer {TOKEN}":
            return 401, {"detail": "Invalid token"}
        if problems := check_item(body):
            return invalid(*problems)
        new = {"name": body["name"], "qty": int(body["qty"]), "id": max(self.items) + 1}
        self.items[new["id"]] = new
        return 201, new


def handler(pantry: Pantry) -> type[BaseHTTPRequestHandler]:
    class Replay(BaseHTTPRequestHandler):
        def answer(self) -> Answer:
            url = urlsplit(self.path)
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            if self.command == "GET" and url.path == "/items":
                return pantry.list_items(parse_qs(url.query))
            if self.command == "GET" and url.path.startswith("/items/"):
                return pantry.read_item(url.path.removeprefix("/items/"))
            if self.command == "POST" and url.path == "/items":
                return pantry.create_item(
                    self.headers.get("authorization"), json.loads(raw or "null")
                )
            return 404, {"detail": "Not Found"}

        def respond(self) -> None:
            status, body = self.answer()
            data = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            if status == 401:
                self.send_header("www-authenticate", "Bearer")
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = respond

        def log_message(self, format: str, *args: object) -> None:
            return None

    return Replay


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8000)
    port = parser.parse_args().port
    server = ThreadingHTTPServer(("127.0.0.1", port), handler(Pantry()))
    print(f"stand-in for the old Pantry API on http://127.0.0.1:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
