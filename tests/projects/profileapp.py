"""Applications with and without the django-ninja profile, for the check tests."""

from hinoki import Hinoki, http
from hinoki.http import Request
from hinoki.porting import django_ninja as ninja


@http.get("/health")
def health(request: Request) -> dict[str, str]:
    return {}


def create_app() -> Hinoki:
    return Hinoki(include=[health], profile=ninja.PROFILE.without("cookies"))


def plain_app() -> Hinoki:
    return Hinoki(include=[health])
