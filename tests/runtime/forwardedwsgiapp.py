"""An application served through the WSGI adapter that reads ``Forwarded``."""

from hinoki import Hinoki, http
from hinoki.http import Request
from hinoki.settings import AppSettings, ServerSettings
from hinoki.wsgi import WSGIAdapter


@http.get("/info")
async def info(request: Request) -> dict[str, str]:
    client = request.client[0] if request.client else ""
    return {"host": request.host, "scheme": request.scheme, "client": client}


app = Hinoki(
    include=[info],
    settings=AppSettings(
        allowed_hosts=("app.example.com",),
        server=ServerSettings(
            trusted_proxies=("127.0.0.1",),
            trust_forwarded_host=True,
            forwarded_headers="forwarded",
        ),
    ),
)
wsgi_app = WSGIAdapter(app)
