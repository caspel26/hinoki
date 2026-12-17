"""A stand-in for the old Library API, built on the standard library only.

Django and django-ninja are not installed in this repository, so ``hinoki parity``
needs something to ask. This server replays what ``old_app/api.py`` answers, in the
bytes django-ninja writes them (``, `` and ``: `` separators, a charset in the
content type, entries without an ``input`` key). It is a walk-through aid and
proves nothing about django-ninja itself: in a real port ``--ref`` points at the
running old application instead.

    uv run python -m ninja_standin.server --port 8000
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

TOKEN = "demo-token"  # synthetic
PARSE_INT = "Input should be a valid integer, unable to parse string as an integer"

type Answer = tuple[int, Any]


def entry(kind: str, loc: list[str], msg: str, **ctx: int) -> dict[str, Any]:
    found: dict[str, Any] = {"type": kind, "loc": loc, "msg": msg}
    return found | ({"ctx": ctx} if ctx else {})


def invalid(problems: list[dict[str, Any]]) -> Answer:
    return 422, {"detail": problems}


def check_int(
    value: Any, loc: list[str], low: int | None = None
) -> list[dict[str, Any]]:
    if isinstance(value, str) and value.lstrip("-").isdigit():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool):
        return [entry("int_parsing", loc, PARSE_INT)]
    if low is not None and value < low:
        message = f"Input should be greater than or equal to {low}"
        return [entry("greater_than_equal", loc, message, ge=low)]
    return []


def check_book(payload: Any) -> list[dict[str, Any]]:
    where = ["body", "payload"]
    problems: list[dict[str, Any]] = []
    title = payload.get("title")
    if "title" not in payload:
        problems.append(entry("missing", [*where, "title"], "Field required"))
    elif not isinstance(title, str):
        problems.append(
            entry("string_type", [*where, "title"], "Input should be a valid string")
        )
    elif len(title) > 80:
        message = "String should have at most 80 characters"
        problems.append(
            entry("string_too_long", [*where, "title"], message, max_length=80)
        )
    if "pages" not in payload:
        problems.append(entry("missing", [*where, "pages"], "Field required"))
    else:
        problems += check_int(payload["pages"], [*where, "pages"], 1)
    return problems


class Library:
    """The same dictionary of books the old application kept."""

    def __init__(self) -> None:
        self.books: dict[int, dict[str, Any]] = {
            1: {"id": 1, "title": "The Pillow Book", "pages": 240}
        }

    def list_books(self, query: dict[str, list[str]]) -> Answer:
        limit, offset = query.get("limit", ["100"])[0], query.get("offset", ["0"])[0]
        problems = check_int(limit, ["query", "limit"], 1)
        if problems or (problems := check_int(offset, ["query", "offset"], 0)):
            return invalid(problems)
        books = list(self.books.values())
        return 200, {
            "items": books[int(offset) : int(offset) + int(limit)],
            "count": len(books),
        }

    def read_book(self, raw_id: str) -> Answer:
        if problems := check_int(raw_id, ["path", "book_id"]):
            return invalid(problems)
        book = self.books.get(int(raw_id))
        return (200, book) if book else (404, {"detail": "Book not found"})

    def create_book(
        self, authorization: str | None, content_type: str, raw: bytes
    ) -> Answer:
        if authorization != f"Bearer {TOKEN}":
            return 401, {"detail": "Unauthorized"}
        try:
            payload = json.loads(raw)
            if not content_type.startswith("application/json") or not isinstance(
                payload, dict
            ):
                raise ValueError
        except ValueError:
            return 400, {"detail": "Cannot parse request body"}
        if problems := check_book(payload):
            return invalid(problems)
        new = {
            "id": max(self.books) + 1,
            "title": payload["title"],
            "pages": int(payload["pages"]),
        }
        self.books[new["id"]] = new
        return 201, new


def handler(library: Library) -> type[BaseHTTPRequestHandler]:
    class Replay(BaseHTTPRequestHandler):
        def answer(self) -> Answer:
            url = urlsplit(self.path)
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            if self.command == "GET" and url.path == "/api/books":
                return library.list_books(parse_qs(url.query))
            if self.command == "GET" and url.path.startswith("/api/books/"):
                return library.read_book(url.path.removeprefix("/api/books/"))
            if self.command == "POST" and url.path == "/api/books":
                content_type = self.headers.get("content-type", "")
                return library.create_book(
                    self.headers.get("authorization"), content_type, raw
                )
            return 404, {"detail": "Not Found"}

        def respond(self) -> None:
            status, body = self.answer()
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(data)))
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
    server = ThreadingHTTPServer(("127.0.0.1", port), handler(Library()))
    print(f"stand-in for the old Library API on http://127.0.0.1:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
