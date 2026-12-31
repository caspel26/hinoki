"""``field(repr=False)`` and encrypted columns stay out of ``repr(model)``."""

from uuid import uuid4

from hinoki.admin.users.models import AdminSession
from hinoki.orm import Model, field, pk


class Hidden(Model, abstract=True):
    password_hash: str = field(repr=False, default="hash-value")


class Account(Hidden):
    id: int = pk(default=1)
    name: str = "ann"
    sealed: str = field(encrypted=True, repr=True, default="sealed-value")


def test_hidden_and_encrypted_columns_are_left_out() -> None:
    shown = repr(Account())
    assert "name='ann'" in shown
    assert "hash-value" not in shown
    assert "password_hash" not in shown
    assert "sealed-value" not in shown


def test_admin_session_tokens_are_left_out() -> None:
    assert "token-value" not in repr(
        AdminSession(token_hash="token-value", user_id=uuid4())  # noqa: S106
    )
