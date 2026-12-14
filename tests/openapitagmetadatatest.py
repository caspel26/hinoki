"""Tag descriptions in the document's top-level ``tags``."""

import pytest
from openapi_spec_validator import validate

from hinoki import Hinoki, http
from hinoki.errors import RegistrationError
from hinoki.tagmeta import ExternalDocs, TagMetadata


@http.get("/tasks", tags=["tasks", "undescribed"])
async def tasks() -> dict[str, str]:
    return {}


TAGS = [
    TagMetadata("tasks", description="Task management"),
    TagMetadata(
        "archive",
        summary="Archived",
        description="Old tasks",
        parent="tasks",
        kind="nav",
        external_docs=ExternalDocs("https://example.com/archive", "More"),
    ),
]


def test_a_3_2_document_writes_every_field_in_declaration_order() -> None:
    document = Hinoki(include=[tasks], tags=TAGS).openapi()
    validate(document)
    assert document["tags"] == [
        {"name": "tasks", "description": "Task management"},
        {
            "name": "archive",
            "summary": "Archived",
            "description": "Old tasks",
            "parent": "tasks",
            "kind": "nav",
            "externalDocs": {
                "url": "https://example.com/archive",
                "description": "More",
            },
        },
    ]


def test_a_3_1_document_keeps_only_the_3_1_fields() -> None:
    document = Hinoki(include=[tasks], tags=TAGS, openapi_version="3.1").openapi()
    validate(document)
    assert document["tags"][1] == {
        "name": "archive",
        "description": "Old tasks",
        "externalDocs": {"url": "https://example.com/archive", "description": "More"},
    }


def test_a_tag_used_without_metadata_is_valid_and_not_listed() -> None:
    document = Hinoki(include=[tasks], tags=TAGS[:1]).openapi()
    validate(document)
    assert document["paths"]["/tasks"]["get"]["tags"] == ["tasks", "undescribed"]
    assert [tag["name"] for tag in document["tags"]] == ["tasks"]


def test_no_metadata_writes_no_tags_field() -> None:
    assert "tags" not in Hinoki(include=[tasks]).openapi()


@pytest.mark.parametrize(
    ("tags", "message"),
    [
        ([TagMetadata("a"), TagMetadata("a")], "described twice"),
        ([TagMetadata("")], "non-empty string"),
        ([TagMetadata("  ")], "non-empty string"),
        ([TagMetadata(3)], "non-empty string"),  # type: ignore[arg-type]
        ([TagMetadata("a", description="")], "description takes"),
        ([TagMetadata("a", parent="missing")], "not a described tag"),
        ([TagMetadata("a", parent="a")], "lead back"),
        (
            [TagMetadata("a", parent="b"), TagMetadata("b", parent="a")],
            "lead back",
        ),
        ([TagMetadata("a", external_docs=ExternalDocs("docs/page"))], "absolute URL"),
        (["a"], "takes TagMetadata"),
        ("a", "list of TagMetadata"),
    ],
)
def test_bad_declarations_stop_the_app_at_startup(tags: object, message: str) -> None:
    with pytest.raises(RegistrationError, match=message):
        Hinoki(tags=tags)  # type: ignore[arg-type]
