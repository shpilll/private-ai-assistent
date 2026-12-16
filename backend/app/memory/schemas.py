"""Owner inputs and views for explicit memory and structured Note commands."""

from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter
from typing_extensions import Required, TypedDict

from app.knowledge.schemas import LinkId, NoteView, Title


MemoryKind = Literal["fact", "preference", "observation", "reference", "note"]
TextMemoryKind = Literal["fact", "preference", "observation"]
ExactLinkId = Annotated[LinkId, Field(strict=True)]
MemoryText = Annotated[str, Field(min_length=1, max_length=8000)]
NoteBody = Annotated[str, Field(min_length=1, max_length=32768)]
_HTTP_URL = TypeAdapter(HttpUrl)


def _check_url(value: str) -> str:
    _HTTP_URL.validate_python(value)
    return value


ReferenceURL = Annotated[str, Field(min_length=1, max_length=2083), AfterValidator(_check_url)]


class NoteData(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: Title
    body: NoteBody
    category_id: ExactLinkId | None = None
    project_id: ExactLinkId | None = None


class NoteChanges(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="forbid")
    title: Title
    body: NoteBody
    category_id: ExactLinkId | None
    project_id: ExactLinkId | None


class _MemoryData(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: Title
    category_id: ExactLinkId | None = None
    project_id: ExactLinkId | None = None


class TextMemoryData(_MemoryData):
    kind: TextMemoryKind
    content: MemoryText


class ReferenceMemoryData(_MemoryData):
    kind: Literal["reference"]
    url: ReferenceURL


class NoteMemoryData(NoteData):
    kind: Literal["note"]


MemoryData = Annotated[TextMemoryData | ReferenceMemoryData | NoteMemoryData, Field(discriminator="kind")]


class _MemoryChanges(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="forbid")
    title: Title
    category_id: ExactLinkId | None
    project_id: ExactLinkId | None


class TextMemoryChanges(_MemoryChanges, total=False):
    kind: Required[TextMemoryKind]
    content: MemoryText


class ReferenceMemoryChanges(_MemoryChanges, total=False):
    kind: Required[Literal["reference"]]
    url: ReferenceURL


class NoteMemoryChanges(NoteChanges, total=False):
    kind: Required[Literal["note"]]


MemoryChanges = Annotated[TextMemoryChanges | ReferenceMemoryChanges | NoteMemoryChanges, Field(discriminator="kind")]


class NoteVersionView(NoteView):
    revision: int
    version: int


class MemorySummary(BaseModel):
    id: int
    kind: MemoryKind
    source: Literal["owner_direct"]
    title: str
    category_id: int | None
    project_id: int | None
    note_id: int | None
    version: int
    created_at: AwareDatetime
    updated_at: AwareDatetime


class TextMemoryView(MemorySummary):
    kind: TextMemoryKind
    content: str


class ReferenceMemoryView(MemorySummary):
    kind: Literal["reference"]
    url: str


class NoteMemoryView(MemorySummary):
    kind: Literal["note"]
    note_id: int
    body: str


MemoryView = Annotated[TextMemoryView | ReferenceMemoryView | NoteMemoryView, Field(discriminator="kind")]
