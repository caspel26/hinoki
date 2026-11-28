"""API shapes. Separate from the models: a column reaches a client only here."""

from typing import Annotated

from hinoki import Field, Schema
from hinoki.schema import derive

from .models import Task


class TaskIn(Schema):
    """What a client may set. The owner is the caller, never a field."""

    title: Annotated[str, Field(min_length=1, max_length=120)]
    priority: Annotated[int, Field(ge=1, le=5)] = 3


@derive(Task, exclude=("owner_id",))
class TaskOut(Schema):
    """Every column of a task except its owner (derived from the model)."""
