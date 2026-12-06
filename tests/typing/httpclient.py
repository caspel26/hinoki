"""Static type checks for ``HTTPClient`` request options."""

from __future__ import annotations

from hinoki.http.clients import HTTPClient, Retry, Timeouts


async def valid_async(client: HTTPClient) -> None:
    await client.aget("/items", params={"page": 1}, headers={"x-test": "1"})
    await client.apost("/items", json={"name": "a"})
    await client.aput(
        "/items",
        data=b"bytes",
        timeouts=Timeouts(connect=1.0),
        retry=Retry(attempts=2),
        host="tenant.example.test",
        errors={404: None},
    )
    await client.apatch("/items", data="text")
    await client.adelete("/items")
    await client.arequest(
        "GET", "/items", follow_redirects=True, max_response_bytes=1024
    )


def valid_sync(client: HTTPClient) -> None:
    client.get("/items", params={"page": 1})
    client.post("/items", json={"name": "a"})
    client.put("/items", data=b"bytes")
    client.patch("/items", data="text")
    client.delete("/items")
    client.request("GET", "/items", host="tenant.example.test")


async def invalid_calls(client: HTTPClient) -> None:
    await client.aput("/items", body=b"abc")  # type: ignore[call-arg]
    await client.aget("/items", foo=1)  # type: ignore[call-arg]
    client.put("/items", body=b"abc")  # type: ignore[call-arg]
    client.post("/items", query={"a": "b"})  # type: ignore[call-arg]
