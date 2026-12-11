from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator


class AgenticRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    prompt: str = Field(min_length=1, max_length=10000)
    session_id: Optional[str] = Field(default=None)
    user_id: Optional[str] = Field(default=None)
    title: Optional[str] = Field(default=None, max_length=200)
    metadata: Optional[Dict[str, Any]] = Field(default=None)
    session: Optional[Dict[str, Any]] = Field(default=None)
    session_data: Optional[Dict[str, Any]] = Field(default=None)
    # True when prompt is a grief note the user wrote in the app and sent to the agent. A note always
    # starts a new chat, and the chat and the note's message are marked isNote in their metadata.
    isNote: bool = Field(default=False)
    # The note's id ("GriefNote".id), sent with isNote. A note gets one chat: the first send creates
    # it, and a later send answers 409 NOTE_CHAT_EXISTS with that chat's session_id.
    griefNoteId: Optional[str] = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _note_id_needs_is_note(self) -> "AgenticRunRequest":
        if self.griefNoteId is not None and not self.isNote:
            raise ValueError("griefNoteId is only allowed with isNote: true")
        return self


class LibrarySource(BaseModel):
    """A Held Library lesson the reply cites as [ref]; the app can show it as a card."""

    ref: int
    lessonId: str
    collectionId: str
    title: str
    collectionTitle: str
    type: Literal["ARTICLE", "VIDEO"]


class AgenticRunResponse(BaseModel):
    response: str
    session_id: Optional[str] = None
    session: Optional[Dict[str, Any]] = None
    sources: List[LibrarySource] = Field(default_factory=list)  # the Library lessons the reply cites
    usage: Optional[Dict[str, Any]] = None  # this reply's token use (SHOW_TOKEN_USAGE)
